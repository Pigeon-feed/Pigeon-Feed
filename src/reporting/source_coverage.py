"""Pure helpers for the four-adapter calibration-corpus contract.

Retrieval queries are reported as provenance only. They are deliberately never interpreted as
the job's canonical role; Phase 3's reviewed ontology owns that decision.
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Iterable, Mapping


REQUIRED_ADAPTER_FAMILIES = ("ats", "workday", "niche", "jobspy")

_ATS = {
    "greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com",
    "workable.com", "breezy.hr", "keka.com", "zoho.com", "greythr.com",
    "zappyhire.com", "oraclecloud.com", "icims.com", "taleo.net", "trakstar.com",
    "hirebridge.com",
}
_NICHE = {"unstop.com", "cutshort.io", "internshala.com"}
_JOBSPY = {"indeed.com", "linkedin.com", "naukri.com", "glassdoor.com", "google.com"}


def adapter_family(source: str | None) -> str:
    source = str(source or "").lower().strip()
    if source == "myworkdayjobs.com" or source.endswith(".myworkdayjobs.com"):
        return "workday"
    if source in _ATS:
        return "ats"
    if source in _NICHE:
        return "niche"
    if source in _JOBSPY:
        return "jobspy"
    return "unknown"


def stable_job_key(job: Mapping) -> str:
    """Prefer the cross-source fuzzy key; fall back to the stable document ID."""
    return str(job.get("dedup_key") or job.get("_id") or job.get("id") or "")


def _has_current_embedding(job: Mapping, embedding_version: str,
                           text_version: str) -> bool:
    return bool(job.get("embedding")) and job.get("embedding_status") == "done" \
        and job.get("embedding_version") == embedding_version \
        and job.get("embedded_text_version") == text_version


def build_coverage_report(jobs: Iterable[Mapping], *, environment: str, since: datetime,
                          until: datetime, embedding_version: str,
                          text_version: str, vocabulary_version: str,
                          targets: Iterable[Mapping] = ()) -> dict:
    """Build a deterministic source/provenance report from an already bounded job snapshot."""
    rows = [dict(j) for j in jobs]
    by_key = defaultdict(list)
    for job in rows:
        key = stable_job_key(job)
        if key:
            by_key[key].append(job)
    # Deterministic representative: current vector first, then stable source/id ordering.
    unique = []
    for key in sorted(by_key):
        candidates = by_key[key]
        candidates.sort(key=lambda j: (
            not _has_current_embedding(j, embedding_version, text_version),
            str(j.get("source") or ""), str(j.get("_id") or j.get("id") or "")))
        unique.append(candidates[0])

    groups = defaultdict(list)
    for job in rows:
        groups[(adapter_family(job.get("source")), str(job.get("source") or "unknown"))].append(job)

    def dedupe(items):
        return list({stable_job_key(j): j for j in items if stable_job_key(j)}.values())

    def summary(items):
        n = len(items)
        count = lambda pred: sum(1 for j in items if pred(j))
        return {
            "fresh_unique_jobs": n,
            "current_embedding": count(lambda j: _has_current_embedding(
                j, embedding_version, text_version)),
            "current_embedding_rate": round(count(lambda j: _has_current_embedding(
                j, embedding_version, text_version)) / n, 4) if n else 0.0,
            "provenance": {
                "raw_title": count(lambda j: bool(j.get("raw_title"))),
                "raw_location": count(lambda j: j.get("raw_location") is not None),
                "location_source": count(lambda j: bool(j.get("location_source"))),
                "job_type_source": count(lambda j: bool(j.get("job_type_source"))),
                "experience_source": count(lambda j: bool(j.get("experience_source"))),
                "retrieval_target_id": count(lambda j: bool(j.get("retrieval_target_id"))),
                "retrieval_vocabulary_version": count(
                    lambda j: bool(j.get("retrieval_vocabulary_version"))),
            },
        }

    family_counts = Counter(adapter_family(j.get("source")) for j in rows)
    target_counts = Counter(
        (str(t.get("source") or "unknown"), str(t.get("target_state") or t.get("state")
                                                  or "established"))
        for t in targets if int(t.get("is_active", 1) or 0)
    )
    overlap = sum(1 for values in by_key.values()
                  if len({str(j.get("source") or "") for j in values}) > 1)
    return {
        "schema_version": "source-coverage-report/v1",
        "environment": environment,
        "window": {"since": since.astimezone(timezone.utc).isoformat(),
                   "until": until.astimezone(timezone.utc).isoformat()},
        "versions": {"query_vocabulary": vocabulary_version,
                     "embedding": embedding_version, "embedded_text": text_version},
        "totals": {"documents": len(rows), "fresh_unique_jobs": len(unique),
                   "cross_source_overlap_keys": overlap},
        "adapter_families": {
            family: {**summary(dedupe([j for j in rows
                                       if adapter_family(j.get("source")) == family])),
                     "present": family_counts[family] > 0}
            for family in REQUIRED_ADAPTER_FAMILIES
        },
        "platforms": {
            f"{family}:{platform}": summary(dedupe(items))
            for (family, platform), items in sorted(groups.items())
        },
        "active_query_targets": {
            f"{source}:{state}": count for (source, state), count in sorted(target_counts.items())
        },
        "missing_required_families": [f for f in REQUIRED_ADAPTER_FAMILIES
                                      if not family_counts[f]],
        "notes": [
            "retrieval query and provisional query role are provenance, never role labels",
            "canonical role supply is intentionally deferred to the reviewed Phase 3 ontology",
        ],
    }


def select_calibration_rows(jobs: Iterable[Mapping], *, embedding_version: str,
                            text_version: str) -> list[dict]:
    """Fresh input is supplied by the caller; return one current-vector row per dedup key."""
    buckets = defaultdict(list)
    for raw in jobs:
        job = dict(raw)
        key = stable_job_key(job)
        if key and _has_current_embedding(job, embedding_version, text_version):
            buckets[key].append(job)
    selected = []
    for key in sorted(buckets):
        rows = sorted(buckets[key], key=lambda j: (
            str(j.get("source") or ""), str(j.get("_id") or j.get("id") or "")))
        row = rows[0]
        row["adapter_family"] = adapter_family(row.get("source"))
        selected.append(row)
    return selected
