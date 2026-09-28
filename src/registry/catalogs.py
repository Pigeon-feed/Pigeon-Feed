"""Startup-only reconciliation of code-defined aggregator manifests."""
from __future__ import annotations

from collections import defaultdict
import time

from src.config import Config, logger
from src.registry import db as rdb
from src.registry import listings

# These are lower safety bounds for the accepted pre-A coverage catalogs, not desired coverage
# targets.  A deliberate provider expansion updates the provider version and its fixture.
_MINIMUMS = {
    "internshala": 90,
    "cutshort": 40,
    "unstop": 2,
    "linkedin": 180,
    "indeed": 80,
    "naukri": 180,
    "wellfound": 1,
}
_REQUIRED_KINDS = {
    "internshala": {"jobs", "internships"},
    "unstop": {"jobs", "internships"},
    "cutshort": {"skill"},
    "linkedin": {"linkedin"},
    "indeed": {"indeed"},
    "naukri": {"naukri"},
    "wellfound": {"broad"},
}

_SCANS_PER_DAY = {"hot": 24.0, "fast": 12.0, "medium": 6.0,
                  "slow": 3.0, "floor": 1.0}
# Conservative replay-derived page/detail request equivalents per logical root scan.  These
# values are capacity admission rails, not runtime page limits; provider terminal rules still
# decide the real number of continuations.
_REQUESTS_PER_SCAN = {"indeed": 4.0, "linkedin": 7.0, "naukri": 1.0,
                      "internshala": 4.0, "cutshort": 2.0, "wellfound": 5.0}


def _requests_per_scan(provider):
    if provider == "unstop":
        # Recorded complete traversals: 54 requests for two roots at 30 rows, 17 at 100.
        return 27.0 if int(Config.NICHE_UNSTOP_PAGE_SIZE) == 30 else 9.0
    return _REQUESTS_PER_SCAN.get(provider, 1.0)


def _provider_daily_requests(provider, specs):
    total = 0.0
    for spec in specs:
        if int(spec.get("page") or 1) != 1:
            continue
        bounded = (spec.get("state") in {"shadow", "residual", "probe"} or
                   spec.get("target_state") in {"shadow", "residual", "probe"} or
                   spec.get("delivery_enabled") in {0, False})
        tier = (spec.get("floor_tier") or spec.get("poll_tier") or "floor") \
            if bounded else "hot"
        total += _SCANS_PER_DAY.get(tier, 24.0) * _requests_per_scan(provider)
    return total


def validate_manifest_capacity(provider, specs):
    """Reject an aggregator generation that cannot fit the frozen A22 route envelopes."""
    provider = str(provider)
    combined = defaultdict(list)
    with rdb._lock:
        rows = rdb.connect().execute(
            "SELECT * FROM listing_targets WHERE is_active=1 AND page=1 AND provider<>?",
            (provider,),
        ).fetchall()
    for row in rows:
        item = dict(row)
        combined[item["provider"]].append(item)
    combined[provider] = list(specs)
    daily = {name: _provider_daily_requests(name, rows)
             for name, rows in combined.items()}

    from src.sources.phone_rates import board_budget, class_inputs, wellfound_route
    phone = daily.get("linkedin", 0.0) + daily.get("naukri", 0.0)
    # Two phones, as before.  per_board mode: the LinkedIn + Naukri budgets (475/h by
    # default, the same as the old shared total); shared mode: DISPATCH_PHONE_REQUESTS_PER_HOUR.
    phone_cap = 2.0 * float(class_inputs()[0]) * 24.0
    if phone > phone_cap:
        raise ValueError(
            f"{provider}: manifest phone forecast {phone:.0f}/day exceeds {phone_cap:.0f}/day")

    direct = sum(value for name, value in daily.items()
                 if name not in {"linkedin", "naukri"})
    # The approved replay reserved the non-aggregator ATS/Workday/detail baseline separately.
    fixed_direct = 2.85 * 86400.0
    direct_cap = float(Config.DISPATCH_DIRECT_REQUESTS_PER_SECOND) * 86400.0
    if fixed_direct + direct > direct_cap:
        raise ValueError(
            f"{provider}: combined direct forecast {fixed_direct + direct:.0f}/day exceeds "
            f"{direct_cap:.0f}/day")

    wellfound = daily.get("wellfound", 0.0)
    wellfound_cap = 86400.0 / max(float(Config.WELLFOUND_START_GAP_S), 0.001)
    if wellfound_route() == "phone":
        # Each phone paces Wellfound at the same gap and has its own "wellfound" budget.
        wellfound_cap = 2.0 * min(board_budget("wellfound") * 24.0, wellfound_cap)
    if wellfound > wellfound_cap:
        raise ValueError(
            f"{provider}: Wellfound forecast {wellfound:.0f}/day exceeds "
            f"{wellfound_cap:.0f}/day")
    return {"daily_requests": daily, "phone_daily": phone,
            "phone_capacity": phone_cap, "direct_daily": fixed_direct + direct,
            "direct_capacity": direct_cap}


