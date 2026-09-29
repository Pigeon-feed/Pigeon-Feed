# Release soak and live-source validation plan

> Moved from `docs/release-soak-plan-2026-09-22.md` on 2026-09-30, next to the soak compose files
> and scripts it describes. Run compose commands from the feed repo root.

**Decision locked:** 22 September 2026  
**Scope:** local rehearsal, independent source gates, and the final two-service release soak

This document records the test contract only. It does not enable a source, delivery, or Telegram
in production.

## Final release soak — required scope

The final release soak must exercise the production entry points and include:

- ATS, Workday, JobSpy, niche, **and Wellfound** through the continuous dispatcher;
- feed delivery enabled against the development bot;
- the development Telegram bot sending to the two existing development users plus purpose-built
  synthetic development users for role/location/experience scenarios, with a hard maximum of 100
  synthetic members;
- the feed constrained to the OCI shape: 1 OCPU, 1 GiB RAM, and 2 GiB swap;
- the bot constrained to the Render shape: 512 MiB RAM;
- durable intake, matcher stages, final decisions, outbox enqueue, send-time rechecks, and Telegram
  success/failure in the report; and
- provider/lane backlog, oldest-ready age, retry/dead/expired states, CPU duty, RSS, swap, pressure,
  rate gates, breaker state, and delivery reconciliation.

HTTP acceptance by the bot is not a Telegram delivery. The final report must distinguish feed
write, bot durable acceptance, matcher completion, outbox enqueue, and successful Telegram send.

Wellfound remains isolated behind its own switches and direct route gate. A local Wellfound result
does not replace the required production-host transport check; both results must be recorded.

The final release soak happens only after the applicable B/C implementation and deterministic
tests are complete. It is not used to design or calibrate unfinished matcher behavior.

### Immutable evidence bundle

After the Compose services are healthy, force D04's named Wellfound catalog path once through its
normal persisted request gate and parse one representative India residual page:

```powershell
docker compose -p pigeon_release_soak -f tests/soak/compose.soak.yaml exec -T server `
  python -m tools.release_soak_preflight
```

The command is development-only, requires a ≥400-role atomic adoption, and exits nonzero if either
the current catalog or `/role/l/<slug>/india` parser contract fails. It does not wait for the normal
weekly refresh interval.

The D03 monitor then owns one new run directory and never appends to an earlier CSV. Start it in the
foreground:

```powershell
.\.venv\Scripts\python.exe tests\soak\monitor.py --hours 6 --interval 30
```

It prints the created `temp_files/soak-runs/<run-id>` directory. That directory contains one
manifest, exclusive samples CSV, and bounded feed/bot log artifacts. The manifest records the run
ID, command, commits, image/container identities, intended timing, terminal state, and monitor exit
code. Ctrl-C or an evidence failure permanently marks that run invalid; a retry always creates a
new directory.

Generate the verdict only from the completed directory:

```powershell
.\.venv\Scripts\python.exe tests\soak\report.py `
  --run-dir temp_files\soak-runs\<run-id>
```

The monitor distinguishes unavailable evidence from a legitimate numeric zero. A container exit
invalidates the run immediately; three consecutive missing required samples invalidate it. A bot
503 remains recorded so recovery can be diagnosed, but any unhealthy interval fails the release
report. A valid report additionally requires at least 98% scheduled/resource coverage, unique
monotonic timestamps, stable container identities, no gap over two intervals, no OOM and no
unexplained unhealthy service interval.

## Two-hour local source/load rehearsal — allowed before B/C completion

A two-hour rehearsal is useful before the final soak, but it has a narrower verdict. It may prove:

- the continuous dispatcher, not `run_source()` shortcuts, owns every tested work unit;
- direct lanes start at the intended cadence and do not reconverge into CPU/network spikes;
- request, byte, in-flight, CPU-duty, and memory limits remain enforced under real responses;
- providers and lanes make bounded fair progress and one unhealthy source does not stop siblings;
- retries, breakers, deadlines, queue depth, and oldest-due age behave coherently;
- feed-to-development-bot protocol-v2 intake works with delivery enabled; and
- the development Telegram path can complete for an explicitly ready test user.

It is **not** the final release soak. Two hours cannot validate the 6-hour catalog reconciliation,
20-hour dormant-board ceiling, day-scale schedules, production phone-route capacity, or completed
B/C matcher behavior.

