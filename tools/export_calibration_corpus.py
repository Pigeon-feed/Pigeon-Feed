"""Export a deduplicated four-adapter corpus and a reproducibility manifest.

Read-only against Mongo and the SQLite registry. Output is local and should live under the
gitignored ``temp_files/`` directory because titles, employers and URLs are real user-facing data.
Production evidence is freshness-bounded. ``--ignore-freshness`` is a dev-only matching test mode:
it broadens the local evidence set without changing delivery eligibility or stored timestamps.
"""
import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Config
from src.reporting.source_coverage import (adapter_family, build_coverage_report,
                                           select_calibration_rows, stable_job_key)
from src.sources.query_vocabulary import QUERY_VOCABULARY_VERSION


def _configure_dns_server(value):
    """Optionally override SRV resolution in this exporter process only."""
    if not value:
        return None
    server = str(ipaddress.ip_address(str(value).strip()))
    import dns.resolver

    resolver = dns.resolver.get_default_resolver()
    resolver.nameservers = [server]
    return server


def _seedlist_uri(srv_uri, hosts_value, txt_options=""):
    """Replace only the SRV discovery step; preserve credentials without logging them."""
    if not hosts_value:
        return srv_uri
    parsed = urlsplit(str(srv_uri))
    if parsed.scheme != "mongodb+srv" or "@" not in parsed.netloc:
        raise ValueError("seed hosts require a credentialed mongodb+srv URI")
    hosts = [part.strip().rstrip(".") for part in str(hosts_value).split(",")]
    if not hosts or any(not re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]{1,5}", host)
                        for host in hosts):
        raise ValueError("seed hosts must be comma-separated DNS-name:port values")
    for host in hosts:
        port = int(host.rsplit(":", 1)[1])
        if not 1 <= port <= 65535:
            raise ValueError("seed host port must be between 1 and 65535")

    userinfo = parsed.netloc.rsplit("@", 1)[0]
    options = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for key, value in parse_qsl(str(txt_options), keep_blank_values=True):
        options.setdefault(key, value)
    options.setdefault("tls", "true")
    path = parsed.path or "/"
    return f"mongodb://{userinfo}@{','.join(hosts)}{path}?{urlencode(options)}"


def _jsonable(value):
    if isinstance(value, datetime):
        # PyMongo returns BSON UTC datetimes as naive objects by default. ``astimezone`` on a
        # naive value interprets it in the workstation's local timezone, shifting an already-UTC
        # instant in exported evidence. Attach UTC explicitly; aware values convert normally.
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    try:
        return str(value) if value.__class__.__name__ == "ObjectId" else value
    except Exception:
        return value


def _clean(row):
    return {str(k): _jsonable(v) for k, v in row.items()}


def _registry_targets():
    try:
        from src.registry import db as rdb
        with rdb._lock:
            return [dict(r) for r in rdb.connect().execute(
                "SELECT * FROM listing_targets").fetchall()]
    except Exception:
        return []


def _job_query(*, ignore_freshness, since, until, added_since=None, added_until=None):
    query = {"status": "processed"}
    if not ignore_freshness:
        query["published_time"] = {"$gte": since, "$lte": until}
    if added_since is not None or added_until is not None:
        bounds = {}
        if added_since is not None:
            bounds["$gte"] = added_since
        if added_until is not None:
            bounds["$lte"] = added_until
        query["added_at"] = bounds
    return query


def _utc_datetime(value):
    """Parse an explicit ISO-8601 instant without silently assuming local time."""
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("time-forward bounds must include a timezone")
    return parsed.astimezone(timezone.utc)


def _mode_error(*, target, ignore_freshness, offline_reembed):
    if ignore_freshness and target != "dev":
        return "--ignore-freshness is restricted to --target dev"
    if offline_reembed and not ignore_freshness:
        return "--offline-reembed requires --target dev --ignore-freshness"
    return None


def _select_offline_rows(jobs):
    """Deduplicate all titled rows for a local re-embed; never writes them back to Mongo."""
    buckets = {}
    for raw in jobs:
        row = dict(raw)
        key = stable_job_key(row)
        if key and str(row.get("title") or "").strip():
            candidate = (str(row.get("source") or ""),
                         str(row.get("_id") or row.get("id") or ""), row)
            if key not in buckets or candidate[:2] < buckets[key][:2]:
                buckets[key] = candidate
    selected = []
    for key in sorted(buckets):
        row = buckets[key][2]
        row["adapter_family"] = adapter_family(row.get("source"))
        selected.append(row)
    return selected


