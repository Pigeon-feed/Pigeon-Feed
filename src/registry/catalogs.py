"""Startup-only reconciliation of code-defined aggregator manifests."""
from __future__ import annotations

from collections import defaultdict

from src.config import logger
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


def _group(specs):
    grouped = defaultdict(list)
    for spec in specs:
        grouped[listings.provider_for(spec)].append(spec)
    return grouped


def reconcile_code_catalogs(*, include_niche: bool, include_jobspy: bool,
                            include_wellfound: bool = False, now=None):
    """Validate and adopt each enabled provider before request dispatch begins."""
    from src.sources.coverage_catalogs import COVERAGE_CATALOG_VERSION

    candidates = {}
    versions = {}
    if include_niche:
        from src.sources.niche import seed_specs
        candidates.update(_group(seed_specs()))
    if include_jobspy:
        from src.sources.jobspy import seed_specs
        candidates.update(_group(seed_specs()))
    if include_wellfound:
        from src.registry import source_catalogs
        from src.sources import wellfound

        cached = source_catalogs.load("wellfound_roles")
        try:
            roles, fingerprint = wellfound.fetch_role_catalog()
            cached = source_catalogs.adopt(
                "wellfound_roles", roles, minimum=400,
                version=f"{COVERAGE_CATALOG_VERSION}:wellfound:{fingerprint[:12]}", now=now,
            )
        except Exception as exc:
            # A partial/blocked refresh cannot erase a previously complete taxonomy. On a
            # fresh install the broad India ring remains usable while residual coverage is
            # explicitly incomplete until this fetch succeeds.
            logger.warning("Wellfound role catalog refresh failed; retaining last-known-good",
                           extra={"event": "source_catalog_refresh_failed",
                                  "service": "Registry", "provider": "wellfound",
                                  "error_type": type(exc).__name__,
                                  "cached_count": int((cached or {}).get("count") or 0)})
        roles = (cached or {}).get("values") or []
        candidates.update(_group(wellfound.seed_specs(roles)))
        versions["wellfound"] = ((cached or {}).get("version") or
                                 f"{COVERAGE_CATALOG_VERSION}:wellfound:broad-only")

    results = {}
    for provider, specs in sorted(candidates.items()):
        try:
            result = listings.reconcile_provider_manifest(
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
