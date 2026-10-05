"""Local, source-agnostic ATS board inventory.

Discovery methods are deliberately replaceable.  A BuiltWith export, a public dataset, a DNS
scan, or one of the older tools only has to produce URLs; this tool owns the stable stages after
discovery:

    observations -> canonical boards -> validation evidence -> ranking -> explicit promotion

The DuckDB file is a disposable local working copy.  ``snapshot`` writes deterministic CSV
shards that Git can diff and merge; a fresh clone reconstructs DuckDB with ``restore``.  Nothing
contacts Mongo unless ``promote --execute`` is passed.

Examples (run from feed/):

    python tools/board_inventory.py ingest data/builtwith.csv \
        --method builtwith --source-version 2026-10-05 \
        --url-column Website --default-platform successfactors

    python tools/board_inventory.py ingest-url \
        https://huggingface.co/datasets/latmay/ats-career-page-urls/resolve/main/ats_career_page_urls.csv \
        --method latmay_huggingface --source-version v1.1 --license CC-BY-4.0 --execute

    python tools/board_inventory.py summary
    python tools/board_inventory.py export-prober data/inventory_candidates.json
    python tools/board_inventory.py import-prober data/prober.db
    python tools/board_inventory.py promote --target prod        # dry-run
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "board_inventory.duckdb"
DEFAULT_SNAPSHOT = ROOT / "tools" / "board_inventory_data"
SCHEMA_VERSION = 1
UA = "Mozilla/5.0 (compatible; pigeon-board-inventory/1.0; +job-board-catalog)"


# canonical platform name -> (short code, supported by the running feed)
# Unsupported platforms intentionally stay in the same inventory.  Their size and measured value
# are inputs to the decision to build an adapter; they must not reach Mongo before that adapter.
PLATFORMS = {
    "greenhouse": ("gh", True),
    "lever": ("lv", True),
    "ashby": ("as", True),
    "smartrecruiters": ("sr", True),
    "workable": ("wk", True),
    "breezy_hr": ("bz", True),
    "keka": ("ke", True),
    "zoho_recruit": ("zr", True),
    "greythr": ("gt", True),
    "zappyhire": ("zp", True),
    "oracle_cloud_hcm": ("oc", True),
    "taleo": ("tl", True),
    "icims": ("ic", True),
    "trakstar_hire": ("tk", True),
    "hirebridge": ("hb", True),
    "workday": ("wd", True),
    "successfactors": ("sf", False),
}

PLATFORM_ALIASES = {
    "gh": "greenhouse",
    "greenhouse": "greenhouse",
    "lv": "lever",
    "lever": "lever",
    "as": "ashby",
    "ashby": "ashby",
    "sr": "smartrecruiters",
    "smartrecruiters": "smartrecruiters",
    "smart_recruiters": "smartrecruiters",
    "wk": "workable",
    "workable": "workable",
    "bz": "breezy_hr",
    "breezy": "breezy_hr",
    "breezy_hr": "breezy_hr",
    "ke": "keka",
    "keka": "keka",
    "zr": "zoho_recruit",
    "zoho": "zoho_recruit",
    "zoho_recruit": "zoho_recruit",
    "gt": "greythr",
    "greythr": "greythr",
    "greyt_hr": "greythr",
    "zp": "zappyhire",
    "zappyhire": "zappyhire",
    "oc": "oracle_cloud_hcm",
    "oracle": "oracle_cloud_hcm",
    "oracle_cloud": "oracle_cloud_hcm",
    "oracle_cloud_hcm": "oracle_cloud_hcm",
    "oracle_recruiting_cloud": "oracle_cloud_hcm",
    "tl": "taleo",
    "taleo": "taleo",
    "ic": "icims",
    "icims": "icims",
    "tk": "trakstar_hire",
    "trakstar": "trakstar_hire",
    "trakstar_hire": "trakstar_hire",
    "recruiterbox": "trakstar_hire",
    "hb": "hirebridge",
    "hirebridge": "hirebridge",
    "wd": "workday",
    "workday": "workday",
    "sf": "successfactors",
    "successfactors": "successfactors",
    "success_factors": "successfactors",
    "sap_successfactors": "successfactors",
}

BOARD_URL = {
    "gh": "https://boards.greenhouse.io/{slug}",
    "lv": "https://jobs.lever.co/{slug}",
    "as": "https://jobs.ashbyhq.com/{slug}",
    "sr": "https://careers.smartrecruiters.com/{slug}",
    "wk": "https://apply.workable.com/{slug}",
    "bz": "https://{slug}.breezy.hr",
    "ke": "https://{slug}.keka.com/careers/",
    "zr": "https://{slug}.zohorecruit.com/jobs/Careers",
    "gt": "https://{slug}.greythr.com/hire/jobs",
    "zp": "https://recruitcareers.zappyhire.com/{slug}",
    "ic": "https://{slug}.icims.com/jobs/search",
    "tk": "https://{slug}.hire.trakstar.com/",
    "hb": "https://recruit.hirebridge.com/v3/jobs/list.aspx?cid={slug}",
}
UNSUPPORTED_BOARD_URL = {
    "recruitee": "https://{slug}.recruitee.com",
    "teamtailor": "https://{slug}.teamtailor.com",
    "rippling": "https://ats.rippling.com/{slug}/jobs",
}
PROBER_CODES = set(BOARD_URL) | {"wd"}
PROMOTABLE_CODES = set(BOARD_URL) | {"wd"}
VALIDATION_STATES = {
    "unvalidated", "live", "empty", "rejected", "invalid", "no_verdict", "blocked",
    "test", "staging", "historical",
}

URL_COLUMNS = ("canonical_url", "board_url", "career_url", "ats_url", "url", "website")
PLATFORM_COLUMNS = ("ats_platform", "platform", "ats", "vendor")
COMPANY_COLUMNS = ("company_name", "company", "employer", "name")
TRACKING_KEYS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
                 "gclid", "fbclid"}


@dataclass(frozen=True)
class DiscoveryRecord:
    url: str
    platform: str = ""
    company: str = ""
    source_record_id: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CanonicalBoard:
    board_id: str
    platform: str
    platform_code: str | None
    production_supported: bool
    canonical_url: str
    catalog_key: str | None
    candidate_ref: str | None
    metadata: dict


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha(*parts: object) -> str:
    raw = "\0".join(str(p or "") for p in parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _slug(value: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", (value or "").lower())).strip("_")


def normalize_platform(value: str) -> str:
    key = _slug(value) or "unknown"
    return PLATFORM_ALIASES.get(key, key)


def normalize_url(value: str) -> str | None:
    """Conservative URL normalization; identity-bearing ATS query parameters are preserved."""
    raw = (value or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw.lstrip("/")
    try:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        if "." not in host:
            return None
        port = parsed.port
        netloc = host
        if port and not ((parsed.scheme.lower() == "http" and port == 80) or
                         (parsed.scheme.lower() == "https" and port == 443)):
            netloc = f"{host}:{port}"
        path = re.sub(r"/{2,}", "/", parsed.path or "/")
        if path != "/":
            path = path.rstrip("/")
        query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                 if k.lower() not in TRACKING_KEYS]
        query.sort()
        return urlunsplit(("https", netloc, path, urlencode(query, doseq=True), ""))
    except (UnicodeError, ValueError):
        return None


def _path_part(parts, index=0):
    path = [p for p in parts.path.split("/") if p]
    return path[index] if len(path) > index else None


def _known_identity(platform: str, normalized_url: str):
    """Return (catalog_key, candidate_ref, canonical_url, metadata) when identity is provable."""
    p = urlsplit(normalized_url)
    host = (p.hostname or "").lower()
    code = PLATFORMS.get(platform, (None, False))[0]
    slug = None
    metadata = {}

    if code == "gh" and host in {"boards.greenhouse.io", "job-boards.greenhouse.io",
                                  "boards-api.greenhouse.io"}:
        slug = dict(parse_qsl(p.query)).get("for") or _path_part(p)
    elif code == "lv" and host == "jobs.lever.co":
        slug = _path_part(p)
    elif code == "as" and host == "jobs.ashbyhq.com":
        slug = _path_part(p)
    elif code == "sr" and host == "careers.smartrecruiters.com":
        slug = _path_part(p)
    elif code == "wk" and host == "apply.workable.com":
        slug = _path_part(p)
    elif code == "bz" and host.endswith(".breezy.hr"):
        slug = host.removesuffix(".breezy.hr").split(".")[-1]
    elif code == "ke" and host.endswith(".keka.com"):
        slug = host.removesuffix(".keka.com").split(".")[-1]
    elif code == "zr" and host.endswith(".zohorecruit.com"):
        slug = host.removesuffix(".zohorecruit.com").split(".")[-1]
    elif code == "gt" and host.endswith(".greythr.com"):
        slug = host.removesuffix(".greythr.com").split(".")[-1]
    elif code == "zp" and host == "recruitcareers.zappyhire.com":
        slug = _path_part(p)
    elif code == "ic" and host.endswith(".icims.com"):
        slug = host.removesuffix(".icims.com").split(".")[-1]
    elif code == "tk" and (host.endswith(".hire.trakstar.com") or
                           host.endswith(".recruiterbox.com")):
        suffix = ".hire.trakstar.com" if host.endswith(".hire.trakstar.com") \
            else ".recruiterbox.com"
        slug = host.removesuffix(suffix).split(".")[-1]
    elif code == "hb" and (host == "recruit.hirebridge.com" or host.endswith(".hirebridge.com")):
        slug = dict(parse_qsl(p.query)).get("cid")
    elif code == "tl" and host.endswith(".taleo.net"):
        zone = host.removesuffix(".taleo.net").split(".")[-1]
        path = [part for part in p.path.split("/") if part]
        if len(path) >= 2 and path[0].lower() == "careersection":
            section = path[1].lower()
            if zone and section:
                ref = f"{zone}/{section}"
                return f"tl:{ref}", ref, normalized_url, metadata
    elif code == "oc" and (host.endswith(".oraclecloud.com") or host.endswith(".ocs.oraclecloud.com")):
        return f"oc:{host}", host, normalized_url, metadata
    elif code == "wd" and ".myworkdayjobs.com" in host:
        labels = host.split(".")
        tenant = labels[0] if labels else None
        wd_host = next((label for label in labels if re.fullmatch(r"wd\d+", label)), None)
        path = [part for part in p.path.split("/") if part]
        # Browser links often prefix the real site with a locale, e.g. /en-US/Careers.
        # A locale-only URL is a landing page, not an exact Workday board identity.
        first_is_locale = bool(path and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", path[0]))
        site = path[1] if first_is_locale and len(path) > 1 else (
            None if first_is_locale else (path[0] if path else None))
        if tenant and wd_host and site:
            metadata = {"host": wd_host, "tenant": tenant, "site": site}
            canonical = f"https://{host}/{site}"
            return f"wd:{tenant}/{site}", tenant, canonical, metadata

    if slug:
        slug = slug.strip().lower()
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,126}", slug):
            canonical = BOARD_URL.get(code, normalized_url).format(slug=slug)
            return f"{code}:{slug}", slug, normalize_url(canonical) or canonical, metadata
    return None, None, normalized_url, metadata


def canonicalize(record: DiscoveryRecord, default_platform: str = "") -> CanonicalBoard | None:
    normalized = normalize_url(record.url)
    if not normalized:
        return None
    platform = normalize_platform(record.platform or default_platform)
    code, supported = PLATFORMS.get(platform, (None, False))
    catalog_key, candidate_ref, canonical, metadata = _known_identity(platform, normalized)
    board_id = catalog_key or f"web:{platform}:{_sha(platform, canonical)[:24]}"
    return CanonicalBoard(board_id, platform, code, supported, canonical, catalog_key,
                          candidate_ref, metadata)


def _first(row: dict, explicit: str | None, choices) -> tuple[str, object | None]:
    if explicit:
        return str(row.get(explicit) or ""), explicit
    lower = {str(k).lower(): k for k in row}
    for choice in choices:
        if choice in lower:
            key = lower[choice]
            return str(row.get(key) or ""), key
    return "", None


def _records_from_rows(rows, *, url_column=None, slug_column=None, platform_column=None,
                       company_column=None, default_platform=""):
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            continue
        url, url_key = _first(row, url_column, URL_COLUMNS)
        platform, platform_key = _first(row, platform_column, PLATFORM_COLUMNS)
        company, company_key = _first(row, company_column, COMPANY_COLUMNS)
        platform = platform or default_platform
        slug = str(row.get(slug_column) or "") if slug_column else ""
        if slug:
            canonical_platform = normalize_platform(platform)
            code = PLATFORMS.get(canonical_platform, (None, False))[0]
            template = BOARD_URL.get(code) or UNSUPPORTED_BOARD_URL.get(canonical_platform)
            if template:
                url = template.format(slug=slug.strip())
            elif not url:
                url = _candidate_url(platform, slug)
        used = {c for c in (url_key, slug_column, platform_key, company_key) if c is not None}
        metadata = {str(k): v for k, v in row.items() if k not in used and v not in (None, "")}
        yield DiscoveryRecord(url=url, platform=platform, company=company,
                              source_record_id=str(index), metadata=metadata)


def _candidate_url(platform: str, value: str) -> str:
    value = value.strip()
    canonical = normalize_platform(platform)
    code = PLATFORMS.get(canonical, (None, False))[0]
    template = BOARD_URL.get(code) or UNSUPPORTED_BOARD_URL.get(canonical)
    # Legacy candidate files contain slugs, not URLs. ``normalize_url('acme')`` is technically
    # a valid one-label hostname, so choose the known platform template before URL normalization.
    if template and not re.match(r"^(?:https?:)?//", value, re.I) and "/" not in value:
        return template.format(slug=value)
    return value


def read_records(data: bytes, *, fmt: str, url_column=None, slug_column=None,
                 platform_column=None, company_column=None, default_platform="",
                 json_provider_map=False, json_list_key="live") -> list[DiscoveryRecord]:
    text = data.decode("utf-8-sig", errors="replace")
    fmt = fmt.lower().lstrip(".")
    if fmt == "csv":
        return list(_records_from_rows(csv.DictReader(io.StringIO(text)),
                    url_column=url_column, slug_column=slug_column,
                    platform_column=platform_column,
                    company_column=company_column, default_platform=default_platform))
    if fmt in ("jsonl", "ndjson"):
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        return list(_records_from_rows(rows, url_column=url_column, slug_column=slug_column,
                    platform_column=platform_column, company_column=company_column,
                    default_platform=default_platform))
    if fmt == "json":
        loaded = json.loads(text)
        if json_provider_map:
            providers = loaded.get("providers", loaded) if isinstance(loaded, dict) else None
            if not isinstance(providers, dict):
                raise ValueError("provider-map JSON must be an object or contain providers={...}")
            records = []
            for platform, value in providers.items():
                entries = value.get(json_list_key, []) if isinstance(value, dict) else value
                if not isinstance(entries, list):
                    continue
                for index, entry in enumerate(entries, 1):
                    if isinstance(entry, list):
                        slug = str(entry[0]) if entry else ""
                        metadata = {"source_value": entry[1]} if len(entry) > 1 else {}
                    elif isinstance(entry, dict):
                        slug = str(entry.get("slug") or entry.get("id") or "")
                        metadata = {k: v for k, v in entry.items() if k not in {"slug", "id"}}
                    else:
                        slug, metadata = str(entry), {}
                    records.append(DiscoveryRecord(_candidate_url(platform, slug), platform,
                                   source_record_id=f"{platform}:{index}", metadata=metadata))
            return records
        if isinstance(loaded, list):
            return list(_records_from_rows(loaded, url_column=url_column,
                        slug_column=slug_column,
                        platform_column=platform_column, company_column=company_column,
                        default_platform=default_platform))
        if isinstance(loaded, dict) and all(isinstance(v, list) for v in loaded.values()):
            return [DiscoveryRecord(_candidate_url(platform, str(value)), str(platform),
                                    source_record_id=f"{platform}:{index}")
                    for platform, values in loaded.items() for index, value in enumerate(values, 1)]
        if isinstance(loaded, dict):
            return list(_records_from_rows([loaded], url_column=url_column,
                        slug_column=slug_column,
                        platform_column=platform_column, company_column=company_column,
                        default_platform=default_platform))
        raise ValueError("JSON must be an object, a list of objects, or {platform: [urls/slugs]}")
    if fmt in ("txt", "text"):
        return [DiscoveryRecord(_candidate_url(default_platform, line.strip()), default_platform,
                                source_record_id=str(index))
                for index, line in enumerate(text.splitlines(), 1) if line.strip()]
    raise ValueError(f"unsupported input format {fmt!r}; use csv, jsonl, json, or txt")


def _duckdb():
    try:
        import duckdb
        return duckdb
    except ImportError as exc:  # pragma: no cover - exercised only on a broken local install
        raise RuntimeError("duckdb is required; run `uv sync --frozen --group dev`") from exc


def _bulk_stage(cx, *, temp_table: str, target_table: str, columns: tuple[str, ...],
                rows: list[list]):
    """Load Python rows into a typed DuckDB temp table with one JSON copy operation."""
    quoted_columns = ", ".join(columns)
    cx.execute(f"DROP TABLE IF EXISTS {temp_table}")
    cx.execute(f"CREATE TEMP TABLE {temp_table} AS "
               f"SELECT {quoted_columns} FROM {target_table} WHERE false")
    if not rows:
        return
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False,
                                         encoding="utf-8", newline="\n") as handle:
            temp_path = Path(handle.name)
            for values in rows:
                handle.write(json.dumps(dict(zip(columns, values)), ensure_ascii=False,
                                        separators=(",", ":")) + "\n")
        sql_path = temp_path.as_posix().replace("'", "''")
        cx.execute(f"COPY {temp_table} FROM '{sql_path}' (FORMAT JSON)")
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class Inventory:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cx = _duckdb().connect(str(self.path))
        self._schema()

    def close(self):
        self.cx.close()

    def _schema(self):
        self.cx.execute("""
            CREATE TABLE IF NOT EXISTS inventory_meta (
                key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discovery_runs (
                run_id VARCHAR PRIMARY KEY, method VARCHAR NOT NULL, source_uri VARCHAR,
                source_version VARCHAR NOT NULL, input_sha256 VARCHAR NOT NULL, license VARCHAR,
                observed_at VARCHAR NOT NULL, finished_at VARCHAR, input_rows BIGINT DEFAULT 0,
                accepted_rows BIGINT DEFAULT 0, rejected_rows BIGINT DEFAULT 0,
                status VARCHAR NOT NULL, notes VARCHAR
            );
            CREATE TABLE IF NOT EXISTS boards (
                board_id VARCHAR PRIMARY KEY, platform VARCHAR NOT NULL, platform_code VARCHAR,
                production_supported BOOLEAN NOT NULL, canonical_url VARCHAR NOT NULL,
                catalog_key VARCHAR, candidate_ref VARCHAR, company_name VARCHAR,
                first_seen VARCHAR NOT NULL, last_seen VARCHAR NOT NULL,
                validation_status VARCHAR NOT NULL DEFAULT 'unvalidated',
                last_validated_at VARCHAR, total_jobs BIGINT, india_jobs BIGINT,
                fresh_india_jobs BIGINT, requests_per_visit DOUBLE, bytes_per_visit BIGINT,
                variant VARCHAR, confidence DOUBLE, promoted_at VARCHAR, metadata_json VARCHAR
            );
            CREATE TABLE IF NOT EXISTS observations (
                observation_id VARCHAR PRIMARY KEY, board_id VARCHAR NOT NULL, method VARCHAR NOT NULL,
                source_uri VARCHAR, source_version VARCHAR NOT NULL, first_seen VARCHAR NOT NULL,
                last_seen VARCHAR NOT NULL, last_run_id VARCHAR NOT NULL, occurrences BIGINT NOT NULL,
                raw_platform VARCHAR, raw_url VARCHAR, company_hint VARCHAR,
                source_record_id VARCHAR, evidence_json VARCHAR
            );
            CREATE TABLE IF NOT EXISTS validations (
                validation_id VARCHAR PRIMARY KEY, board_id VARCHAR NOT NULL, validator VARCHAR NOT NULL,
                checked_at VARCHAR NOT NULL, status VARCHAR NOT NULL, http_status INTEGER,
                total_jobs BIGINT, india_jobs BIGINT, fresh_india_jobs BIGINT,
                requests_per_visit DOUBLE, bytes_per_visit BIGINT, variant VARCHAR,
                confidence DOUBLE, details_json VARCHAR
            );
            CREATE TABLE IF NOT EXISTS promotions (
                promotion_id VARCHAR PRIMARY KEY, board_id VARCHAR NOT NULL, target VARCHAR NOT NULL,
                promoted_at VARCHAR NOT NULL, catalog_collection VARCHAR NOT NULL,
                catalog_key VARCHAR NOT NULL, result VARCHAR NOT NULL
            );
        """)
        self.cx.execute("INSERT INTO inventory_meta VALUES ('schema_version', ?) "
                        "ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                        [str(SCHEMA_VERSION)])

    def ingest(self, records: list[DiscoveryRecord], *, method: str, source_uri: str,
               source_version: str, input_sha256: str, license_name: str = "",
               observed_at: str | None = None, notes: str = "", default_platform: str = "",
               force: bool = False) -> dict:
        method = _slug(method)
        if not method:
            raise ValueError("method must contain at least one letter or number")
        source_version = source_version.strip()
        if not source_version:
            raise ValueError("source_version is required; use a date or immutable dataset revision")
        observed_at = observed_at or utc_now()
        run_id = _sha(method, source_version, input_sha256)
        existing = self.cx.execute(
            "SELECT status, accepted_rows, rejected_rows FROM discovery_runs WHERE run_id=?",
            [run_id]).fetchone()
        if existing and existing[0] == "complete" and not force:
            return {"run_id": run_id, "skipped": True, "input_rows": len(records),
                    "accepted_rows": existing[1], "rejected_rows": existing[2]}

        accepted = rejected = 0
        boards: dict[str, list] = {}
        observations: dict[str, list] = {}
        for record in records:
            board = canonicalize(record, default_platform)
            if board is None:
                rejected += 1
                continue
            accepted += 1
            board_meta = json.dumps(board.metadata, sort_keys=True, separators=(",", ":"))
            board_row = [board.board_id, board.platform, board.platform_code,
                         board.production_supported, board.canonical_url, board.catalog_key,
                         board.candidate_ref, record.company or None, observed_at, observed_at,
                         board_meta]
            previous_board = boards.get(board.board_id)
            if previous_board is None:
                boards[board.board_id] = board_row
            elif previous_board[7] is None and board_row[7] is not None:
                previous_board[7] = board_row[7]

            observation_id = _sha(method, board.board_id)
            raw_url = record.url if normalize_url(record.url) != board.canonical_url else None
            evidence = json.dumps(record.metadata, sort_keys=True, separators=(",", ":")) \
                if record.metadata else None
            observation_row = [observation_id, board.board_id, method, source_uri,
                               source_version, observed_at, observed_at, run_id, 1,
                               record.platform or None, raw_url, record.company or None,
                               record.source_record_id or None, evidence]
            previous_observation = observations.get(observation_id)
            if previous_observation is None:
                observations[observation_id] = observation_row
            else:
                previous_observation[8] += 1
                for index in range(9, 14):
                    if previous_observation[index] is None and observation_row[index] is not None:
                        previous_observation[index] = observation_row[index]

        self.cx.execute("BEGIN")
        try:
            self.cx.execute("DELETE FROM discovery_runs WHERE run_id=?", [run_id])
            self.cx.execute("""
                INSERT INTO discovery_runs
                (run_id, method, source_uri, source_version, input_sha256, license, observed_at,
                 status, notes) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)
            """, [run_id, method, source_uri, source_version, input_sha256, license_name,
                   observed_at, notes])
            board_columns = (
                "board_id", "platform", "platform_code", "production_supported",
                "canonical_url", "catalog_key", "candidate_ref", "company_name",
                "first_seen", "last_seen", "metadata_json",
            )
            _bulk_stage(self.cx, temp_table="staged_boards", target_table="boards",
                        columns=board_columns, rows=list(boards.values()))
            self.cx.execute("""
                INSERT INTO boards
                (board_id, platform, platform_code, production_supported, canonical_url,
                 catalog_key, candidate_ref, company_name, first_seen, last_seen, metadata_json)
                SELECT * FROM staged_boards
                ON CONFLICT (board_id) DO UPDATE SET
                  last_seen=excluded.last_seen,
                  company_name=COALESCE(NULLIF(boards.company_name, ''), excluded.company_name),
                  catalog_key=COALESCE(boards.catalog_key, excluded.catalog_key),
                  candidate_ref=COALESCE(boards.candidate_ref, excluded.candidate_ref),
                  metadata_json=CASE WHEN boards.metadata_json IS NULL
                                          OR boards.metadata_json IN ('', '{}')
                                     THEN excluded.metadata_json ELSE boards.metadata_json END
            """)
            observation_columns = (
                "observation_id", "board_id", "method", "source_uri", "source_version",
                "first_seen", "last_seen", "last_run_id", "occurrences", "raw_platform",
                "raw_url", "company_hint", "source_record_id", "evidence_json",
            )
            _bulk_stage(self.cx, temp_table="staged_observations", target_table="observations",
                        columns=observation_columns, rows=list(observations.values()))
            self.cx.execute("""
                INSERT INTO observations
                (observation_id, board_id, method, source_uri, source_version, first_seen,
                 last_seen, last_run_id, occurrences, raw_platform, raw_url, company_hint,
                 source_record_id, evidence_json)
                SELECT * FROM staged_observations
                ON CONFLICT (observation_id) DO UPDATE SET
                  source_version=excluded.source_version, last_seen=excluded.last_seen,
                  last_run_id=excluded.last_run_id,
                  occurrences=observations.occurrences + excluded.occurrences,
                  raw_platform=COALESCE(excluded.raw_platform, observations.raw_platform),
                  raw_url=COALESCE(excluded.raw_url, observations.raw_url),
                  company_hint=COALESCE(excluded.company_hint, observations.company_hint),
                  source_record_id=COALESCE(excluded.source_record_id,
                                            observations.source_record_id),
                  evidence_json=COALESCE(excluded.evidence_json, observations.evidence_json)
            """)
            self.cx.execute("""
                UPDATE discovery_runs SET finished_at=?, input_rows=?, accepted_rows=?,
                    rejected_rows=?, status='complete' WHERE run_id=?
            """, [utc_now(), len(records), accepted, rejected, run_id])
            self.cx.execute("COMMIT")
        except Exception:
            self.cx.execute("ROLLBACK")
            raise
        return {"run_id": run_id, "skipped": False, "input_rows": len(records),
                "accepted_rows": accepted, "rejected_rows": rejected}

    def completed_source_revision(self, *, method: str, source_uri: str,
                                  source_version: str) -> dict | None:
        """Find a completed immutable source revision without contacting that source again."""
        row = self.cx.execute("""
            SELECT run_id, input_rows, accepted_rows, rejected_rows
            FROM discovery_runs
            WHERE method=? AND source_uri=? AND source_version=? AND status='complete'
            ORDER BY finished_at DESC LIMIT 1
        """, [_slug(method), source_uri, source_version.strip()]).fetchone()
        if row is None:
            return None
        return {"run_id": row[0], "skipped": True, "input_rows": row[1],
                "accepted_rows": row[2], "rejected_rows": row[3],
                "reason": "source revision already imported"}

    def record_validation(self, *, board_id: str, validator: str, status: str,
                          checked_at: str | None = None, http_status: int | None = None,
                          total_jobs: int | None = None, india_jobs: int | None = None,
                          fresh_india_jobs: int | None = None,
                          requests_per_visit: float | None = None,
                          bytes_per_visit: int | None = None, variant: str | None = None,
                          confidence: float | None = None, details: dict | None = None) -> bool:
        if status not in VALIDATION_STATES - {"unvalidated"}:
            raise ValueError(f"unknown validation status {status!r}")
        if not self.cx.execute("SELECT 1 FROM boards WHERE board_id=?", [board_id]).fetchone():
            return False
        checked_at = checked_at or utc_now()
        detail_json = json.dumps(details or {}, sort_keys=True, separators=(",", ":"))
        validation_id = _sha(board_id, validator, checked_at, status, http_status, detail_json)
        self.cx.execute("""
            INSERT INTO validations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (validation_id) DO NOTHING
        """, [validation_id, board_id, validator, checked_at, status, http_status,
               total_jobs, india_jobs, fresh_india_jobs, requests_per_visit, bytes_per_visit,
               variant, confidence, detail_json])
        current = self.cx.execute(
            "SELECT last_validated_at FROM boards WHERE board_id=?", [board_id]).fetchone()[0]
        if current is None or checked_at >= current:
            self.cx.execute("""
                UPDATE boards SET validation_status=?, last_validated_at=?,
                    total_jobs=COALESCE(?, total_jobs), india_jobs=COALESCE(?, india_jobs),
                    fresh_india_jobs=COALESCE(?, fresh_india_jobs),
                    requests_per_visit=COALESCE(?, requests_per_visit),
                    bytes_per_visit=COALESCE(?, bytes_per_visit),
                    variant=COALESCE(?, variant), confidence=COALESCE(?, confidence)
                WHERE board_id=?
            """, [status, checked_at, total_jobs, india_jobs, fresh_india_jobs,
                   requests_per_visit, bytes_per_visit, variant, confidence, board_id])
        return True

    def record_validations(self, rows: list[dict]) -> tuple[int, int]:
        """Bulk-merge validator evidence. Returns (matched boards, unmatched rows)."""
        values = []
        for row in rows:
            status = row["status"]
            if status not in VALIDATION_STATES - {"unvalidated"}:
                raise ValueError(f"unknown validation status {status!r}")
            details = row.get("details") or {}
            detail_json = json.dumps(details, sort_keys=True, separators=(",", ":"))
            checked_at = row.get("checked_at") or utc_now()
            validation_id = _sha(row["board_id"], row["validator"], checked_at, status,
                                 row.get("http_status"), detail_json)
            values.append([
                validation_id, row["board_id"], row["validator"], checked_at, status,
                row.get("http_status"), row.get("total_jobs"), row.get("india_jobs"),
                row.get("fresh_india_jobs"), row.get("requests_per_visit"),
                row.get("bytes_per_visit"), row.get("variant"), row.get("confidence"),
                detail_json,
            ])
        columns = tuple(_table_columns(self.cx, "validations"))
        _bulk_stage(self.cx, temp_table="staged_validations", target_table="validations",
                    columns=columns, rows=values)
        matched = self.cx.execute("""
            SELECT count(*) FROM staged_validations staged
            JOIN boards target USING (board_id)
        """).fetchone()[0]
        self.cx.execute("""
            INSERT INTO validations SELECT staged.* FROM staged_validations staged
            JOIN boards target USING (board_id)
            ON CONFLICT (validation_id) DO NOTHING
        """)
        self.cx.execute("""
            CREATE OR REPLACE TEMP TABLE staged_latest_validations AS
            SELECT staged.* FROM staged_validations staged JOIN boards target USING (board_id)
            QUALIFY row_number() OVER (
                PARTITION BY staged.board_id ORDER BY staged.checked_at DESC
            ) = 1
        """)
        self.cx.execute("""
            UPDATE boards AS target SET
                validation_status=staged.status,
                last_validated_at=staged.checked_at,
                total_jobs=COALESCE(staged.total_jobs, target.total_jobs),
                india_jobs=COALESCE(staged.india_jobs, target.india_jobs),
                fresh_india_jobs=COALESCE(staged.fresh_india_jobs, target.fresh_india_jobs),
                requests_per_visit=COALESCE(staged.requests_per_visit,
                                            target.requests_per_visit),
                bytes_per_visit=COALESCE(staged.bytes_per_visit, target.bytes_per_visit),
                variant=COALESCE(staged.variant, target.variant),
                confidence=COALESCE(staged.confidence, target.confidence)
            FROM staged_latest_validations staged
            WHERE target.board_id=staged.board_id
              AND (target.last_validated_at IS NULL
                   OR staged.checked_at >= target.last_validated_at)
        """)
        return matched, len(values) - matched

    def summary(self) -> list[dict]:
        rows = self.cx.execute("""
            SELECT platform, any_value(platform_code) AS code,
                   bool_or(production_supported) AS supported,
                   count(*) AS candidates,
                   count(*) FILTER (WHERE validation_status='live') AS live,
                   count(*) FILTER (WHERE validation_status='empty') AS empty,
                   count(*) FILTER (WHERE validation_status IN ('rejected','invalid','test','staging'))
                       AS rejected,
                   count(*) FILTER (WHERE total_jobs IS NOT NULL OR india_jobs IS NOT NULL
                                    OR fresh_india_jobs IS NOT NULL) AS measured,
                   coalesce(sum(total_jobs), 0) AS jobs,
                   coalesce(sum(india_jobs), 0) AS india_jobs,
                   coalesce(sum(fresh_india_jobs), 0) AS fresh_india_jobs,
                   avg(requests_per_visit) FILTER (WHERE requests_per_visit IS NOT NULL)
                       AS avg_requests
            FROM boards GROUP BY platform ORDER BY candidates DESC, platform
        """).fetchall()
        cols = [d[0] for d in self.cx.description]
        return [dict(zip(cols, row)) for row in rows]

    def source_summary(self) -> list[dict]:
        rows = self.cx.execute("""
            WITH evidence AS (
                SELECT o.method, o.board_id, b.validation_status,
                       count(*) OVER (PARTITION BY o.board_id) AS method_count,
                       row_number() OVER (
                           PARTITION BY o.board_id ORDER BY o.first_seen, o.method
                       ) AS discovery_order
                FROM observations o JOIN boards b USING (board_id)
            )
            SELECT method, count(*) AS candidates,
                   count(*) FILTER (WHERE validation_status='live') AS live,
                   count(*) FILTER (WHERE discovery_order=1) AS first_discoveries,
                   count(*) FILTER (WHERE method_count=1) AS unique_candidates,
                   count(*) FILTER (WHERE method_count=1 AND validation_status='live')
                       AS unique_live
            FROM evidence GROUP BY method ORDER BY candidates DESC, method
        """).fetchall()
        cols = [d[0] for d in self.cx.description]
        return [dict(zip(cols, row)) for row in rows]

    def source_overlap(self, *, platform: str = "", live_only: bool = False) -> list[dict]:
        """Return pairwise method overlap without pretending it is a population estimate.

        Capture-recapture is only meaningful for comparable, independently sampled sources.
        This report supplies the observed counts; it deliberately leaves the decision about
        source independence to the operator.
        """
        filters = []
        params = []
        if platform:
            filters.append("b.platform=?")
            params.append(normalize_platform(platform))
        if live_only:
            filters.append("b.validation_status='live'")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        rows = self.cx.execute(f"""
            WITH evidence AS (
                SELECT DISTINCT o.method, o.board_id
                FROM observations o JOIN boards b USING (board_id){where}
            ), sizes AS (
                SELECT method, count(*) AS candidates FROM evidence GROUP BY method
            )
            SELECT a.method AS method_a, b.method AS method_b,
                   sa.candidates AS candidates_a, sb.candidates AS candidates_b,
                   count(*) AS intersection,
                   sa.candidates + sb.candidates - count(*) AS union_size,
                   round(100.0 * count(*) /
                         greatest(1, least(sa.candidates, sb.candidates)), 2)
                       AS smaller_source_covered_pct
            FROM evidence a JOIN evidence b
              ON a.board_id=b.board_id AND a.method < b.method
            JOIN sizes sa ON sa.method=a.method
            JOIN sizes sb ON sb.method=b.method
            GROUP BY a.method, b.method, sa.candidates, sb.candidates
            ORDER BY intersection DESC, method_a, method_b
        """, params).fetchall()
        cols = [d[0] for d in self.cx.description]
        return [dict(zip(cols, row)) for row in rows]

    def status_summary(self, *, platform: str = "") -> list[dict]:
        params = []
        where = ""
        if platform:
            where = "WHERE platform=?"
            params.append(normalize_platform(platform))
        rows = self.cx.execute(f"""
            SELECT platform, validation_status AS status, count(*) AS boards
            FROM boards {where}
            GROUP BY platform, validation_status
            ORDER BY platform, boards DESC, status
        """, params).fetchall()
        cols = [d[0] for d in self.cx.description]
        return [dict(zip(cols, row)) for row in rows]

    def prober_candidates(self, include_validated=False) -> dict[str, list[str]]:
        condition = "" if include_validated else "AND validation_status='unvalidated'"
        rows = self.cx.execute(f"""
            SELECT platform_code, candidate_ref FROM boards
            WHERE production_supported AND platform_code IS NOT NULL
              AND candidate_ref IS NOT NULL {condition}
            ORDER BY platform_code, candidate_ref
        """).fetchall()
        out = {}
        for code, candidate in rows:
            if code in PROBER_CODES:
                out.setdefault(code, []).append(candidate)
        return {code: sorted(set(values)) for code, values in sorted(out.items())}


TABLES = ("discovery_runs", "boards", "observations", "validations", "promotions")


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _write_csv(path: Path, rows: list[dict], columns: list[str]):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows({column: _json_value(row.get(column)) for column in columns}
                         for row in rows)
    os.replace(tmp, path)


def _table_dicts(cx, table: str, order_by: str) -> list[dict]:
    rows = cx.execute(f"SELECT * FROM {table} ORDER BY {order_by}").fetchall()
    cols = [d[0] for d in cx.description]
    return [dict(zip(cols, row)) for row in rows]


def _table_columns(cx, table: str) -> list[str]:
    return [row[1] for row in cx.execute(f"PRAGMA table_info('{table}')").fetchall()]


def snapshot(inv: Inventory, out_dir: Path | str = DEFAULT_SNAPSHOT) -> dict:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    board_dir, observation_dir = out / "boards", out / "observations"
    board_dir.mkdir(exist_ok=True)
    observation_dir.mkdir(exist_ok=True)

    files: list[tuple[Path, int]] = []
    board_platforms = [r[0] for r in inv.cx.execute(
        "SELECT DISTINCT platform FROM boards ORDER BY platform").fetchall()]
    expected_boards = set()
    all_boards = _table_dicts(inv.cx, "boards", "platform, board_id")
    for platform in board_platforms:
        filename = f"{_slug(platform)}.csv"
        expected_boards.add(filename)
        rows = [row for row in all_boards if row["platform"] == platform]
        path = board_dir / filename
        _write_csv(path, rows, _table_columns(inv.cx, "boards"))
        files.append((path, len(rows)))
    for stale in list(board_dir.glob("*.jsonl")) + list(board_dir.glob("*.csv")):
        if stale.name not in expected_boards:
            stale.unlink()

    methods = [r[0] for r in inv.cx.execute(
        "SELECT DISTINCT method FROM observations ORDER BY method").fetchall()]
    expected_observations = set()
    all_observations = _table_dicts(inv.cx, "observations", "method, board_id")
    for method in methods:
        filename = f"{_slug(method)}.csv"
        expected_observations.add(filename)
        rows = [row for row in all_observations if row["method"] == method]
        path = observation_dir / filename
        _write_csv(path, rows, _table_columns(inv.cx, "observations"))
        files.append((path, len(rows)))
    for stale in list(observation_dir.glob("*.jsonl")) + list(observation_dir.glob("*.csv")):
        if stale.name not in expected_observations:
            stale.unlink()

    for table, order in (("discovery_runs", "run_id"), ("validations", "validation_id"),
                         ("promotions", "promotion_id")):
        path = out / f"{table}.csv"
        rows = _table_dicts(inv.cx, table, order)
        _write_csv(path, rows, _table_columns(inv.cx, table))
        files.append((path, len(rows)))
        (out / f"{table}.jsonl").unlink(missing_ok=True)

    manifest_files = []
    for path, row_count in sorted(files):
        data = path.read_bytes()
        manifest_files.append({"path": path.relative_to(out).as_posix(), "bytes": len(data),
                               "sha256": hashlib.sha256(data).hexdigest(),
                               "rows": row_count})
    counts = {table: inv.cx.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
              for table in TABLES}
    manifest = {"schema_version": SCHEMA_VERSION, "counts": counts, "files": manifest_files}
    manifest_path = out / "manifest.json"
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
                   newline="\n")
    os.replace(tmp, manifest_path)
    return manifest


def restore(snapshot_dir: Path | str, db_path: Path | str, *, force=False) -> dict:
    source = Path(snapshot_dir).resolve()
    manifest_path = source / "manifest.json"
    if not manifest_path.exists():
        raise ValueError(f"snapshot manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"snapshot schema {manifest.get('schema_version')} != {SCHEMA_VERSION}")
    for entry in manifest.get("files", []):
        path = source / entry["path"]
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"snapshot file is missing or changed: {entry['path']}")
    target = Path(db_path).resolve()
    if target.exists() and not force:
        raise ValueError(f"refusing to replace existing inventory {target}; pass --force")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".restore")
    if temp.exists():
        temp.unlink()
    inv = Inventory(temp)
    try:
        files_by_table = {
            "discovery_runs": [source / "discovery_runs.csv"],
            "boards": sorted((source / "boards").glob("*.csv")),
            "observations": sorted((source / "observations").glob("*.csv")),
            "validations": [source / "validations.csv"],
            "promotions": [source / "promotions.csv"],
        }
        for table in TABLES:
            for path in files_by_table[table]:
                sql_path = path.resolve().as_posix().replace("'", "''")
                inv.cx.execute(
                    f"COPY {table} FROM '{sql_path}' (FORMAT CSV, HEADER TRUE, NULL '')")
    finally:
        inv.close()
    os.replace(temp, target)
    return manifest.get("counts", {})


def _input_format(path_or_url: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    path = Path(urlsplit(path_or_url).path)
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "gz":
        suffix = path.with_suffix("").suffix.lower().lstrip(".")
    return suffix or "csv"


def _open_inventory(db: Path, snapshot_dir: Path) -> Inventory:
    if not db.exists() and (snapshot_dir / "manifest.json").exists():
        restore(snapshot_dir, db)
    return Inventory(db)


def _print_summary(rows: list[dict]):
    headers = ("platform", "code", "supported", "candidates", "live", "measured",
               "jobs", "india_jobs", "fresh_india_jobs", "avg_requests")
    print("  ".join(f"{h:>16}" for h in headers))
    for row in rows:
        rendered = []
        for header in headers:
            value = row.get(header)
            if isinstance(value, float):
                value = f"{value:.1f}"
            rendered.append(f"{str(value if value is not None else '-'):>16}")
        print("  ".join(rendered))


def _print_source_summary(rows: list[dict]):
    headers = ("method", "candidates", "live", "first_discoveries",
               "unique_candidates", "unique_live")
    print("  ".join(f"{header:>20}" for header in headers))
    for row in rows:
        print("  ".join(f"{str(row[header]):>20}" for header in headers))


def _print_overlap(rows: list[dict]):
    headers = ("method_a", "method_b", "candidates_a", "candidates_b", "intersection",
               "union_size", "smaller_source_covered_pct")
    print("  ".join(f"{header:>24}" for header in headers))
    for row in rows:
        print("  ".join(f"{str(row[header]):>24}" for header in headers))


def _load_env():
    env_path = ROOT / ".env"
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
    except Exception:
        pass


def _cmd_ingest(args, remote=False):
    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        source_uri = args.source_uri or args.input
        if remote:
            if not args.execute:
                raise ValueError("refusing network access without --execute")
            if not args.force:
                completed = inv.completed_source_revision(
                    method=args.method, source_uri=source_uri,
                    source_version=args.source_version)
                if completed:
                    print(json.dumps(completed, indent=2, sort_keys=True))
                    return
            req = urllib.request.Request(args.input, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as response:
                data = response.read()
        else:
            path = Path(args.input)
            data = path.read_bytes()
            source_uri = args.source_uri or str(path)
        checksum = hashlib.sha256(data).hexdigest()
        if urlsplit(args.input).path.lower().endswith(".gz"):
            data = gzip.decompress(data)
        records = read_records(data, fmt=_input_format(args.input, args.format),
                               url_column=args.url_column,
                               slug_column=args.slug_column,
                               platform_column=args.platform_column,
                               company_column=args.company_column,
                               default_platform=args.default_platform,
                               json_provider_map=args.json_provider_map,
                               json_list_key=args.json_list_key)
        input_record_count = len(records)
        for requirement in args.where:
            if "=" not in requirement:
                raise ValueError("--where must be metadata_column=value")
            column, expected = requirement.split("=", 1)
            records = [record for record in records
                       if str(record.metadata.get(column, "")).casefold() == expected.casefold()]
        if args.exclude_regex:
            patterns = [re.compile(value, re.I) for value in args.exclude_regex]
            records = [record for record in records if not any(
                pattern.search(" ".join((record.url, record.platform, record.company)))
                for pattern in patterns)]
        result = inv.ingest(records, method=args.method, source_uri=source_uri,
                            source_version=args.source_version, input_sha256=checksum,
                            license_name=args.license, observed_at=args.observed_at,
                            notes=args.notes, default_platform=args.default_platform,
                            force=args.force)
        result["filtered_rows"] = input_record_count - len(records)
        if not args.no_snapshot:
            result["snapshot"] = snapshot(inv, args.snapshot_dir)["counts"]
    finally:
        inv.close()
    print(json.dumps(result, indent=2, sort_keys=True))


def _cmd_import_prober(args):
    inv = _open_inventory(args.db, args.snapshot_dir)
    sq = sqlite3.connect(args.checkpoint)
    try:
        if getattr(args, "add_live_missing", False):
            live_records = [DiscoveryRecord(
                _candidate_url(code, candidate), code, source_record_id=f"{code}:{candidate}",
                metadata={"checkpoint": str(args.checkpoint)})
                for code, candidate in sq.execute(
                    "SELECT platform, slug FROM probed WHERE ok=1 AND platform<>'wd' "
                    "ORDER BY platform, slug")]
            checkpoint_bytes = Path(args.checkpoint).read_bytes()
            inv.ingest(
                live_records, method=f"{args.validator}_live_hits",
                source_uri=str(args.checkpoint), source_version=hashlib.sha256(
                    checkpoint_bytes).hexdigest(), input_sha256=hashlib.sha256(
                    checkpoint_bytes).hexdigest(), notes="Positive results from existing prober")
        existing = {row[0] for row in inv.cx.execute("SELECT board_id FROM boards").fetchall()}
        total = sq.execute("SELECT count(*) FROM probed WHERE platform<>'wd'").fetchone()[0]
        validations = [{
            "board_id": f"{code}:{candidate}", "validator": args.validator,
            "status": "live" if ok else "rejected",
            "checked_at": datetime.fromtimestamp(ts, timezone.utc).replace(
                microsecond=0).isoformat(),
            "http_status": http_status,
            "details": {"candidate": candidate, "platform_code": code},
        } for code, candidate, ok, http_status, ts in sq.execute(
            "SELECT platform, slug, ok, status, ts FROM probed WHERE platform<>'wd' "
            "ORDER BY platform, slug") if f"{code}:{candidate}" in existing]
        matched, _ignored = inv.record_validations(validations)
        unmatched = total - matched
        if not args.no_snapshot:
            snapshot(inv, args.snapshot_dir)
    finally:
        sq.close()
        inv.close()
    print(json.dumps({"matched": matched, "unmatched": unmatched}, indent=2))


def _optional_number(value, cast):
    if value in (None, ""):
        return None
    return cast(value)


def _cmd_import_validations(args):
    """Import source-specific validator CSV without giving it a Mongo write path."""
    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        rows = list(csv.DictReader(args.input.open(encoding="utf-8-sig", newline="")))
        values = []
        invalid_rows = 0
        for row in rows:
            board_id = str(row.get("board_id") or "").strip()
            if not board_id:
                record = DiscoveryRecord(
                    str(row.get("canonical_url") or row.get("url") or ""),
                    str(row.get("ats_platform") or row.get("platform") or ""))
                board = canonicalize(record)
                board_id = board.board_id if board else ""
            status = str(row.get("status") or "").strip().lower()
            if not board_id or status not in VALIDATION_STATES:
                invalid_rows += 1
                continue
            details = row.get("details_json") or ""
            try:
                details = json.loads(details) if details else {}
            except json.JSONDecodeError:
                details = {"raw_details": details}
            values.append({
                "board_id": board_id,
                "validator": str(row.get("validator") or args.validator),
                "status": status,
                "checked_at": str(row.get("checked_at") or utc_now()),
                "http_status": _optional_number(row.get("http_status"), int),
                "total_jobs": _optional_number(row.get("total_jobs"), int),
                "india_jobs": _optional_number(row.get("india_jobs"), int),
                "fresh_india_jobs": _optional_number(row.get("fresh_india_jobs"), int),
                "requests_per_visit": _optional_number(row.get("requests_per_visit"), float),
                "bytes_per_visit": _optional_number(row.get("bytes_per_visit"), int),
                "variant": str(row.get("variant") or "") or None,
                "confidence": _optional_number(row.get("confidence"), float),
                "details": details,
            })
        matched, unmatched = inv.record_validations(values)
        if not args.no_snapshot:
            snapshot(inv, args.snapshot_dir)
    finally:
        inv.close()
    print(json.dumps({"input_rows": len(rows), "valid_rows": len(values),
                      "invalid_rows": invalid_rows, "matched": matched,
                      "unmatched": unmatched}, indent=2))


def _cmd_remove_method(args):
    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        method = _slug(args.method)
        observations = inv.cx.execute(
            "SELECT count(*) FROM observations WHERE method=?", [method]).fetchone()[0]
        orphaned = inv.cx.execute("""
            SELECT count(*) FROM boards b
            WHERE EXISTS (SELECT 1 FROM observations o WHERE o.board_id=b.board_id AND o.method=? )
              AND NOT EXISTS (SELECT 1 FROM observations o WHERE o.board_id=b.board_id AND o.method<>?)
        """, [method, method]).fetchone()[0]
        report = {"method": method, "observations": observations,
                  "boards_with_no_other_source": orphaned,
                  "mode": "execute" if args.execute else "dry-run"}
        if args.execute and observations:
            inv.cx.execute("BEGIN")
            try:
                inv.cx.execute("DELETE FROM observations WHERE method=?", [method])
                inv.cx.execute("DELETE FROM discovery_runs WHERE method=?", [method])
                inv.cx.execute("""
                    DELETE FROM validations WHERE board_id IN (
                        SELECT b.board_id FROM boards b LEFT JOIN observations o USING (board_id)
                        WHERE o.board_id IS NULL)
                """)
                inv.cx.execute("""
                    DELETE FROM promotions WHERE board_id IN (
                        SELECT b.board_id FROM boards b LEFT JOIN observations o USING (board_id)
                        WHERE o.board_id IS NULL)
                """)
                inv.cx.execute("""DELETE FROM boards WHERE board_id NOT IN (
                    SELECT DISTINCT board_id FROM observations)""")
                inv.cx.execute("""
                    UPDATE boards AS b SET
                      first_seen=s.first_seen, last_seen=s.last_seen
                    FROM (SELECT board_id, min(first_seen) AS first_seen,
                                 max(last_seen) AS last_seen
                          FROM observations GROUP BY board_id) s
                    WHERE b.board_id=s.board_id
                """)
                inv.cx.execute("COMMIT")
            except Exception:
                inv.cx.execute("ROLLBACK")
                raise
            if not args.no_snapshot:
                report["snapshot"] = snapshot(inv, args.snapshot_dir)["counts"]
    finally:
        inv.close()
    print(json.dumps(report, indent=2, sort_keys=True))


def _catalog_version(db) -> str:
    versions = []
    for key in ("ats_boards_version", "workday_boards_version"):
        document = db.registry_meta.find_one({"_id": key}) or {}
        value = document.get("version", document.get("value", document.get("updated_at", "missing")))
        versions.append(f"{key}={value}")
    return ";".join(versions)


def _cmd_import_catalog(args):
    """Read the current Mongo catalog into the inventory; this command has no write call."""
    if not args.execute:
        raise ValueError("refusing network access without --execute")
    _load_env()
    uri = args.mongo_uri or (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                             else os.getenv("MONGO_URI"))
    if not uri:
        raise ValueError(f"no Mongo URI configured for target {args.target}")
    from pymongo import MongoClient

    client = MongoClient(uri, serverSelectionTimeoutMS=20_000)
    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        mongo = client[args.db_name]
        version = _catalog_version(mongo)
        records = []
        marks = []
        identity_rows = []
        for document in mongo.ats_boards.find({}, {
                "ats": 1, "slug": 1, "board_url": 1, "company_name": 1, "source": 1,
                "is_active": 1, "last_checked_at": 1, "total_count": 1, "india_count": 1}):
            code = str(document.get("ats") or "")
            slug = str(document.get("slug") or "")
            url = document.get("board_url") or _candidate_url(code, slug)
            records.append(DiscoveryRecord(
                url=str(url), platform=code, company=str(document.get("company_name") or ""),
                source_record_id=str(document.get("_id") or ""),
                metadata={"catalog_source": document.get("source"),
                          "catalog_active": document.get("is_active", True)}))
            identity_rows.append((document, records[-1]))
        for document in mongo.workday_boards.find({}, {
                "host": 1, "tenant": 1, "site": 1, "company_name": 1, "source": 1,
                "is_active": 1, "last_checked_at": 1, "total_count": 1, "india_count": 1}):
            host, site = str(document.get("host") or ""), str(document.get("site") or "")
            url = f"https://{host}/{site}" if host and site else ""
            records.append(DiscoveryRecord(
                url=url, platform="workday", company=str(document.get("company_name") or ""),
                source_record_id=str(document.get("_id") or ""),
                metadata={"catalog_source": document.get("source"),
                          "catalog_active": document.get("is_active", True)}))
            identity_rows.append((document, records[-1]))

        fingerprint_rows = sorted((record.platform, record.url, record.source_record_id)
                                  for record in records)
        checksum = hashlib.sha256(json.dumps(fingerprint_rows, ensure_ascii=False,
                                             separators=(",", ":")).encode()).hexdigest()
        observed_at = utc_now()
        result = inv.ingest(
            records, method=f"pigeon_{args.target}_catalog", source_uri=f"mongo:{args.db_name}",
            source_version=version, input_sha256=checksum, license_name="first-party",
            observed_at=observed_at, notes="Read-only import of Pigeon board catalogs")

        for document, record in identity_rows:
            board = canonicalize(record)
            if board is None:
                continue
            checked = document.get("last_checked_at")
            checked_at = (datetime.fromtimestamp(checked, timezone.utc).replace(
                          microsecond=0).isoformat() if isinstance(checked, (int, float))
                          else observed_at)
            status = "live" if document.get("is_active", True) is not False else "historical"
            marks.append([board.board_id, status, checked_at, document.get("total_count"),
                          document.get("india_count")])
        mark_columns = ("board_id", "validation_status", "last_validated_at", "total_jobs",
                        "india_jobs")
        _bulk_stage(inv.cx, temp_table="staged_catalog_marks", target_table="boards",
                    columns=mark_columns, rows=marks)
        inv.cx.execute("""
            UPDATE boards AS target SET validation_status=staged.validation_status,
                last_validated_at=staged.last_validated_at,
                total_jobs=staged.total_jobs, india_jobs=staged.india_jobs
            FROM staged_catalog_marks AS staged WHERE target.board_id=staged.board_id
        """)
        if not args.no_snapshot:
            result["snapshot"] = snapshot(inv, args.snapshot_dir)["counts"]
        result["catalog_rows"] = len(records)
        print(json.dumps(result, indent=2, sort_keys=True))
    finally:
        inv.close()
        client.close()


def _cmd_promote(args):
    inv = _open_inventory(args.db, args.snapshot_dir)
    try:
        params = []
        where = ["validation_status='live'", "production_supported",
                 "platform_code IS NOT NULL", "candidate_ref IS NOT NULL",
                 "catalog_key IS NOT NULL"]
        if args.platform:
            codes = [v.strip() for v in args.platform.split(",") if v.strip()]
            where.append("platform_code IN (" + ",".join("?" for _ in codes) + ")")
            params.extend(codes)
        rows = inv.cx.execute("SELECT board_id, platform_code, candidate_ref FROM boards WHERE " +
                              " AND ".join(where) + " ORDER BY platform_code, candidate_ref",
                              params).fetchall()
        rows = [row for row in rows if row[1] in PROMOTABLE_CODES]
        if args.limit:
            rows = rows[:args.limit]
        counts = {}
        for _board_id, code, _candidate in rows:
            counts[code] = counts.get(code, 0) + 1
        print(json.dumps({"mode": "execute" if args.execute else "dry-run",
                          "target": args.target, "eligible": len(rows),
                          "by_platform": counts}, indent=2, sort_keys=True))
        if not args.execute or not rows:
            return
        _load_env()
        uri = args.mongo_uri or (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                                 else os.getenv("MONGO_URI"))
        if not uri:
            raise ValueError(f"no Mongo URI configured for target {args.target}")
        from pymongo import MongoClient
        sys.path.insert(0, str(ROOT / "tools"))
        import ats_prober
        db = MongoClient(uri)[args.db_name]
        active = db.ats_boards.count_documents({"is_active": {"$ne": False}})
        existing = {d["_id"] for d in db.ats_boards.find(
            {"_id": {"$in": [bid for bid, code, _ in rows if code != "wd"]}}, {"_id": 1})}
        new_count = sum(1 for bid, code, _ in rows if code != "wd" and bid not in existing)
        if active + new_count > args.capacity:
            raise ValueError(f"promotion would exceed ATS capacity: {active}+{new_count}>"
                             f"{args.capacity}")
        promoted_at = utc_now()
        for code in sorted(counts):
            selected = [(bid, candidate) for bid, row_code, candidate in rows
                        if row_code == code]
            if code == "wd":
                print("[wd] skipped: Workday needs the exact host/tenant/site promotion path")
                continue
            result = ats_prober.upsert(db, code, [candidate for _, candidate in selected],
                                       source="board_inventory")
            for board_id, _candidate in selected:
                promotion_id = _sha(board_id, args.target, promoted_at)
                inv.cx.execute("INSERT INTO promotions VALUES (?, ?, ?, ?, ?, ?, ?)",
                               [promotion_id, board_id, args.target, promoted_at, "ats_boards",
                                board_id, json.dumps(result, sort_keys=True)])
                inv.cx.execute("UPDATE boards SET promoted_at=? WHERE board_id=?",
                               [promoted_at, board_id])
            print(f"[{code}] {result}")
        if not args.no_snapshot:
            snapshot(inv, args.snapshot_dir)
    finally:
        inv.close()


def _common_ingest(parser, *, remote=False):
    parser.add_argument("input", help="local input path" if not remote else "public HTTPS URL")
    parser.add_argument("--method", required=True,
                        help="stable discovery-method name, e.g. builtwith or latmay_huggingface")
    parser.add_argument("--source-version", required=True,
                        help="date, export id, or immutable dataset revision")
    parser.add_argument("--source-uri")
    parser.add_argument("--license", default="")
    parser.add_argument("--observed-at", help="ISO timestamp; default is import time")
    parser.add_argument("--notes", default="")
    parser.add_argument("--format", choices=["csv", "jsonl", "ndjson", "json", "txt"])
    parser.add_argument("--url-column")
    parser.add_argument("--slug-column",
                        help="identifier column; combined with each row's platform URL template")
    parser.add_argument("--platform-column")
    parser.add_argument("--company-column")
    parser.add_argument("--default-platform", default="")
    parser.add_argument("--where", action="append", default=[],
                        help="keep rows whose unused metadata column equals a value, e.g. verified=true")
    parser.add_argument("--exclude-regex", action="append", default=[],
                        help="drop rows whose URL/platform/company matches this regex; repeatable")
    parser.add_argument("--json-provider-map", action="store_true",
                        help="read JSON shaped as providers -> platform -> live -> slug rows")
    parser.add_argument("--json-list-key", default="live",
                        help="list key inside each provider for --json-provider-map")
    parser.add_argument("--force", action="store_true",
                        help="reprocess an already completed method+version+checksum")
    parser.add_argument("--no-snapshot", action="store_true",
                        help="update only local DuckDB; do not refresh Git snapshot files")
    if remote:
        parser.add_argument("--execute", action="store_true",
                            help="required safety latch: download the public URL")


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB,
                    help=f"disposable DuckDB working copy (default: {DEFAULT_DB})")
    ap.add_argument("--snapshot-dir", type=Path, default=DEFAULT_SNAPSHOT,
                    help=f"Git-tracked canonical snapshot (default: {DEFAULT_SNAPSHOT})")
    sub = ap.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create or open the local DuckDB inventory")
    init.set_defaults(func=lambda a: Inventory(a.db).close())

    ingest = sub.add_parser("ingest", help="ingest a local CSV/JSONL/JSON/TXT discovery result")
    _common_ingest(ingest)
    ingest.set_defaults(func=lambda a: _cmd_ingest(a, remote=False))

    remote = sub.add_parser("ingest-url", help="download and ingest a public data file")
    _common_ingest(remote, remote=True)
    remote.set_defaults(func=lambda a: _cmd_ingest(a, remote=True))

    snap = sub.add_parser("snapshot", help="write deterministic Git-friendly inventory shards")
    def run_snapshot(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            result = snapshot(inv, a.snapshot_dir)
        finally:
            inv.close()
        print(json.dumps(result, indent=2))
    snap.set_defaults(func=run_snapshot)

    rebuild = sub.add_parser("restore", help="rebuild DuckDB from the Git snapshot")
    rebuild.add_argument("--force", action="store_true")
    rebuild.set_defaults(func=lambda a: print(json.dumps(
        restore(a.snapshot_dir, a.db, force=a.force), indent=2, sort_keys=True)))

    summary = sub.add_parser("summary", help="show comparable per-platform inventory counts")
    def run_summary(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            _print_summary(inv.summary())
        finally:
            inv.close()
    summary.set_defaults(func=run_summary)

    sources = sub.add_parser("sources", help="show each method's yield and unique contribution")
    def run_sources(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            _print_source_summary(inv.source_summary())
        finally:
            inv.close()
    sources.set_defaults(func=run_sources)

    overlap = sub.add_parser(
        "overlap", help="show pairwise discovery-source intersections for saturation analysis")
    overlap.add_argument("--platform", default="",
                         help="optional platform name or code, e.g. greenhouse or gh")
    overlap.add_argument("--live-only", action="store_true",
                         help="compare only boards whose latest validation is live")
    overlap.add_argument("--min-intersection", type=int, default=1,
                         help="hide method pairs with fewer shared boards")
    def run_overlap(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            rows = [row for row in inv.source_overlap(
                platform=a.platform, live_only=a.live_only)
                    if row["intersection"] >= a.min_intersection]
            _print_overlap(rows)
        finally:
            inv.close()
    overlap.set_defaults(func=run_overlap)

    statuses = sub.add_parser("statuses", help="show board validation-state counts")
    statuses.add_argument("--platform", default="",
                          help="optional platform name or code")
    def run_statuses(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            print(f"{'platform':>24}  {'status':>16}  {'boards':>12}")
            for row in inv.status_summary(platform=a.platform):
                print(f"{row['platform']:>24}  {row['status']:>16}  {row['boards']:>12}")
        finally:
            inv.close()
    statuses.set_defaults(func=run_statuses)

    export = sub.add_parser("export-prober",
                            help="export supported slug-shaped candidates for ats_prober.py")
    export.add_argument("output", type=Path)
    export.add_argument("--include-validated", action="store_true")
    def run_export(a):
        inv = _open_inventory(a.db, a.snapshot_dir)
        try:
            data = inv.prober_candidates(a.include_validated)
        finally:
            inv.close()
        a.output.parent.mkdir(parents=True, exist_ok=True)
        a.output.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps({"output": str(a.output),
                          "candidates": sum(map(len, data.values())),
                          "platforms": {k: len(v) for k, v in data.items()}}, indent=2))
    export.set_defaults(func=run_export)

    probe = sub.add_parser("import-prober", help="merge ats_prober SQLite verdicts")
    probe.add_argument("checkpoint", type=Path)
    probe.add_argument("--validator", default="ats_prober")
    probe.add_argument("--add-live-missing", action="store_true",
                       help="add positive checkpoint hits absent from discovery inputs")
    probe.add_argument("--no-snapshot", action="store_true")
    probe.set_defaults(func=_cmd_import_prober)

    validation = sub.add_parser(
        "import-validations", help="merge a source-specific validator CSV")
    validation.add_argument("input", type=Path)
    validation.add_argument("--validator", required=True)
    validation.add_argument("--no-snapshot", action="store_true")
    validation.set_defaults(func=_cmd_import_validations)

    remove = sub.add_parser(
        "remove-method", help="remove one discovery method and boards with no other provenance")
    remove.add_argument("method")
    remove.add_argument("--execute", action="store_true")
    remove.add_argument("--no-snapshot", action="store_true")
    remove.set_defaults(func=_cmd_remove_method)

    catalog = sub.add_parser("import-catalog",
                             help="read Mongo board catalogs into the local inventory")
    catalog.add_argument("--target", choices=["dev", "prod"], required=True)
    catalog.add_argument("--mongo-uri")
    catalog.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    catalog.add_argument("--execute", action="store_true",
                         help="required safety latch: permit the read-only Mongo connection")
    catalog.add_argument("--no-snapshot", action="store_true")
    catalog.set_defaults(func=_cmd_import_catalog)

    promote = sub.add_parser("promote", help="promote live supported boards to Mongo (dry-run)")
    promote.add_argument("--target", choices=["dev", "prod"], required=True)
    promote.add_argument("--mongo-uri")
    promote.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    promote.add_argument("--platform", help="comma-separated internal platform codes")
    promote.add_argument("--limit", type=int, default=0)
    promote.add_argument("--capacity", type=int, default=43_200)
    promote.add_argument("--execute", action="store_true")
    promote.add_argument("--no-snapshot", action="store_true")
    promote.set_defaults(func=_cmd_promote)
    return ap


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = args.func(args)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0 if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(main())
