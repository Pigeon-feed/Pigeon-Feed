# Wellfound and ZappyHire bounded discovery

These two sources needed explicit bounds for different reasons: Wellfound exposes a large
browser-rendered-looking market through structured HTTP state, while ZappyHire's tenant endpoint
can otherwise look like an invitation to replay its complete history.

## Wellfound: browserless and restart-safe

[`src/sources/wellfound.py`](../src/sources/wellfound.py) uses `curl_cffi` and the resolved Apollo
state embedded in the response. It does not run Playwright, Chromium, or a headed browser. It
preserves native job identity, company, title, bounded description, experience, remote state,
locations, `liveStartAt`, and the source URL.

Coverage has two durable lanes in [`scan_work`](../src/registry/scans.py):

- a broad India ring, dispatcher weight 5;
- official role residuals, dispatcher weight 1.

Both share one direct route: one request in flight and at least 30 seconds between request starts.
Each successful page writes exactly one continuation; terminal pages close the generation. A
restart reclaims the lease instead of restarting page one.

The official role taxonomy is parsed from exact generic `/role/<slug>` anchors on the browse page;
legacy `/role/l/<slug>/<location>` anchors remain a compatibility input, while off-host, reserved
and deeper paths are rejected. The generic catalog URL does not replace the residual fetch route:
India residual pages still use `/role/l/<slug>/india`.

The taxonomy is adopted only when at least 400 valid roles are present. A failed, login/challenge or
partial refresh keeps the last-known-good catalog. Each attempt persists bounded status, final
host/path, content type, byte size, route-shape counts and a schema fingerprint separately from the
accepted catalog's age. Metrics warn after eight days without an accepted refresh; the release
soak fails at fourteen days. Broad page-count growth is accepted
immediately; a smaller count needs two matching complete generations before pages are retired, so
a transient truncated response cannot silently shrink coverage.

### Rollout states

| State | `WELLFOUND_FETCH_ONLY` | `WELLFOUND_ENABLED` | `WELLFOUND_DELIVER` | Effect |
|---|---:|---:|---:|---|
| off | 0 | 0 | 0 | no structured scan |
| transport validation | 1 | 0 | 0 | fetch/count/commit scan progress; no Mongo ingestion |
| ingest shadow | 0 | 1 | 0 | ingest non-deliverable jobs for truth and coverage review |
| live | 0 | 1 | 1 | ordinary pipeline and delivery eligibility |

Legacy Wellfound RSS discovery is ignored whenever structured fetch-only or ingestion is active.
No production transport soak has been claimed yet; that remains behind the later integrated soak.

## ZappyHire: a bounded recent frontier

ZappyHire remains an ATS tenant, not a broad catalog expansion. Its adapter requests the newest
rows in descending order and stops when any safe boundary is reached:

- a row is older than the 30-hour lookback floor;
- the previous committed `(created_at, source_id)` frontier is crossed;
- the endpoint terminates normally;
- the configured safety rail is reached and the run is marked incomplete.

Timestamps are normalized from seconds or milliseconds before ordering and comparison. The
frontier advances only after a complete successful ingest and only monotonically; a partial,
failed, or parse-corrupt run cannot move it. Equal timestamps use native source ID as the stable
tiebreaker. This retains overlap for late visibility without replaying a tenant's full history.

The implementation lives in [`src/sources/ats.py`](../src/sources/ats.py) and the durable frontier
columns in [`src/registry/boards.py`](../src/registry/boards.py).