### Network boundary for the local rehearsal

The production phone proxies must not be borrowed for this workstation test. Use the workstation's
ordinary residential internet for direct-capable sources. LinkedIn and Naukri may use the existing
test-only `JOBSPY_ALLOW_DIRECT` path on this workstation; the production default remains `False`.
On 22 September 2026, bounded fetch-only probes through the real native clients succeeded without
a proxy: Naukri returned 20 rows in one request, and LinkedIn returned its nationwide backbone
rows without a block. These probes made no database, bot, Telegram, or delivery writes.

The LinkedIn comparator is not the sustained-load harness. A blank nationwide query is deliberately
raised to `LINKEDIN_BACKBONE_MAX_RESULTS` (200), and the comparator walks that depth synchronously.
The continuous dispatcher instead persists the continuation and fetches one search page per claimed
work unit. During the local rehearsal, use the continuous dispatcher and a test-only backbone depth
of 20 rows so the test remains bounded while still exercising continuation, pacing, fairness, and
retry behavior. Naukri must likewise run through its native continuous-dispatcher work units rather
than a one-shot adapter shortcut.

If either direct lane becomes refused during the rehearsal, stop that lane and report
`workstation_direct_blocked`; do not rotate identities, evade a challenge, or reinterpret it as an
empty source. A successful workstation-direct result validates the parser and dispatcher path, but
does not certify the production phone-proxy route. Production-route verification remains a separate
gate.

This limitation changes the load mix, so the rehearsal can validate dispatcher mechanics and
direct-source normalization but cannot certify production-equivalent JobSpy throughput.

## Independent Unstop 30-versus-100 equivalence gate

The Unstop comparison is independent of B/C and may run before the two-hour rehearsal. Keep
delivery disabled for the comparison and preserve normal identity/seen caches. Across multiple
fresh windows compare native IDs, unique fresh jobs, page overlap, omissions, duplicates,
pagination termination, bytes, latency, and resource use.

The 100-row mode is adopted only if it is equivalent for fresh unique supply and does not create a
new parser, freshness, identity, or resource failure. That gate passed on 22 September 2026; the
code-owned production contract is now 100 rows.

### Gate progress — 22 September 2026

Two delivery-disabled, database-free full-inventory comparisons completed from the residential
workstation. The second reversed which page size ran first. Both produced exactly the same result:

| feed | 30-row requests / raw / unique | 100-row requests / raw / unique | fresh IDs only at 30 | fresh IDs only at 100 |
|---|---:|---:|---:|---:|
| jobs | 31 / 892 / 810 | 10 / 895 / 894 | 0 | 2 |
| internships | 25 / 691 / 583 | 8 / 694 / 677 | 0 | 24 |

The difference is not a sequential-fetch accident: reversing order reproduced it exactly. The
30-row layout repeats many IDs across pages (82 duplicate job rows and 108 duplicate internship
rows), while the 100-row layout had one and 17 respectively. So far, 100 is strictly better for
fresh unique recall and uses about two-thirds fewer requests.

A time-separated full-inventory window several hours later passed as well. Jobs had identical fresh
ID sets while 100 used 10 requests instead of 31. For internships, 100 retained every fresh ID from
30 and found eight additional fresh IDs, using 8 requests instead of 25. Both modes reached their
real terminal page. The repeated result approves the code-owned promotion to 100 rows.

## Two-hour local rehearsal result — 22/23 September 2026

The real continuous dispatcher, isolated development bot, local MongoDB, hosted matcher and the
approved development Telegram recipient ran together for 119.5 minutes. Delivery was enabled. The
feed used the OCI limits (1 CPU, 1 GiB memory, 2 GiB memory-plus-swap allowance) and the bot used the
Render limit (512 MiB). Production phone proxies were blank; JobSpy's explicit test-only direct
route used the workstation connection.

This was the allowed pre-B/C rehearsal, **not** the final release soak. Its evidence is deliberately
split instead of being reduced to one misleading pass/fail label.

### What passed

- The feed completed 5,323 durable work units across ATS, Workday, LinkedIn listing/detail,
  Naukri, Indeed, Internshala, Cutshort, Unstop and Wellfound lanes. One source did not stop its
  siblings.
