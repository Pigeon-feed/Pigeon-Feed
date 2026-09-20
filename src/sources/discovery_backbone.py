"""Delivery-disabled comparator views of the production discovery backbones.

The source-native backbones are now production-seeded by ``jobspy.seed_specs`` and
``niche.seed_specs``. This module deliberately returns shadow copies for the manual comparator,
plus bounded residual controls, so a coverage measurement can never ingest or deliver a job.
"""
from src.sources import jobspy, niche
from src.sources.query_vocabulary import (CUTSHORT_ROLE_PROBES,
                                          INTERNSHALA_INTERNSHIP_PROBES,
                                          INTERNSHALA_JOB_PROBES,
                                          SITE_ROLE_PROBES)


SUPPORTED_PATHS = (
    "indeed", "linkedin", "naukri", "internshala-jobs",
    "internshala-internships", "cutshort", "unstop-jobs", "unstop-internships",
)


def broad_target(path: str, *, location: str = "India") -> dict:
    """One broad, source-native target for a comparator run."""
    if path in ("indeed", "linkedin"):
        return {"source": "jobspy", "kind": path,
                "slug": jobspy.make_slug("", location), "page": 1,
                "query_kind": "broad_discovery", "delivery_disabled": True}
    if path == "naukri":
        return {"source": "jobspy", "kind": "naukri",
                "slug": jobspy.make_slug("dept:all", location), "page": 1,
                "query_kind": "broad_department_discovery", "delivery_disabled": True}
    if path.startswith("internshala-"):
        kind = path.split("-", 1)[1]
        return {"source": "internshala", "kind": kind, "slug": "", "page": 1,
                "query_kind": "country_feed", "delivery_disabled": True}
    if path == "cutshort":
        return {"source": "cutshort", "kind": "skill", "slug": "", "page": 1,
                "query_kind": "country_feed", "delivery_disabled": True}
    if path.startswith("unstop-"):
        kind = path.split("-", 1)[1]
        return {"source": "unstop", "kind": kind, "slug": "", "page": 1,
                "query_kind": "country_feed", "delivery_disabled": True}
    raise ValueError(f"unsupported discovery path: {path!r}")


def residual_targets(path: str, *, location: str = "India") -> list[dict]:
    """Established tech targets, in their current order, for initial residual measurement.

    Non-tech probes are deliberately excluded.  They can be appended later from measured broad
    misses instead of paying permanent query cost merely because a role exists in the picker.
    """
    if path in ("indeed", "linkedin", "naukri"):
        probe_terms = set(SITE_ROLE_PROBES.get(path, ()))
        terms = [term for term in jobspy.terms_for(path) if term not in probe_terms]
        targets = [{"source": "jobspy", "kind": path,
                    "slug": jobspy.make_slug(term, location), "page": 1,
                    "query_kind": "keyword", "delivery_disabled": True}
                   for term in terms]
        if path == "naukri":
            targets.insert(0, {"source": "jobspy", "kind": path,
                               "slug": jobspy.make_slug("dept:tech", location), "page": 1,
                               "query_kind": "department", "delivery_disabled": True})
        return targets

    specs = niche.seed_specs()
    if path == "cutshort":
        excluded = set(CUTSHORT_ROLE_PROBES)
        return [dict(s, delivery_disabled=True) for s in specs
                if s["source"] == "cutshort" and s.get("slug") not in excluded]
    if path.startswith("internshala-"):
        kind = path.split("-", 1)[1]
        excluded = set(INTERNSHALA_JOB_PROBES if kind == "jobs"
                       else INTERNSHALA_INTERNSHIP_PROBES)
        return [dict(s, delivery_disabled=True) for s in specs
                if s["source"] == "internshala" and s["kind"] == kind
                and s.get("slug") not in excluded]
    if path.startswith("unstop-"):
        kind = path.split("-", 1)[1]
        return [dict(s, delivery_disabled=True) for s in specs
                if s["source"] == "unstop" and s["kind"] == kind]
    raise ValueError(f"unsupported discovery path: {path!r}")
