# Next step: measure LinkedIn's real per-phone limit

Status: proposed (2026-09-28), not started. Do it after the per-board phone budgets are live.

## Why

Each (phone, board) now has its own hourly budget (`PHONE_BOARD_HOURLY_BUDGET`, see
[continuous-source-dispatcher](continuous-source-dispatcher.md#per-board-phone-budgets-2026-09-28)):

| Board | Budget per phone per hour | Evidence |
|---|---|---|
| Naukri | 71 | Measured: production needs ~41; trouble started above ~1,200/h on one IP. Hard cap 300. |
| Wellfound | 120 | The server IP's pace today (one start per 30 s). |
| LinkedIn | 404 | **None.** Inherited from the old shared rule (475 minus Naukri's 15%). |

LinkedIn refuses bursts, and the 1.6 s start gap (`JOBSPY_PROXY_PACE_SECONDS`) controls bursts.
The gap alone would allow ~2,250 starts per phone per hour. So 404 may be far below what a phone
can safely do for LinkedIn, and LinkedIn detail pages (the job descriptions) may wait longer
than they need to.

## How

The adaptive rate makes this safe to try: a LinkedIn block halves LinkedIn's rate on that phone
only, and it grows back slowly (10% of the budget per 10 quiet minutes).

1. Watch a normal week at 404: `feed_phone_board_rate_per_hour{board="linkedin"}` (does it stay
   at the budget?), LinkedIn blocks per phone, and the LinkedIn detail backlog
   (`feed_queue_oldest_due_age_seconds{lane="detail",provider="linkedin"}`).
2. If the rate stays at the budget and the detail backlog grows, raise LinkedIn's budget in steps
   (for example 404 -> 600 -> 800), one step per few days, through a reviewed code change.
3. At each step, record: blocks per phone per day, the lowest adaptive rate seen, detail backlog
   age, and LinkedIn jobs delivered per day.
4. Stop at the first step where blocks rise clearly or the adaptive rate keeps falling. Set the
   budget to the last clean step minus a margin. That number is LinkedIn's measured limit.

Naukri's budget is not part of this: its limit is cumulative volume per IP, and it is already
measured.