def reconcile_provider_candidate(provider, specs, version, *, now=None,
                                 min_expected=1, required_kinds=(), metadata_updates=None):
    forecast = validate_manifest_capacity(provider, specs)
    result = listings.reconcile_provider_manifest(
        provider, specs, version, now=now, min_expected=min_expected,
        required_kinds=required_kinds, metadata_updates=metadata_updates,
    )
    return dict(result, capacity_forecast=forecast)


def _group(specs):
    grouped = defaultdict(list)
    for spec in specs:
        grouped[listings.provider_for(spec)].append(spec)
    return grouped


def _active_catalog(provider):
    with rdb._lock:
        row = rdb.connect().execute(
            "SELECT * FROM provider_catalogs WHERE provider=? AND status='active'",
            (str(provider),),
        ).fetchone()
    return dict(row) if row else None


def reconcile_code_catalogs(*, include_niche: bool, include_jobspy: bool,
                            include_wellfound: bool = False, now=None):
    """Validate and adopt each enabled provider before request dispatch begins."""
    from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION

    candidates = {}
    versions = {}
    retained = {}
    if include_niche:
        from src.registry import source_catalogs
        from src.sources import niche

        cached_cutshort = source_catalogs.load("cutshort_categories")
        cutshort_values = (cached_cutshort or {}).get("values") or None
        niche_candidates = _group(niche.seed_specs(cutshort_catalog=cutshort_values))
        if cached_cutshort is None and _active_catalog("cutshort"):
            prior = _active_catalog("cutshort")
            niche_candidates.pop("cutshort", None)
            retained["cutshort"] = {
                "provider": "cutshort", "changed": False, "status": "retained_lkg",
                "total": int(prior["target_count"]), "generation": int(prior["generation"]),
                "added": 0, "retired": 0,
            }
        candidates.update(niche_candidates)
        versions["cutshort"] = ((cached_cutshort or {}).get("version") or
                                f"{COVERAGE_CATALOG_VERSION}:cutshort:static-lkg")
    if include_jobspy:
        from src.sources.jobspy import seed_specs
        candidates.update(_group(seed_specs()))
    if include_wellfound:
        from src.registry import source_catalogs
        from src.sources import wellfound

        cached = source_catalogs.load("wellfound_roles")
        if cached is None and _active_catalog("wellfound"):
            prior = _active_catalog("wellfound")
            retained["wellfound"] = {
                "provider": "wellfound", "changed": False, "status": "retained_lkg",
                "total": int(prior["target_count"]), "generation": int(prior["generation"]),
                "added": 0, "retired": 0,
            }
        else:
            roles = (cached or {}).get("values") or []
            candidates.update(_group(wellfound.seed_specs(roles)))
            versions["wellfound"] = ((cached or {}).get("version") or
                                     f"{COVERAGE_CATALOG_VERSION}:wellfound:broad-only")

    results = dict(retained)
    for provider, specs in sorted(candidates.items()):
        try:
            result = reconcile_provider_candidate(
                provider,
                specs,
                versions.get(provider, f"{COVERAGE_CATALOG_VERSION}:{provider}"),
                now=now,
                min_expected=_MINIMUMS[provider],
                required_kinds=_REQUIRED_KINDS[provider],
            )
        except Exception as exc:
            # Catalogs are independent.  A truncated LinkedIn manifest must retain its
            # last-known-good generation without preventing Indeed or Internshala from
            # adopting their valid generations.
            results[provider] = {"provider": provider, "changed": False,
                                 "status": "rejected", "error": str(exc)}
            logger.error("Provider catalog rejected; retaining last-known-good", extra={
                "event": "provider_catalog_rejected", "service": "Registry",
                "provider": provider, "error_type": type(exc).__name__,
                "error": str(exc)[:300]}, exc_info=True)
            continue
        results[provider] = result
        logger.info("Provider catalog reconciled", extra={
            "event": "provider_catalog_reconciled", "service": "Registry",
            "provider": provider, "status": "changed" if result["changed"] else "unchanged",
            "added": result["added"], "retired": result["retired"],
            "total": result["total"], "generation": result["generation"],
        })
    return results


