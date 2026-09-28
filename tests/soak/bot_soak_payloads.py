"""Export real job payloads for the bot-only soak (reads the dev `jobs` collection only).

    DEVELOPMENT_MODE=1 python tests/soak/bot_soak_payloads.py --limit 1200 --out temp_files/bot-soak-payloads.json

Each payload is built by `job_payload`, exactly what the feed posts to /api/v1/job-alerts.
Only fresh processed jobs are exported (newest first), because the matcher expires stale ones.
Nothing is written to Mongo.
"""
import argparse
import json
from datetime import datetime, timedelta, timezone

from src.delivery.bot_client import job_payload


def _json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=1200)
    ap.add_argument("--hours", type=float, default=20.0,
                    help="only jobs published in the last N hours (freshness window is 24 h)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    from src.database.db import Database
    db = Database().db
    since = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    rows = list(db.jobs.find(
        {"status": "processed", "published_time": {"$gte": since},
         "quality_tier": {"$ne": "low_signal"}},
    ).sort("published_time", -1))
    # An even spread over the window, not the newest N: the newest rows come from one or two
    # sources that happened to tick last, which is not a realistic mix.
    step = max(1, len(rows) // max(1, args.limit))
    rows = rows[::step][:max(1, args.limit)]
    payloads = [job_payload(row) for row in rows]
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(payloads, handle, default=_json_default)
    sources = {}
    for row in rows:
        sources[row.get("source")] = sources.get(row.get("source"), 0) + 1
    print(f"exported {len(payloads)} payloads from {db.name}; sources {sources}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
