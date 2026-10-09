"""Durable, bounded provider/device/route health state.

This is current safety state, not request history.  It therefore scales with the number of
providers and configured phones rather than with jobs or requests.
"""
from __future__ import annotations

import time
from typing import Optional

from src.config import Config
from src.registry import db as rdb

TABLE = "health_scopes"
VALID_SCOPE_TYPES = frozenset(
    {"provider", "device", "phone_route", "direct_host", "contract"}
)


def _now() -> int:
    return int(time.time())


def _validate(scope_type: str, scope_id: str):
    if scope_type not in VALID_SCOPE_TYPES:
        raise ValueError(f"invalid health scope type: {scope_type!r}")
    if not str(scope_id or "").strip():
        raise ValueError("health scope id is required")


def get(scope_type: str, scope_id: str) -> Optional[dict]:
    _validate(scope_type, scope_id)
    with rdb._lock:
        row = rdb.connect().execute(
            f"SELECT * FROM {TABLE} WHERE scope_type=? AND scope_id=?",
            (scope_type, scope_id),
        ).fetchone()
    return dict(row) if row else None


def record(scope_type: str, scope_id: str, *, state: str, now=None,
           cooldown_until=None, consecutive_failures=0, reason_code=None,
           token_balance=None, token_refill_at=None, last_request_start_at=None):
    _validate(scope_type, scope_id)
    if state not in {"closed", "open", "half_open"}:
        raise ValueError(f"invalid health state: {state!r}")
    now = int(now if now is not None else _now())
    with rdb._lock:
        conn = rdb.connect()
        conn.execute(
            f"""INSERT INTO {TABLE}
                (scope_type, scope_id, state, cooldown_until, consecutive_failures,
                 reason_code, token_balance, token_refill_at, last_request_start_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                  state=excluded.state,
                  cooldown_until=excluded.cooldown_until,
                  consecutive_failures=excluded.consecutive_failures,
                  reason_code=excluded.reason_code,
                  token_balance=COALESCE(excluded.token_balance, {TABLE}.token_balance),
                  token_refill_at=COALESCE(excluded.token_refill_at, {TABLE}.token_refill_at),
                  last_request_start_at=COALESCE(excluded.last_request_start_at,
                                                 {TABLE}.last_request_start_at),
                  updated_at=excluded.updated_at""",
            (scope_type, scope_id, state, cooldown_until, int(consecutive_failures or 0),
             reason_code, token_balance, token_refill_at, last_request_start_at, now),
        )
        conn.commit()
    return get(scope_type, scope_id)


def close(scope_type: str, scope_id: str, *, now=None):
    return record(scope_type, scope_id, state="closed", now=now, cooldown_until=None,
                  consecutive_failures=0, reason_code=None)


def claim_half_open(scope_type: str, scope_id: str, *, now=None, lease_seconds=120) -> bool:
    """Atomically permit one recovery probe, including reclaiming an abandoned probe."""
    _validate(scope_type, scope_id)
    now = int(now if now is not None else _now())
    lease_until = now + max(1, int(lease_seconds))
    with rdb._lock:
        conn = rdb.connect()
        cur = conn.execute(
            f"""UPDATE {TABLE}
                SET state='half_open', half_open_lease_until=?, updated_at=?
                WHERE scope_type=? AND scope_id=?
                  AND ((state='open' AND COALESCE(cooldown_until, 0)<=?)
                       OR state='half_open')
                  AND COALESCE(half_open_lease_until, 0)<=?""",
            (lease_until, now, scope_type, scope_id, now, now),
        )
        conn.commit()
        return cur.rowcount == 1


def recovery_available(scope_type: str, scope_id: str, *, now=None) -> bool:
    """Read-only check: can this scope serve normally or own a recovery probe now?"""
    row = get(scope_type, scope_id)
    if not row or row["state"] == "closed":
        return True
    now = int(now if now is not None else _now())
    lease_ready = int(row.get("half_open_lease_until") or 0) <= now
    if row["state"] == "open":
        return int(row.get("cooldown_until") or 0) <= now and lease_ready
    return row["state"] == "half_open" and lease_ready


