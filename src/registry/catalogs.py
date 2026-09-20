"""Startup-only reconciliation of code-defined aggregator manifests."""
from __future__ import annotations

from collections import defaultdict

from src.config import logger
from src.registry import listings

# These are lower safety bounds for the accepted pre-A coverage catalogs, not desired coverage
# targets.  A deliberate provider expansion updates the provider version and its fixture.
_MINIMUMS = {
    "internshala": 70,
    "cutshort": 35,
    "unstop": 2,
    "linkedin": 1796,
    "indeed": 628,
    "naukri": 190,
}
_REQUIRED_KINDS = {
    "internshala": {"jobs", "internships"},
    "unstop": {"jobs", "internships"},
    "cutshort": {"skill"},
    "linkedin": {"linkedin"},
    "indeed": {"indeed"},
    "naukri": {"naukri"},
}


def _group(specs):
    grouped = defaultdict(list)
    for spec in specs:
        grouped[listings.provider_for(spec)].append(spec)
    return grouped


def reconcile_code_catalogs(*, include_niche: bool, include_jobspy: bool, now=None):
    """Validate and adopt each enabled provider before request dispatch begins."""
    from src.sources.query_vocabulary import QUERY_VOCABULARY_VERSION

    candidates = {}
    if include_niche:
        from src.sources.niche import seed_specs
        candidates.update(_group(seed_specs()))
    if include_jobspy:
        from src.sources.jobspy import seed_specs
        candidates.update(_group(seed_specs()))

    results = {}
    for provider, specs in sorted(candidates.items()):
        try:
            result = listings.reconcile_provider_manifest(
                provider,
                specs,
                f"{QUERY_VOCABULARY_VERSION}:{provider}",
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
