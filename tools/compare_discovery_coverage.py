"""Delivery-disabled broad-vs-residual discovery comparator.

Examples (run from ``feed/``):

    python tools/compare_discovery_coverage.py --path indeed --execute
    python tools/compare_discovery_coverage.py --path linkedin --proxy-url URL --execute

It never instantiates an adapter, registry, database, pipeline-ingest path, bot client, or
Telegram client.  The only persistent write it can perform is the explicitly requested local
JSON report.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", required=True, help="source path to compare")
    parser.add_argument("--execute", action="store_true",
                        help="required safety latch: contact the selected public source")
    parser.add_argument("--location", default="India")
    parser.add_argument("--hours", type=int, default=6)
    parser.add_argument("--broad-results", type=int, default=200,
                        help="JobSpy-family broad depth (hard-capped by each source)")
    parser.add_argument("--residual-results", type=int, default=None,
                        help="rows requested per residual query; source default when omitted")
    parser.add_argument("--residual-limit", type=int, default=12,
                        help="bounded tech sample; 0 for broad-only, -1 for all established tech")
    parser.add_argument("--residual-offset", type=int, default=0,
                        help="rotate through established residuals without one large burst")
    parser.add_argument("--broad-pages", type=int, default=2,
                        help="page depth for niche broad feeds")
    parser.add_argument("--residual-pages", type=int, default=1,
                        help="page depth per niche residual target")
    parser.add_argument("--proxy-url", default=os.getenv("COVERAGE_PROXY_URL"),
                        help="proxy for LinkedIn/Naukri; never printed in the report")
    parser.add_argument("--use-configured-proxy", action="store_true",
                        help="use the first configured dev proxy without exposing it on CLI")
    parser.add_argument("--configured-proxy-index", type=int, default=1,
                        help="1-based configured proxy index (used with --use-configured-proxy)")
    parser.add_argument("--allow-direct", action="store_true",
                        help="explicitly permit direct LinkedIn/Naukri access")
    parser.add_argument("--output", help="optional local JSON report path")
    return parser


def _all_new(hashes):
    return set(hashes)


def _request_count(meta):
    return int(meta.get("pages") or 0) + int(meta.get("detail_calls") or 0)


def _query(target):
    slug = str(target.get("slug") or "")
    return slug.split("|", 1)[0] if target.get("source") == "jobspy" else slug or "<broad>"


def _fetch_jobspy(target, *, proxy_url, results, hours):
    from src.sources import jobspy

    rows, meta = jobspy.fetch_target(target, _all_new, proxy_url=proxy_url,
                                     results=results, hours=hours, detail_budget=0)
    meta = dict(meta)
    if target.get("kind") == "linkedin":
        from src.sources.linkedin import needs_detail
        meta["detail_candidates"] = sum(1 for row in rows
                                        if needs_detail(row.get("title")))
    meta["requests"] = _request_count(meta)
    return rows, meta


def _decode_deferred(deferred):
    rows = []
    for url_hash, _url, payload in deferred:
        try:
            row = json.loads(payload)
        except (TypeError, ValueError):
            continue
        row["url_hash"] = url_hash
        rows.append(row)
    return rows


def _within_window(rows, hours):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    kept = []
    for row in rows:
        published = row.get("published")
        if isinstance(published, str):
            from src.sources.niche import _pub
            published = _pub(published)
        # Undated rows remain visible to the supply comparator and are counted separately.
        # Treating them as fresh would be unsafe for delivery; this tool never delivers.
        if published is None or not isinstance(published, datetime) or published >= cutoff:
            kept.append(row)
    return kept


def _fetch_niche(target, *, session, pages, hours):
    from src.sources import niche

    rows, total_meta = [], {"pages": 0, "detail_calls": 0, "rows_seen": 0,
                            "new_rows": 0, "verdict": "empty", "undated": 0}
    for page in range(1, max(1, pages) + 1):
        current = dict(target, page=page)
        got, deferred, meta = niche.fetch_target(session, current, _all_new)
        got = list(got) + _decode_deferred(deferred)
        total_meta["pages"] += 1
        total_meta["rows_seen"] += int(meta.get("rows_seen") or 0)
        total_meta["new_rows"] += len(got)
        total_meta["verdict"] = "ok" if meta.get("ok") else "broken"
        total_meta["undated"] += sum(1 for row in got if row.get("published") is None)
        rows.extend(_within_window(got, hours))
        if meta.get("exhausted") or not meta.get("full_slate"):
            break
    total_meta["requests"] = total_meta["pages"]
    return rows, total_meta


def run(args):
    from src.reporting.query_coverage import compare_discovery_paths
    from src.sources import discovery_backbone, niche

    if args.path not in discovery_backbone.SUPPORTED_PATHS:
        raise ValueError(f"unsupported --path {args.path!r}; choose from "
                         f"{', '.join(discovery_backbone.SUPPORTED_PATHS)}")
    proxy_url = args.proxy_url
    if args.use_configured_proxy and not proxy_url:
        from src.config import Config
        proxies = list(getattr(Config, "PROXY_URLS", ()) or ())
        index = args.configured_proxy_index - 1
        proxy_url = proxies[index] if 0 <= index < len(proxies) else None
        if not proxy_url:
            raise ValueError("--use-configured-proxy requested but no dev proxy is configured")
    if args.path in ("linkedin", "naukri") and not proxy_url and not args.allow_direct:
        raise ValueError("LinkedIn/Naukri require --proxy-url (or explicit --allow-direct)")

    broad = discovery_backbone.broad_target(args.path, location=args.location)
    residuals = discovery_backbone.residual_targets(args.path, location=args.location)
    available = len(residuals)
    offset = max(0, int(args.residual_offset))
    residuals = residuals[offset:]
    if args.residual_limit == 0:
        residuals = []
    elif args.residual_limit > 0:
        residuals = residuals[:args.residual_limit]

    started_at = datetime.now(timezone.utc)
    started = time.monotonic()
    session = None
    try:
        if broad.get("source") == "jobspy":
            backbone_rows, backbone_meta = _fetch_jobspy(
                broad, proxy_url=proxy_url, results=args.broad_results, hours=args.hours)
            fetch_residual = lambda target: _fetch_jobspy(  # noqa: E731
                target, proxy_url=proxy_url, results=args.residual_results,
                hours=args.hours)
        else:
            session = niche._session()
            backbone_rows, backbone_meta = _fetch_niche(
                broad, session=session, pages=args.broad_pages, hours=args.hours)
            fetch_residual = lambda target: _fetch_niche(  # noqa: E731
                target, session=session, pages=args.residual_pages, hours=args.hours)

        runs = []
        for target in residuals:
            rows, meta = fetch_residual(target)
            runs.append({"query": _query(target), "rows": rows, "meta": meta})
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    report = compare_discovery_paths(
        backbone_rows, runs, source=args.path, window_hours=args.hours,
        backbone_meta=backbone_meta)
    report["run"] = {
        "started_at": started_at.isoformat(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "location": args.location,
        "residual_strategy": "established-tech-first",
        "residual_targets_available": available,
        "residual_offset": offset,
        "residual_targets_run": len(residuals),
        "broad_results_requested": args.broad_results,
    }
    return report


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.execute:
        parser.error("refusing to contact a source without explicit --execute")
    try:
        report = run(args)
    except ValueError as exc:
        parser.error(str(exc))
    rendered = json.dumps(report, indent=2, default=str, sort_keys=True)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report.get("measurement_valid") else 1


if __name__ == "__main__":
    raise SystemExit(main())