def claim_recovery_bundle(scopes, *, now=None, lease_seconds=120) -> bool:
    """Atomically reserve recovery probes for one selected request.

    Closed/missing scopes need no reservation.  Every open or abandoned-half-open scope in the
    bundle must be ready, otherwise none is changed.  Proxy selection uses this only *after*
    choosing one phone, so inspecting a pool can no longer strand every phone in half-open.
    """
    now = int(now if now is not None else _now())
    lease_until = now + max(1, int(lease_seconds))
    normalized = []
    seen = set()
    for scope_type, scope_id in scopes or ():
        scope = (str(scope_type), str(scope_id))
        _validate(*scope)
        if scope not in seen:
            seen.add(scope)
            normalized.append(scope)
    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            to_claim = []
            for scope_type, scope_id in normalized:
                row = conn.execute(
                    f"SELECT * FROM {TABLE} WHERE scope_type=? AND scope_id=?",
                    (scope_type, scope_id),
                ).fetchone()
                if row is None or row["state"] == "closed":
                    continue
                if row["state"] not in {"open", "half_open"}:
                    conn.rollback()
                    return False
                if (row["state"] == "open" and
                        int(row["cooldown_until"] or 0) > now):
                    conn.rollback()
                    return False
                if int(row["half_open_lease_until"] or 0) > now:
                    conn.rollback()
                    return False
                to_claim.append((scope_type, scope_id))
            for scope_type, scope_id in to_claim:
                changed = conn.execute(
                    f"""UPDATE {TABLE}
                        SET state='half_open',half_open_lease_until=?,updated_at=?
                        WHERE scope_type=? AND scope_id=?
                          AND state IN ('open','half_open')
                          AND (state='half_open' OR COALESCE(cooldown_until,0)<=?)
                          AND COALESCE(half_open_lease_until,0)<=?""",
                    (lease_until, now, scope_type, scope_id, now, now),
                ).rowcount
                if changed != 1:
                    conn.rollback()
                    return False
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise


def is_open(scope_type: str, scope_id: str, *, now=None) -> bool:
    row = get(scope_type, scope_id)
    if not row or row["state"] == "closed":
        return False
    now = int(now if now is not None else _now())
    if recovery_available(scope_type, scope_id, now=now):
        return not claim_recovery_bundle([(scope_type, scope_id)], now=now)
    return True


def claim_rate_token(scope_type: str, scope_id: str, *, capacity: float,
                     refill_per_second: float, min_start_gap_seconds: float = 0.0,
                     cost: float = 1.0, now=None) -> tuple[bool, float]:
    """Atomically claim one persisted request token.

    Returns ``(allowed, wait_seconds)``.  Token and last-start state live in SQLite, so a
    restart cannot forget a phone/provider cooldown or spend a fresh burst.  This stores
    fractional epoch seconds; SQLite's dynamic numeric type accepts them in the existing
    columns even though their declared affinity is INTEGER.
    """
    _validate(scope_type, scope_id)
    now = float(now if now is not None else time.time())
    capacity = max(0.0, float(capacity))
    refill_per_second = max(0.0, float(refill_per_second))
    gap = max(0.0, float(min_start_gap_seconds))
    cost = max(0.0, float(cost))
    if not capacity or cost > capacity:
        return False, float("inf")

    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                f"SELECT * FROM {TABLE} WHERE scope_type=? AND scope_id=?",
                (scope_type, scope_id),
            ).fetchone()
            state = dict(row) if row else {}
            if state.get("state") in {"open", "half_open"}:
                cooldown = float(state.get("cooldown_until") or 0)
                if cooldown > now:
                    conn.commit()
                    return False, cooldown - now

            last_refill = float(state.get("token_refill_at") or now)
            balance = float(state.get("token_balance")
                            if state.get("token_balance") is not None else capacity)
            balance = min(capacity, balance + max(0.0, now - last_refill) * refill_per_second)
            last_start = float(state.get("last_request_start_at") or 0)
            gap_wait = max(0.0, last_start + gap - now)
            token_wait = (max(0.0, cost - balance) / refill_per_second
                          if refill_per_second else float("inf"))
            wait = max(gap_wait, token_wait)
            if wait > 0:
                conn.execute(
                    f"""INSERT INTO {TABLE}
                        (scope_type,scope_id,state,token_balance,token_refill_at,updated_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(scope_type,scope_id) DO UPDATE SET
                          token_balance=excluded.token_balance,
                          token_refill_at=excluded.token_refill_at,
                          updated_at=excluded.updated_at""",
                    (scope_type, scope_id, state.get("state", "closed"),
                     balance, now, now),
                )
                conn.commit()
                return False, wait

            balance -= cost
            conn.execute(
                f"""INSERT INTO {TABLE}
                    (scope_type,scope_id,state,token_balance,token_refill_at,
                     last_request_start_at,updated_at)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(scope_type,scope_id) DO UPDATE SET
                      token_balance=excluded.token_balance,
                      token_refill_at=excluded.token_refill_at,
                      last_request_start_at=excluded.last_request_start_at,
                      updated_at=excluded.updated_at""",
                (scope_type, scope_id, state.get("state", "closed"), balance, now, now, now),
            )
            conn.commit()
            return True, 0.0
        except Exception:
            conn.rollback()
            raise