def _offline_reembed(rows):
    from src.pipeline.embed import embed_texts, job_embed_text, to_bindata

    vectors = embed_texts([job_embed_text(row) for row in rows])
    if len(vectors) != len(rows):
        raise RuntimeError("offline embedder returned the wrong number of vectors")
    for row, vector in zip(rows, vectors):
        row["embedding"] = to_bindata(vector)
        row["embedding_status"] = "done"
        row["embedding_model"] = Config.EMBEDDING_MODEL
        row["embedding_version"] = Config.JOB_EMBEDDING_VERSION
        row["embedded_text_version"] = Config.EMBEDDED_TEXT_VERSION
    return rows


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--target", required=True, choices=("dev", "prod"),
                   help="names the source environment; there is deliberately no implicit prod")
    p.add_argument("--hours", type=int, default=240)
    p.add_argument("--ignore-freshness", action="store_true",
                   help="dev-only matching test: include all processed jobs regardless of age")
    p.add_argument(
        "--added-since",
        help=("optional ISO-8601 lower bound on added_at; use the recorded harness start "
              "to isolate jobs first inserted by a time-forward run"),
    )
    p.add_argument(
        "--added-until",
        help=("optional ISO-8601 upper bound on added_at; use the recorded harness finish "
              "to close the time-forward run window"),
    )
    p.add_argument("--offline-reembed", action="store_true",
                   help="test-only: recompute title vectors in the exported copy, never Mongo")
    p.add_argument("--output", required=True)
    p.add_argument("--allow-incomplete", action="store_true",
                   help="write a diagnostic corpus even if an adapter family is absent")
    p.add_argument("--mongo-uri", help="explicit override; otherwise uses target-specific env")
    p.add_argument(
        "--dns-server",
        help=("optional IP resolver for this process's MongoDB SRV lookup; does not change "
              "system or application DNS settings"),
    )
    p.add_argument(
        "--mongo-seed-hosts",
        help=("optional comma-separated Atlas SRV targets for this process only; preserves "
              "credentials from the configured URI and bypasses a broken local SRV resolver"),
    )
    p.add_argument(
        "--mongo-txt-options",
        default="",
        help="public Atlas TXT options paired with --mongo-seed-hosts",
    )
    p.add_argument(
        "--server-selection-timeout-ms",
        type=int,
        default=5000,
        help="Mongo primary-selection timeout for this read-only export (default: 5000)",
    )
    args = p.parse_args(argv)

    if error := _mode_error(target=args.target, ignore_freshness=args.ignore_freshness,
                            offline_reembed=args.offline_reembed):
        p.error(error)
    try:
        added_since = _utc_datetime(args.added_since)
        added_until = _utc_datetime(args.added_until)
    except ValueError as exc:
        p.error(f"invalid time-forward bound: {exc}")
    if added_since and added_until and added_since > added_until:
        p.error("--added-since must not be later than --added-until")

    uri = args.mongo_uri or (os.getenv("MONGO_URI_DEV") if args.target == "dev"
                             else os.getenv("MONGO_URI"))
    if not uri:
        p.error(f"no Mongo URI configured for {args.target}")
    try:
        dns_server = _configure_dns_server(args.dns_server)
        uri = _seedlist_uri(uri, args.mongo_seed_hosts, args.mongo_txt_options)
    except ValueError as exc:
        p.error(f"invalid connection override: {exc}")
    if not 1000 <= args.server_selection_timeout_ms <= 120000:
        p.error("--server-selection-timeout-ms must be between 1000 and 120000")
    from pymongo import MongoClient
    until = datetime.now(timezone.utc)
    since = until - timedelta(hours=max(1, args.hours))
    client = MongoClient(
        uri, serverSelectionTimeoutMS=args.server_selection_timeout_ms
    )
    jobs = list(client["content_pipeline"]["jobs"].find(_job_query(
        ignore_freshness=args.ignore_freshness, since=since, until=until,
        added_since=added_since, added_until=added_until)))
    report = build_coverage_report(
        jobs, environment=args.target, since=since, until=until,
        embedding_version=Config.JOB_EMBEDDING_VERSION,
        text_version=Config.EMBEDDED_TEXT_VERSION,
        vocabulary_version=QUERY_VOCABULARY_VERSION, targets=_registry_targets())
    if report["missing_required_families"] and not args.allow_incomplete:
        missing = ", ".join(report["missing_required_families"])
        raise SystemExit(f"refusing incomplete calibration corpus; missing: {missing}")

    if args.offline_reembed:
        rows = _offline_reembed(_select_offline_rows(jobs))
    else:
        rows = select_calibration_rows(
            jobs, embedding_version=Config.JOB_EMBEDDING_VERSION,
            text_version=Config.EMBEDDED_TEXT_VERSION)
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(_clean(r), sort_keys=True, ensure_ascii=False) + "\n" for r in rows)
    body_bytes = body.encode("utf-8")
    output.write_bytes(body_bytes)
    digest = hashlib.sha256(body_bytes).hexdigest()
    manifest = {
        **report, "corpus": {"path": output.name, "rows": len(rows), "sha256": digest,
                              "exported_at": until.isoformat()},
        "selection": {
            "freshness_filter_applied": not args.ignore_freshness,
            "test_only": bool(args.ignore_freshness),
            "offline_reembedded": bool(args.offline_reembed),
            "purpose": ("offline_matching_calibration"
                        if args.ignore_freshness else "fresh_calibration_evidence"),
            "process_dns_server": dns_server,
            "connection_mode": "seed_list" if args.mongo_seed_hosts else "srv",
            "server_selection_timeout_ms": args.server_selection_timeout_ms,
            "added_at_window": {
                "since": added_since.isoformat() if added_since else None,
                "until": added_until.isoformat() if added_until else None,
            },
        },
    }
    manifest_path = output.with_suffix(output.suffix + ".manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({"corpus": str(output), "manifest": str(manifest_path),
                      "rows": len(rows), "sha256": digest,
                      "missing_required_families": report["missing_required_families"]},
                     indent=2))


if __name__ == "__main__":
    main()
