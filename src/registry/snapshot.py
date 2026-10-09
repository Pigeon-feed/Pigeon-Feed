"""Exact bounded-label operational snapshot built from durable registry truth."""
from __future__ import annotations

import time
from collections import defaultdict

from src.config import Config
from src.registry import db as rdb


def _enabled_lanes():
    from src.sources.ats import ATS_NAME
    rows = {(name, "listing"): int(bool(Config.ATS_INGESTER_ENABLED))
            for name in ATS_NAME.values()}
    rows[("workday", "listing")] = int(bool(Config.WORKDAY_ENABLED))
    for provider in ("indeed", "linkedin", "naukri"):
        rows[(provider, "listing")] = int(bool(Config.JOBSPY_ENABLED))
    rows[("linkedin", "detail")] = int(bool(Config.JOBSPY_ENABLED))
    for provider in ("unstop", "internshala", "cutshort"):
        rows[(provider, "listing")] = int(bool(Config.NICHE_ENABLED))
    wellfound = bool(Config.WELLFOUND_ENABLED or Config.WELLFOUND_FETCH_ONLY)
    rows[("wellfound", "scan_broad")] = int(wellfound)
    rows[("wellfound", "scan_role")] = int(wellfound)
    rows[("rss", "discovery")] = int(bool(Config.RSS_ENABLED))
    rows[("maintenance", "maintenance")] = 1
    return rows


def _state_sql(due_column, *, active="1", terminal=None, lease="lease_until",
               retry="retry_after_at"):
    terminal_case = f"WHEN {terminal} THEN 'terminal' " if terminal else ""
    return (
        "CASE " + terminal_case
        + f"WHEN NOT ({active}) THEN 'terminal' "
        + f"WHEN COALESCE({lease},0)>:now THEN 'leased' "
        + f"WHEN COALESCE({retry},0)>:now THEN 'retry_wait' "
        + f"WHEN {due_column}>:now THEN 'not_due' "
        + "ELSE 'runnable' END"
    )


