"""Extract ATS board candidates from arbitrary text, HTML, JSON, HAR, or URL lists.

This is a discovery helper, not a validator.  It recognizes provider URL topology and strong
custom-domain fingerprints, writes a small CSV, and leaves deduplication/provenance to
``board_inventory.py ingest``.

Examples:

    python tools/board_url_extract.py crawl.har page.html --out data/discovered_boards.csv
    python tools/board_inventory.py ingest data/discovered_boards.csv \
        --method browser_network --source-version 2026-10-05
"""
from __future__ import annotations

import argparse
import csv
import gzip
import html
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit


URL_RE = re.compile(r"(?:(?:https?:)?//)[^\s\"'<>\[\]{}()]+", re.I)
TRAILING = ".,;:!?)]}"


@dataclass(frozen=True)
class Finding:
    canonical_url: str
    ats_platform: str
    evidence_url: str
    fingerprint: str
    source_context: str = ""


def _clean_url(raw: str, base_url: str = "") -> str | None:
    value = html.unescape(raw).replace(r"\/", "/").strip().rstrip(TRAILING)
    if value.startswith("//"):
        value = "https:" + value
    elif base_url and value.startswith("/"):
        value = urljoin(base_url, value)
    if not value.lower().startswith(("http://", "https://")):
        return None
    try:
        parsed = urlsplit(value)
        if not parsed.hostname:
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        netloc = host + (f":{parsed.port}" if parsed.port else "")
        return urlunsplit(("https", netloc, parsed.path or "/", parsed.query, ""))
    except (UnicodeError, ValueError):
        return None


def _path_parts(url: str) -> list[str]:
    return [part for part in urlsplit(url).path.split("/") if part]


def classify_url(raw_url: str) -> tuple[str, str, str] | None:
    """Return (platform, canonical board URL, fingerprint), or None.

    Canonical here means "board-shaped" rather than "proven live".  The inventory performs its
    own identity normalization and a platform prober remains the source of truth.
    """
    url = _clean_url(raw_url)
    if not url:
        return None
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    parts = _path_parts(url)
    query = parsed.query.lower()

    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"} and parts:
        return "greenhouse", f"https://boards.greenhouse.io/{parts[0]}", "greenhouse_board"
    if host == "boards-api.greenhouse.io":
        try:
            index = [part.lower() for part in parts].index("boards")
            slug = parts[index + 1]
        except (ValueError, IndexError):
            slug = ""
        if slug:
            return "greenhouse", f"https://boards.greenhouse.io/{slug}", "greenhouse_api"
    if host == "jobs.lever.co" and parts:
        return "lever", f"https://jobs.lever.co/{parts[0]}", "lever_board"
    if host == "jobs.ashbyhq.com" and parts:
        return "ashby", f"https://jobs.ashbyhq.com/{parts[0]}", "ashby_board"
    if host == "api.ashbyhq.com" and "job-board" in [p.lower() for p in parts]:
        index = [p.lower() for p in parts].index("job-board")
        if len(parts) > index + 1:
            return "ashby", f"https://jobs.ashbyhq.com/{parts[index + 1]}", "ashby_api"
    if host in {"careers.smartrecruiters.com", "jobs.smartrecruiters.com"} and parts:
        return ("smartrecruiters", f"https://careers.smartrecruiters.com/{parts[0]}",
                "smartrecruiters_board")
    if host == "api.smartrecruiters.com" and "companies" in [p.lower() for p in parts]:
        index = [p.lower() for p in parts].index("companies")
        if len(parts) > index + 1:
            return ("smartrecruiters",
                    f"https://careers.smartrecruiters.com/{parts[index + 1]}",
                    "smartrecruiters_api")
    if host == "apply.workable.com" and parts:
        return "workable", f"https://apply.workable.com/{parts[0]}", "workable_board"
    if host.endswith(".breezy.hr") and host != "breezy.hr":
        return "breezy_hr", f"https://{host}", "breezy_subdomain"
    if host.endswith(".keka.com") and host.count(".") >= 2:
        slug = host.removesuffix(".keka.com").split(".")[-1]
        return "keka", f"https://{slug}.keka.com/careers/", "keka_subdomain"
    if host.endswith(".zohorecruit.com") and host.count(".") >= 2:
        slug = host.removesuffix(".zohorecruit.com").split(".")[-1]
        return "zoho_recruit", f"https://{slug}.zohorecruit.com/jobs/Careers", "zoho_subdomain"
    if host.endswith(".greythr.com") and host.count(".") >= 2:
        slug = host.removesuffix(".greythr.com").split(".")[-1]
        return "greythr", f"https://{slug}.greythr.com/hire/jobs", "greythr_subdomain"
    if host == "recruitcareers.zappyhire.com" and parts:
        return "zappyhire", f"https://recruitcareers.zappyhire.com/{parts[0]}", "zappyhire"
    if host.endswith(".icims.com") and host.count(".") >= 2:
        slug = host.removesuffix(".icims.com").split(".")[-1]
        return "icims", f"https://{slug}.icims.com/jobs/search", "icims_subdomain"
    if host.endswith(".hire.trakstar.com"):
        slug = host.removesuffix(".hire.trakstar.com").split(".")[-1]
        return "trakstar_hire", f"https://{slug}.hire.trakstar.com/", "trakstar_subdomain"
    if host.endswith(".recruiterbox.com"):
        slug = host.removesuffix(".recruiterbox.com").split(".")[-1]
        return "trakstar_hire", f"https://{slug}.hire.trakstar.com/", "recruiterbox_legacy"
    if host == "recruit.hirebridge.com" and "cid=" in query:
        return "hirebridge", url, "hirebridge_cid"
    if host.endswith(".taleo.net") and any(p.lower() == "careersection" for p in parts):
        return "taleo", url, "taleo_careersection"
    if host.endswith((".oraclecloud.com", ".ocs.oraclecloud.com")) and any(
            marker in parsed.path.lower() for marker in ("candidateexperience", "requisitions")):
        return "oracle_cloud_hcm", f"https://{host}", "oracle_recruiting_cloud"
    if ".myworkdayjobs.com" in host and parts:
        first_is_locale = bool(re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]))
        site = parts[1] if first_is_locale and len(parts) > 1 else (
            "" if first_is_locale else parts[0])
        if site:
            return "workday", f"https://{host}/{site}", "workday_tenant_site"

    # Unsupported platforms remain useful: their inventory size determines adapter priority.
    if host.endswith(".recruitee.com") and host != "recruitee.com":
        return "recruitee", f"https://{host}", "recruitee_subdomain"
    if host.endswith(".teamtailor.com") and host != "teamtailor.com":
        return "teamtailor", f"https://{host}", "teamtailor_subdomain"
    if host == "ats.rippling.com" and parts:
        return "rippling", f"https://ats.rippling.com/{parts[0]}/jobs", "rippling_board"
    if host.endswith(".bamboohr.com") and host != "bamboohr.com":
        return "bamboohr", f"https://{host}/careers", "bamboohr_subdomain"

    # SuccessFactors Career Site Builder is commonly served from the customer's own domain.
    # Only strong endpoint shapes are accepted here; a generic /search URL is not enough.
    lowered_path = parsed.path.lower().rstrip("/")
    if (lowered_path.endswith("/services/recruiting/v1/jobs") or
            "/sfcareer/jobreqcareer" in lowered_path or
            (lowered_path.endswith("/career") and "company=" in query)):
        return "successfactors", f"https://{host}/search/", "successfactors_endpoint"
    return None


