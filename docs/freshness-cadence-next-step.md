# Next step: spend the new dispatcher headroom on productive sources

**Status:** proposed, not implemented (logged 2026-09-27). Needs measurement and a founder decision
before any cadence constant changes.

## Why this is the next step

The 2026-09-27 dispatcher redesign (fetch-error backoff, idle-lane backoff, thread-clock writer,
multi-start, WFQ selector) raised how much work the feed can do **when sources compete**:

| Load-lab result (1 CPU / 1 GiB, real code) | Before | After |
|---|---|---|
| Full production mix, 30 ms Mongo | 10,490 units/h | 19,865 units/h |
| Full production mix, 80 ms Mongo (OCI -> Atlas-like) | 6,742 units/h | 15,863 units/h |
| Normal steady load (2 h) | 3,310 units/h | 3,299 units/h |

At normal load nothing changed, and that is expected: in steady state a job's freshness is set by
**how often each source is checked**, not by dispatcher capacity. The redesign fixed the bad
moments (restart backlogs, bursts, starved lanes) and created roughly **2x spare capacity**. A user
only sees fresher jobs in steady state if that spare capacity is spent on checking productive
sources more often.

Planning ceiling after the redesign (load-lab numbers scaled x0.58 to the slower production box,
with a 25% safety margin): about **7,100 units/h at 30 ms** and **5,500 units/h at 80 ms** Mongo
round trip. Steady demand today is about **3,300-3,600 units/h**. The usable headroom is therefore
roughly **2,000-3,800 units/h**, before cold-start catch-up needs are reserved.

## Current cadences (src/config.py)

| Source kind | Tier | Interval |
|---|---|---|
| Listing roots (LinkedIn, Indeed, Naukri, niche, Wellfound) | hot / fast / medium / slow / floor | 1 h / 2 h / 4 h / 8 h / 24 h |
| ATS / Workday boards | fast / medium / slow / floor | 3 h / 6 h / 12 h / 24 h |
| ATS / Workday boards | new (probation) | 3 h, for 3 empty-India checks |
| ATS / Workday boards | dormant (no India job seen) | **20 h** (about 97% of ATS boards) |

A new India job on a dormant board can therefore wait up to 20 hours before the feed sees it.

## Candidate changes (to measure, not yet decided)

1. **Productive listing roots to a shorter tier.** Roots that produced delivered jobs recently
   should move up (for example fast 2 h -> 1 h). Only for lanes that are **not** capped by a site
   envelope: Internshala, Unstop, Cutshort, Indeed, ATS, Workday. LinkedIn, Naukri and Wellfound are
   limited by their phone/route safety envelopes and must not be sped up this way.
2. **Shorter dormant ATS cadence.** 20 h -> 8-12 h costs about +1,000-1,500 visits/h at 20,000
   boards (capacity audit, 2026-09-26). This is the biggest single freshness gain for company career
   boards and fits inside the headroom at 30 ms; at 80 ms it needs the margin checked first.
3. **Board promotion on first India hit.** A dormant board that just produced an India job should
   move to the fast tier immediately (check that the HPS scoring already does this quickly enough).

## How to decide and verify

* Set a freshness target first: **p95 time from source posting to delivery**, measured per source.
  Without it, a cadence change cannot be judged.
* Re-run the load lab (`tests/load/`) with the proposed cadences at 30 and 80 ms, including a
  cold-start scenario, and require: zero route-envelope violations, no lane picked mostly by its
  service-gap floor (`feed_dispatch_picks_total{reason="floor"}`), writer duty sleep and handoff wait
  near zero, and cold-start catch-up still within the agreed window.
* Measure the production Mongo round trip and host CPU steal (`feed_host_cpu_ratio{mode="steal"}`)
  before choosing between the 30 ms and 80 ms numbers.
* Change one cadence family at a time and watch the per-source freshness and the capacity metrics
  (`docs/observability.md`, "Dispatcher capacity metrics") for a full day before the next change.