def build(*, now=None):
    """Return one internally consistent snapshot; no Prometheus object is touched here."""
    now = int(time.time() if now is None else now)
    queue = defaultdict(int)
    oldest_due = {}
    last_good = {}
    legacy = {
        "boards": {}, "india": {}, "active": {}, "status": {}, "india_jobs": {},
        "total_jobs": {}, "due": {}, "never": {}, "blocked": {}, "failing": {},
        "oldest_due": {},
    }

    def add_queue(provider, lane, state, count, minimum_due=None, success=None):
        provider, lane, state = str(provider), str(lane), str(state)
        queue[(provider, lane, state)] += int(count or 0)
        if minimum_due is not None and int(minimum_due) <= now:
            key = (provider, lane)
            age = max(0, now - int(minimum_due))
            oldest_due[key] = max(oldest_due.get(key, 0), age)
        if success is not None:
            key = (provider, lane)
            last_good[key] = max(last_good.get(key, 0), int(success or 0))

    conn = rdb.connect()
    from src.sources.ats import ATS_NAME
    for kind, table, provider_expr, adapter in (
            ("ats", rdb.ATS_TABLE, "ats", "ats"),
            ("workday", rdb.WORKDAY_TABLE, "'workday'", "workday")):
        state = _state_sql("next_poll_at", active="is_active=1")
        for row in conn.execute(
                f"SELECT COALESCE({provider_expr},'?') provider,{state} state,COUNT(*) n,"
                "MIN(CASE WHEN is_active=1 AND next_poll_at<=:now THEN next_poll_at END) due_at,"
                "MAX(last_success_at) success_at FROM " + table + " GROUP BY 1,2",
                {"now": now}):
            provider = ATS_NAME.get(row["provider"], row["provider"])
            add_queue(provider, "listing", row["state"], row["n"], row["due_at"],
                      row["success_at"])

        ats_col = "ats" if kind == "ats" else "'workday'"
        for ats, tier, n in conn.execute(
                f"SELECT COALESCE({ats_col},'?'),COALESCE(poll_tier,'unknown'),COUNT(*) "
                f"FROM {table} GROUP BY 1,2"):
            legacy["boards"][(kind, str(ats), str(tier))] = n
        for ats, india, active_count, icount, tcount in conn.execute(
                f"SELECT COALESCE({ats_col},'?'),COALESCE(SUM(has_india),0),"
                f"COALESCE(SUM(is_active),0),COALESCE(SUM(india_count),0),"
                f"COALESCE(SUM(total_count),0) FROM {table} GROUP BY 1"):
            key = (kind, str(ats))
            legacy["india"][key], legacy["active"][key] = india, active_count
            legacy["india_jobs"][key], legacy["total_jobs"][key] = icount, tcount
        for status, n in conn.execute(
                f"SELECT COALESCE(last_status,'never_polled'),COUNT(*) FROM {table} GROUP BY 1"):
            legacy["status"][(kind, str(status))] = n
        total = conn.execute(
            f"SELECT COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN is_active=1 AND last_checked_at IS NULL THEN 1 ELSE 0 END),0),"
            "COALESCE(SUM(is_blocked),0),"
            "COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0),"
            f"MIN(CASE WHEN is_active=1 AND next_poll_at<=? THEN next_poll_at END) FROM {table}",
            (now, now)).fetchone()
        legacy["due"][(kind, "all")] = total[0]
        legacy["never"][kind] = total[1]
        legacy["blocked"][(kind, "all")] = total[2]
        legacy["failing"][(kind, "all")] = total[3]
        legacy["oldest_due"][kind] = max(0, now - total[4]) if total[4] else 0
        for ats, due, blocked, failing in conn.execute(
                f"SELECT COALESCE({ats_col},'?'),"
                "COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0),"
                "COALESCE(SUM(is_blocked),0),"
                "COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0) "
                f"FROM {table} GROUP BY 1", (now,)):
            key = (kind, str(ats))
            legacy["due"][key], legacy["blocked"][key], legacy["failing"][key] = (
                due, blocked, failing)

    # Listing targets are grouped by durable provider, not adapter implementation.
    state = _state_sql("next_poll_at", active="is_active=1")
    for row in conn.execute(
            f"SELECT COALESCE(provider,source) provider,{state} state,COUNT(*) n,"
            "MIN(CASE WHEN is_active=1 AND next_poll_at<=:now THEN next_poll_at END) due_at,"
            "MAX(last_success_at) success_at FROM listing_targets GROUP BY 1,2", {"now": now}):
        add_queue(row["provider"], "listing", row["state"], row["n"], row["due_at"],
                  row["success_at"])

    niche_domains = {"unstop": "unstop.com", "cutshort": "cutshort.io",
                     "internshala": "internshala.com"}
    jobspy_domains = {"indeed": "indeed.com", "linkedin": "linkedin.com",
                      "naukri": "naukri.com"}
    grouped = conn.execute(
        "SELECT source,kind,COALESCE(poll_tier,'unknown') tier,"
        "COALESCE(last_status,'never_polled') status,COUNT(*) n,"
        "COALESCE(SUM(is_active),0) active,"
        "COALESCE(SUM(CASE WHEN is_active=1 AND next_poll_at<=? THEN 1 ELSE 0 END),0) due,"
        "COALESCE(SUM(CASE WHEN is_active=1 AND last_checked_at IS NULL THEN 1 ELSE 0 END),0) never,"
        "COALESCE(SUM(CASE WHEN consecutive_failures>0 THEN 1 ELSE 0 END),0) failing,"
        "MIN(CASE WHEN is_active=1 AND next_poll_at<=? THEN next_poll_at END) min_due "
        "FROM listing_targets GROUP BY 1,2,3,4", (now, now)).fetchall()
    adapters = defaultdict(lambda: {"due": 0, "never": 0, "failing": 0, "min_due": None})
    for row in grouped:
        if row["source"] == "jobspy":
            adapter, vendor = "jobspy", jobspy_domains.get(row["kind"], str(row["kind"]))
        elif row["source"] in niche_domains:
            adapter, vendor = "niche", niche_domains[row["source"]]
        else:
            adapter = vendor = str(row["source"])
        legacy["boards"][(adapter, vendor, str(row["tier"]))] = (
            legacy["boards"].get((adapter, vendor, str(row["tier"])), 0) + row["n"])
        legacy["active"][(adapter, vendor)] = (
            legacy["active"].get((adapter, vendor), 0) + row["active"])
        legacy["due"][(adapter, vendor)] = (
            legacy["due"].get((adapter, vendor), 0) + row["due"])
        legacy["failing"][(adapter, vendor)] = (
            legacy["failing"].get((adapter, vendor), 0) + row["failing"])
        legacy["status"][(adapter, str(row["status"]))] = (
            legacy["status"].get((adapter, str(row["status"])), 0) + row["n"])
        total = adapters[adapter]
        total["due"] += row["due"]
        total["never"] += row["never"]
        total["failing"] += row["failing"]
        if row["min_due"] is not None:
            total["min_due"] = (row["min_due"] if total["min_due"] is None
                                else min(total["min_due"], row["min_due"]))
    for adapter, total in adapters.items():
        legacy["due"][(adapter, "all")] = total["due"]
        legacy["failing"][(adapter, "all")] = total["failing"]
        legacy["never"][adapter] = total["never"]
        legacy["oldest_due"][adapter] = (
            max(0, now - total["min_due"]) if total["min_due"] is not None else 0)

    # Required detail debt.  The terminal set comes from the ledger itself: a hand-copied list
    # missed complete_with_experience / complete_checked_unstated / posting_gone, so finished
    # rows counted as runnable and their old next_attempt_at became the "oldest due" age.
    from src.registry.detail_work import TERMINAL as DETAIL_TERMINAL
    terminal_list = ",".join(f"'{state}'" for state in sorted(DETAIL_TERMINAL))
    terminal = f"state IN ({terminal_list})"
    detail_state = _state_sql("next_attempt_at", active="1", terminal=terminal,
                              lease="lease_until",
                              retry="CASE WHEN state='retry_wait' THEN next_attempt_at ELSE 0 END")
    for row in conn.execute(
            f"SELECT provider,{detail_state} state,COUNT(*) n,"
            f"MIN(CASE WHEN next_attempt_at<=:now AND state NOT IN ({terminal_list}) "
            "THEN next_attempt_at END) due_at FROM detail_work GROUP BY 1,2", {"now": now}):
        add_queue(row["provider"], "detail", row["state"], row["n"], row["due_at"])

    for row in conn.execute(
            "SELECT w.provider,CASE WHEN w.provider='wellfound' THEN 'scan_' || "
            "COALESCE(t.kind,'unknown') ELSE 'scan' END lane,"
            "CASE WHEN w.state IN ('complete','permanent_failure','dead') THEN 'terminal' "
            "WHEN COALESCE(w.lease_until,0)>:now THEN 'leased' "
            "WHEN w.state='retry_wait' AND w.next_attempt_at>:now THEN 'retry_wait' "
            "WHEN w.next_attempt_at>:now THEN 'not_due' ELSE 'runnable' END state,COUNT(*) n,"
            "MIN(CASE WHEN w.next_attempt_at<=:now AND w.state NOT IN "
            "('complete','permanent_failure','dead') THEN w.next_attempt_at END) due_at "
            "FROM scan_work w JOIN scan_generations g ON g.generation_id=w.generation_id "
            "LEFT JOIN listing_targets t ON t.id=g.root_target_id GROUP BY 1,2,3", {"now": now}):
        add_queue(row["provider"], row["lane"], row["state"], row["n"], row["due_at"])

    # A generation is the complete-coverage boundary; a process can finish pages while the
    # logical traversal is still late. Keep that debt visible separately from page work.
    for row in conn.execute(
            "SELECT g.provider,CASE WHEN g.provider='wellfound' THEN 'generation_' || "
            "COALESCE(t.kind,'unknown') ELSE 'generation' END lane,g.state,COUNT(*) n,"
            "MIN(CASE WHEN g.state='active' AND g.deadline_at<=? THEN g.deadline_at END) due_at "
            "FROM scan_generations g LEFT JOIN listing_targets t ON t.id=g.root_target_id "
            "GROUP BY 1,2,3", (now,)):
        add_queue(row["provider"], row["lane"], row["state"], row["n"], row["due_at"])

    # Large ATS/Workday boards use a separate generation because their terminal commit also
    # publishes board ETag, tiering and a complete snapshot.  Keep both page debt and the
    # logical generation visible; otherwise a 40-page tenant looks like one ordinary board.
    for row in conn.execute(
            "SELECT g.provider,'listing_page' lane,"
            "CASE WHEN w.state IN ('complete','dead') THEN 'terminal' "
            "WHEN COALESCE(w.lease_until,0)>:now THEN 'leased' "
            "WHEN w.state='retry_wait' AND w.next_attempt_at>:now THEN 'retry_wait' "
            "WHEN w.next_attempt_at>:now THEN 'not_due' ELSE 'runnable' END state,COUNT(*) n,"
            "MIN(CASE WHEN w.next_attempt_at<=:now AND w.state NOT IN ('complete','dead') "
            "THEN w.next_attempt_at END) due_at "
            "FROM board_page_work w JOIN board_scan_generations g ON g.scan_id=w.scan_id "
            "GROUP BY 1,2,3", {"now": now}):
        add_queue(row["provider"], row["lane"], row["state"], row["n"], row["due_at"])

    for row in conn.execute(
            "SELECT provider,'board_generation' lane,state,COUNT(*) n,"
            "MIN(CASE WHEN state='active' AND deadline_at<=? THEN deadline_at END) due_at "
            "FROM board_scan_generations GROUP BY 1,2,3", (now,)):
        add_queue(row["provider"], row["lane"], row["state"], row["n"], row["due_at"])

    maintenance = {}
    for row in conn.execute("SELECT * FROM maintenance_tasks"):
        item = dict(row)
        maintenance[item["task_name"]] = item
        if not item["enabled"]:
            state_name = "terminal"
        elif int(item["lease_until"] or 0) > now:
            state_name = "leased"
        elif int(item["next_due_at"]) > now:
            state_name = "not_due"
        elif int(item["retry_not_before"] or 0) > now:
            state_name = "retry_wait"
        else:
            state_name = "runnable"
        add_queue("maintenance", "maintenance", state_name, 1,
                  item["next_due_at"] if item["next_due_at"] <= now else None,
                  item["last_success_at"])

    enabled = _enabled_lanes()
    for provider, lane, _state in queue:
        enabled.setdefault((provider, lane), 1)
    for key in enabled:
        oldest_due.setdefault(key, 0)
        last_good.setdefault(key, 0)
    return {"created_at": now, "enabled": dict(enabled), "queue": dict(queue),
            "oldest_due": oldest_due, "last_good": last_good,
            "maintenance": maintenance, "legacy": legacy}