def claim_rate_bundle(claims, *, now=None) -> tuple[bool, float]:
    """Atomically claim every rate contract needed for one HTTP start.

    ``claim_rate_token`` remains the small single-scope API used by compatibility code.  The
    dispatcher must not call it repeatedly: if the final/global gate says no, earlier host or
    phone tokens would already have been spent.  This function evaluates all scopes inside one
    SQLite transaction and writes none of them unless all are ready.

    A claim may additionally provide ``rolling_window_seconds`` and ``rolling_max_starts``.
    Those fields enforce a strict rolling-window ceiling using ``rate_start_events``; the token
    balance still supplies the ordinary refill/start-gap contract.
    """
    now = float(time.time() if now is None else now)
    normalized = []
    for raw in claims or ():
        item = dict(raw)
        scope_type = str(item["scope_type"])
        scope_id = str(item["scope_id"])
        _validate(scope_type, scope_id)
        capacity = max(0.0, float(item.get("capacity", 0)))
        refill = max(0.0, float(item.get("refill_per_second", 0)))
        cost = max(0.0, float(item.get("cost", 1.0)))
        if not capacity or cost > capacity:
            return False, float("inf")
        item.update(scope_type=scope_type, scope_id=scope_id, capacity=capacity,
                    refill_per_second=refill, cost=cost,
                    min_start_gap_seconds=max(
                        0.0, float(item.get("min_start_gap_seconds", 0.0))))
        normalized.append(item)
    if not normalized:
        return True, 0.0

    with rdb._lock:
        conn = rdb.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            prepared = []
            wait = 0.0
            for item in normalized:
                row = conn.execute(
                    f"SELECT * FROM {TABLE} WHERE scope_type=? AND scope_id=?",
                    (item["scope_type"], item["scope_id"]),
                ).fetchone()
                state = dict(row) if row else {}
                if state.get("state") in {"open", "half_open"}:
                    cooldown = float(state.get("cooldown_until") or 0)
                    if cooldown > now:
                        wait = max(wait, cooldown - now)

                last_refill = float(state.get("token_refill_at") or now)
                balance = float(state.get("token_balance")
                                if state.get("token_balance") is not None
                                else item["capacity"])
                balance = min(item["capacity"], balance +
                              max(0.0, now - last_refill) * item["refill_per_second"])
                last_start = float(state.get("last_request_start_at") or 0)
                gap_wait = max(0.0, last_start + item["min_start_gap_seconds"] - now)
                token_wait = (max(0.0, item["cost"] - balance) /
                              item["refill_per_second"]
                              if item["refill_per_second"] else float("inf"))
                wait = max(wait, gap_wait, token_wait)

                window = max(0.0, float(item.get("rolling_window_seconds", 0.0)))
                maximum = max(0, int(item.get("rolling_max_starts", 0)))
                if window and maximum:
                    cutoff = now - window
                    conn.execute(
                        "DELETE FROM rate_start_events WHERE scope_type=? AND scope_id=? "
                        "AND started_at<=?",
                        (item["scope_type"], item["scope_id"], cutoff),
                    )
                    starts = conn.execute(
                        "SELECT started_at FROM rate_start_events WHERE scope_type=? "
                        "AND scope_id=? ORDER BY started_at LIMIT ?",
                        (item["scope_type"], item["scope_id"], maximum),
                    ).fetchall()
                    if len(starts) >= maximum:
                        wait = max(wait, float(starts[0][0]) + window - now)
                prepared.append((item, state, balance))

            if wait > 0:
                conn.rollback()
                return False, wait

            for item, state, balance in prepared:
                conn.execute(
                    f"""INSERT INTO {TABLE}
                        (scope_type,scope_id,state,token_balance,token_refill_at,
                         last_request_start_at,updated_at)
                        VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(scope_type,scope_id) DO UPDATE SET
                          token_balance=excluded.token_balance,
                          token_refill_at=excluded.token_refill_at,
                          last_request_start_at=excluded.last_request_start_at,
                          updated_at=excluded.updated_at""",
                    (item["scope_type"], item["scope_id"],
                     state.get("state", "closed"), balance - item["cost"], now, now, now),
                )
                if (float(item.get("rolling_window_seconds", 0.0)) and
                        int(item.get("rolling_max_starts", 0))):
                    conn.execute(
                        "INSERT INTO rate_start_events(scope_type,scope_id,started_at) "
                        "VALUES(?,?,?)",
                        (item["scope_type"], item["scope_id"], now),
                    )
            conn.commit()
            return True, 0.0
        except Exception:
            conn.rollback()
            raise


TARGET_SPECIFIC_FAILURES = frozenset({"absent", "response_too_large"})


