"""Local SQLite board registry — the polling engine for the ATS/Workday sources.

Mongo stays the durable board *catalog* (identity; survives redeploys/box-wipes).
This SQLite file is the operational *polling engine* — a catalog snapshot plus the
live backoff-polling state (next_poll_at / poll_tier / last_india_seen / failures).
All hot per-scrape writes land here, off the shared Atlas cluster.

See .plan/specs/2026-07-13-ats-registry-sqlite-design.md.
"""