def refresh_wellfound_catalog(*, now=None):
    """Fetch and atomically adopt Wellfound roles outside process startup."""
    from src.registry import source_catalogs
    from src.sources import wellfound
    from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION

    attempted_at = int(now if now is not None else time.time())
    diagnostics = {}
    try:
        fetched = wellfound.fetch_role_catalog()
        if len(fetched) == 3:
            roles, fingerprint, diagnostics = fetched
        else:  # Backward-compatible seam for tests/operator fakes.
            roles, fingerprint = fetched
        accepted = source_catalogs.candidate(
            "wellfound_roles", roles, minimum=400,
            version=f"{COVERAGE_CATALOG_VERSION}:wellfound:{fingerprint[:12]}", now=now,
        )
        specs = wellfound.seed_specs(accepted["values"])
        result = reconcile_provider_candidate(
            "wellfound", specs, accepted["version"], now=now,
            min_expected=401, required_kinds=_REQUIRED_KINDS["wellfound"],
            metadata_updates={
                "source_catalog:wellfound_roles": source_catalogs.encode(accepted),
            },
        )
    except Exception as exc:
        diagnostics = dict(getattr(exc, "diagnostics", None) or diagnostics)
        reason = str(getattr(exc, "kind", None) or type(exc).__name__).lower()[:64]
        source_catalogs.note_attempt(
            "wellfound_roles", outcome="rejected", reason=reason,
            diagnostics=diagnostics, now=attempted_at,
        )
        try:
            from src import metrics
            metrics.record_wellfound_catalog_refresh("rejected", reason)
        except Exception:
            pass
        logger.warning("Wellfound role catalog candidate rejected", extra={
            "event": "wellfound_catalog_refresh", "service": "Registry",
            "outcome": "rejected", "reason": reason,
            **{key: diagnostics.get(key) for key in (
                "status", "final_host", "final_path", "content_type", "body_bytes",
                "has_next_data", "generic_path_count", "legacy_path_count",
                "accepted_unique_count", "response_fingerprint")},
        })
        raise
    source_catalogs.note_attempt(
        "wellfound_roles", outcome="accepted", reason="none",
        diagnostics={**diagnostics, "accepted_unique_count": accepted["count"]},
        now=attempted_at,
    )
    try:
        from src import metrics
        metrics.record_wellfound_catalog_refresh("accepted", "none")
    except Exception:
        pass
    logger.info("Wellfound role catalog adopted", extra={
        "event": "wellfound_catalog_refresh", "service": "Registry",
        "outcome": "accepted", "reason": "none", "roles": accepted["count"],
        **{key: diagnostics.get(key) for key in (
            "status", "final_host", "final_path", "content_type", "body_bytes",
            "has_next_data", "generic_path_count", "legacy_path_count",
            "response_fingerprint")},
    })
    return {"catalog": accepted, "manifest": result}


def refresh_cutshort_catalog(*, now=None):
    """Fetch and atomically adopt Cutshort's complete index, then reconcile its manifest.

    This is a separate durable maintenance unit rather than startup work.  The official index
    takes many pages and a slow/blocked provider must not delay process readiness.  Adoption
    happens only after the complete catalog passes its lower bound and required broad roots;
    any exception leaves the prior snapshot and manifest untouched for the maintenance retry.
    """
    from src.registry import source_catalogs
    from src.sources import niche
    from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION

    slugs, fingerprint = niche.fetch_cutshort_catalog()
    accepted = source_catalogs.candidate(
        "cutshort_categories", slugs, minimum=3000,
        version=f"{COVERAGE_CATALOG_VERSION}:cutshort:{fingerprint[:12]}", now=now,
    )
    specs = niche.seed_specs(cutshort_catalog=accepted["values"])
    result = reconcile_provider_candidate(
        "cutshort", [spec for spec in specs if listings.provider_for(spec) == "cutshort"],
        accepted["version"], now=now, min_expected=_MINIMUMS["cutshort"],
        required_kinds=_REQUIRED_KINDS["cutshort"],
        metadata_updates={
            "source_catalog:cutshort_categories": source_catalogs.encode(accepted),
        },
    )
    return {"catalog": accepted, "manifest": result}