def classify_provider_batch(provider: str, observations, *, now=None) -> dict:
    """Persist one bounded provider verdict from distinct target observations.

    A provider breaker is evidence-based, not a mirror of one unlucky target.  Rate limits
    open immediately; policy/schema failures require two distinct targets; transient failures
    require at least three targets and half of the attempted batch.  Capacity deferrals are
    deliberately ignored because no provider request was made.
    """
    provider = str(provider or "").strip()
    _validate("provider", provider)
    now = int(now if now is not None else _now())
    incoming = {}
    for item in observations or ():
        target_id = str(item.get("target_id") or "").strip()
        if target_id:
            incoming[target_id] = item
    window = max(60, int(getattr(Config, "PROVIDER_BREAKER_EVIDENCE_WINDOW_S", 300)))
    with rdb._lock:
        conn = rdb.connect()
        for target_id, item in incoming.items():
            if item.get("outcome") == "deferred":
                continue
            conn.execute(
                """INSERT INTO provider_observations
                   (provider,target_id,outcome,failure_kind,retry_after_at,observed_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(provider,target_id) DO UPDATE SET
                     outcome=excluded.outcome,failure_kind=excluded.failure_kind,
                     retry_after_at=excluded.retry_after_at,observed_at=excluded.observed_at""",
                (provider, target_id, str(item.get("outcome") or "failed"),
                 str(item.get("failure_kind") or "unknown"),
                 int(item.get("retry_after_at") or 0), now),
            )
        conn.execute("DELETE FROM provider_observations WHERE observed_at<?", (now - window,))
        rows = conn.execute(
            "SELECT target_id,outcome,failure_kind,retry_after_at FROM provider_observations "
            "WHERE provider=? AND observed_at>=?",
            (provider, now - window),
        ).fetchall()
        conn.commit()
    distinct = {row["target_id"]: dict(row) for row in rows}
    # A board that no longer exists (``absent``) or is too large to read describes that one
    # target, not the provider.  Counting them let a burst of stale catalog boards open the
    # breaker for every board of a vendor (feed soak 2026-09-27: Greenhouse open after 19
    # failures, ATS nearly stopped after 85 minutes).  They are neither failures nor attempts.
    attempted = [item for item in distinct.values()
                 if str(item.get("failure_kind") or "") not in TARGET_SPECIFIC_FAILURES]
    failures = [i for i in attempted if i.get("outcome") in {"failed", "partial"}]
    successes = [i for i in attempted if i.get("outcome") in
                 {"changed", "empty", "not_modified"}]
    kinds = [str(i.get("failure_kind") or "unknown") for i in failures]

    reason = None
    cooldown = None
    if "rate_limited" in kinds:
        reason, cooldown = "rate_limited", 15 * 60
    elif kinds.count("policy") >= 2:
        reason, cooldown = "policy", 60 * 60
    elif kinds.count("schema") >= 2:
        reason, cooldown = "schema", 60 * 60
    elif len(failures) >= 3 and len(failures) * 2 >= max(1, len(attempted)):
        reason, cooldown = "transient", 15 * 60

    if reason:
        prior = get("provider", provider) or {}
        retry_after = max((int(i.get("retry_after_at") or 0) for i in failures), default=0)
        return record(
            "provider", provider, state="open", now=now,
            cooldown_until=max(now + cooldown, retry_after or 0),
            consecutive_failures=int(prior.get("consecutive_failures") or 0) + 1,
            reason_code=reason,
        )
    prior = get("provider", provider) or {}
    if successes and prior.get("state") in {"open", "half_open"}:
        with rdb._lock:
            conn = rdb.connect()
            conn.execute("DELETE FROM provider_observations WHERE provider=?", (provider,))
            conn.commit()
        return close("provider", provider, now=now)
    return get("provider", provider) or {
        "scope_type": "provider", "scope_id": provider, "state": "closed"
    }


def filter_provider_eligible(rows, provider_of, *, now=None):
    """Keep all closed-provider rows and at most one expired-breaker recovery probe."""
    now = int(now if now is not None else _now())
    decisions = {}
    eligible = []
    for row in rows:
        provider = str(provider_of(row) or "").strip()
        decision = decisions.get(provider)
        if decision == "allow_all":
            eligible.append(row)
            continue
        if decision == "block":
            continue
        state = get("provider", provider)
        if not state or state["state"] == "closed":
            decisions[provider] = "allow_all"
            eligible.append(row)
        elif (((state["state"] == "open" and
                int(state.get("cooldown_until") or 0) <= now) or
               (state["state"] == "half_open" and
                int(state.get("half_open_lease_until") or 0) <= now)) and
              claim_half_open("provider", provider, now=now)):
            eligible.append(row)
            decisions[provider] = "block"
        else:
            decisions[provider] = "block"
    return eligible
