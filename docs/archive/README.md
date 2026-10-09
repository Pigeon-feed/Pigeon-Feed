# Archive

Older documents, kept for their measurements and their reasoning.

**They do not describe the feed as it runs today.** For the current behaviour, read the pages
listed in [AGENTS.md](../../AGENTS.md). Unfinished work that was written in these pages was
moved to [pending-work-and-risks](../pending-work-and-risks.md) on 2026-10-09.

| Document | What it was | Read this instead |
|---|---|---|
| [known-issues](./known-issues.md) | The issue list from July to September 2026: the August production audit, the Atlas capacity scare, the old matcher's calibration, the first JobSpy findings. Most entries are fixed or belong to the old matcher. | [pending-work-and-risks](../pending-work-and-risks.md) |
| [jobspy-adapter-design](./jobspy-adapter-design.md) | The design and the measurements for the Indeed / LinkedIn / Naukri tier, written before it was built. Source comments cite it by section number. | [sources-and-adapters](../sources-and-adapters.md), [continuous-source-dispatcher](../continuous-source-dispatcher.md), [coverage-backbones](../coverage-backbones.md) |
| [linkedin-adapter](./linkedin-adapter.md) | Why LinkedIn got its own client (August 2026): field comparison, verdict table, coverage measurements, defects from the first live runs. | [sources-and-adapters](../sources-and-adapters.md) |
| [multi-domain-source-expansion-plan](./multi-domain-source-expansion-plan.md) | The September 2026 plan to widen every source family before matcher calibration, with its checkpoints. Built or overtaken. | [coverage-backbones](../coverage-backbones.md) |
| [source-pacing-and-server-split](./source-pacing-and-server-split.md) | Why the 30-minute tick was replaced by bounded work units, and a plan for a second server that was not built. | [continuous-source-dispatcher](../continuous-source-dispatcher.md) |

Rules for this folder:

- Do not update these pages to match the code. Fix a broken link, nothing more.
- Do not start work from a plan in this folder. If something here is still worth doing, add it
  to [pending-work-and-risks](../pending-work-and-risks.md) first.