- Feed memory averaged 204 MiB and peaked at 230 MiB; bot memory averaged 84 MiB and peaked at
  98 MiB. Neither service swapped or recorded an OOM kill. Average CPU was 13% for feed and 4.1%
  for bot; observed peaks were 81.8% and 39.9% respectively.
- The feed recorded 2,725 successful bot deliveries. The isolated bot persisted 2,739 unique
  matcher jobs by shutdown, proving durable protocol-v2 intake under concurrent source load.
- The hosted matcher completed 509 jobs and the delivery path successfully sent five matching
  alerts to the development Telegram recipient. The outbox stayed drained; there were no Telegram
  retries, rate limits, abandoned sends, or stale drops.
- Direct-source parsing produced 1,439 written Naukri rows and 19 written LinkedIn search rows.
  LinkedIn detail processing also completed 2,623 durable units. This validates the workstation
  direct parser/dispatcher path, not the production phone route.
- The final focused dispatcher/config/niche/JobSpy suite passed 291 tests after the run.

### What did not pass, and why it matters

- Matcher catch-up failed under the current free provider limits: 2,230 of 2,739 jobs remained
  pending at shutdown (2,112 still queued, 104 waiting for Groq occupation cards, 10 waiting for
  Voyage embeddings and four waiting for Voyage rerank). The bot recorded 22 Groq rate-limit
  errors, 31 Voyage rate-limit errors, and nine other provider/transport errors. This is the main
  release-capacity failure; stable memory does not compensate for an ever-growing matcher queue.
- Eight dispatcher work units saw internal transient failures during Atlas/DNS interruptions. The
  durable lanes continued afterwards, but the strict no-internal-failure soak check therefore
  failed. No failure was converted into a false successful terminal page.
- Sustained workstation-direct LinkedIn access was imperfect: 459 target polls were healthy, but
  14 returned broken/soft-block markup, four were blocked, six had proxy/transport outcomes and ten
  were empty. Direct access is useful for local validation but is not production-route approval.
- Wellfound broad work continued from its last-known-good target and wrote 37 jobs, while seven
  catalog maintenance attempts rejected an empty/truncated replacement. That is correct
  last-known-good behavior, but the production-host Wellfound transport gate remains open.
- The rehearsal reused the development registry, which already contained due work. At shutdown it
  still exposed old runnable backlog (especially Ashby and several scan generations). Therefore the
  run demonstrates bounded concurrent progress and resource safety, not a clean-registry drain-time
  measurement.

### Verdict

The source dispatcher and two-service delivery wiring are viable on the deployed memory/CPU
shapes. The final release cannot yet claim end-to-end capacity because the free hosted-model tier
processed only 509 of 2,739 admitted jobs during the window. The next final soak must start from a
documented clean/reconciled registry, use the intended production provider tier or an equivalent
capacity fixture, and require matcher backlog age/depth to converge rather than merely proving that
some Telegram messages were sent.

The later five-hour discovery run on 24 September is also not release evidence: its original
resource monitor silently wrote zeroes when Docker access failed, two monitor processes then wrote
one CSV, and the bot remained HTTP-unhealthy after `matcher_advance` died. Those observations drove
the immutable D03 bundle above; none of the older CSV files may be combined with a future run.

## Rehearsal tooling corrections — completed

The rehearsal closed all five tooling gaps identified before the run:

1. The live harness uses `ContinuousDispatcher`; it does not call `run_source()` shortcuts.
2. The Compose stack constrains both services and gives the bot an isolated local MongoDB.
3. The monitor/report follows bot intake, hosted-provider work, matcher completion, outbox state and
   Telegram success rather than treating HTTP acknowledgement as delivery.
4. Source enablement is explicit. Missing phone routes remain visible, test-only direct routing is
   opt-in, and Wellfound is included.
5. `bot/tools/seed_soak_user.py` hard-refuses non-development or non-local databases and seeds only
   the configured development admin recipient as matching-ready.

## Recommended execution order

1. Run the bounded Unstop 30-versus-100 equivalence window.
2. Correct the local dispatcher and two-service soak tooling above.
3. Run the two-hour local direct-source/load rehearsal with Wellfound and development delivery.
4. Implement and verify B/C.
5. Run the complete final release soak and the separate production-host phone/Wellfound gates.