def extract_urls(text: str, base_url: str = "") -> list[str]:
    decoded = html.unescape(text).replace(r"\/", "/")
    urls = {_clean_url(match.group(0), base_url) for match in URL_RE.finditer(decoded)}
    return sorted(url for url in urls if url)


def extract_findings(text: str, *, source_url: str = "", source_context: str = "") -> list[Finding]:
    evidence_urls = extract_urls(text, source_url)
    if source_url:
        cleaned_source = _clean_url(source_url)
        if cleaned_source:
            evidence_urls.append(cleaned_source)
    findings: dict[tuple[str, str], Finding] = {}
    for evidence_url in evidence_urls:
        classified = classify_url(evidence_url)
        if classified:
            platform, board_url, fingerprint = classified
            key = (platform, board_url)
            findings.setdefault(key, Finding(board_url, platform, evidence_url, fingerprint,
                                              source_context))

    # A custom-domain SuccessFactors page does not necessarily print its API endpoint.  These
    # markers were observed on both classic and new-generation Career Site Builder pages.
    lowered = text.lower()
    sf_markers = ("jobs2web", "successfactors", "data-csb", "csb-", "unifyjobsearch")
    has_job_surface = ("paginationlabel" in lowered or 'class="data-row' in lowered or
                       "job-tile" in lowered or "/services/recruiting/v1/jobs" in lowered)
    if source_url and has_job_surface and any(marker in lowered for marker in sf_markers):
        source = _clean_url(source_url)
        if source and urlsplit(source).hostname:
            board_url = f"https://{urlsplit(source).hostname}/search/"
            key = ("successfactors", board_url)
            findings.setdefault(key, Finding(board_url, "successfactors", source_url,
                                              "successfactors_page_markers", source_context))
    return sorted(findings.values(), key=lambda row: (row.ats_platform, row.canonical_url))


def write_findings(path: Path, rows: list[Finding]):
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = {(row.ats_platform, row.canonical_url, row.evidence_url, row.source_context): row
              for row in rows}
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(asdict(Finding("", "", "", "")).keys()),
                                lineterminator="\n")
        writer.writeheader()
        for key in sorted(unique):
            writer.writerow(asdict(unique[key]))


def _read(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix.lower() == ".gz":
        data = gzip.decompress(data)
    return data.decode("utf-8", errors="replace")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("inputs", nargs="+", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--base-url", default="",
                    help="source page URL for relative links and custom-domain fingerprints")
    args = ap.parse_args(argv)
    rows = []
    for path in args.inputs:
        rows.extend(extract_findings(_read(path), source_url=args.base_url,
                                     source_context=str(path)))
    write_findings(args.out, rows)
    print(json.dumps({"inputs": len(args.inputs), "findings": len(rows),
                      "unique_rows": sum(1 for _ in args.out.open(encoding="utf-8")) - 1,
                      "output": str(args.out)}, indent=2))


if __name__ == "__main__":
    main()
