"""Is an ATS platform returning usable data RIGHT NOW? One board, one command, no side effects.

This sits below dev_run_once.py deliberately. That harness proves the whole chain (registry ->
pipeline -> Mongo -> bot) and needs dev credentials and a running bot. This one answers the
narrower question that is asked far more often -- "does the fetcher still match what the vendor
sends today?" -- with NO Mongo, NO bot and NO writes of any kind. The archive is switched off.

It exists because a source fails in ways a unit test cannot see. Every fetcher is pinned by
tests against a fixture, and every one of those tests passes while the live site changes a
field, a page size or a date format. Those failures look like an empty board, not like an error.

It runs the same three steps the feed runs for a board:
  1. the fetcher (the whole board, every page);
  2. the location and freshness contracts on every row;
  3. for a platform with a detail step, the detail request for a few rows. On a platform whose
     date is only on the job page (iCIMS, some Taleo zones), the date of a row is known only after this step, so
     the verdict for such a board is about the rows that were checked. Raise `--details`.

USAGE (run from the feed/ directory)
    python tests/manual_tests/live_source_check.py                              # every sample
    python tests/manual_tests/live_source_check.py oc                           # one platform
    python tests/manual_tests/live_source_check.py oc jpmc.fa.oraclecloud.com   # one board
    python tests/manual_tests/live_source_check.py ic --details 10              # more details

WHAT THE VERDICT MEANS
    OK          India rows came back and at least one is inside the delivery window
    NO-FRESH    India rows came back with dates, but none is inside the delivery window today
    NO-DATE     India rows came back with no usable date -> stored, NEVER delivered
    NO-INDIA    the board is alive and has no India-eligible row
    EMPTY       the board answered and has no postings at all
    FAILED      the fetcher reported a failure (the kind is printed). Look at this one first.
    PARTIAL     rows came back but the read stopped early (the kind is printed)
"""
import os
import sys
import time
from collections import Counter
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DEVELOPMENT_MODE", "1")
os.environ.setdefault("MONGO_URI_DEV", "mongodb://localhost:27017/pigeon_live_check")

# Real, live boards per platform, chosen to cover the awkward cases and not only the happy path.
# Keep at least two per platform: one tenant proves nothing about a vendor that lets each
# customer configure what it publishes.
SAMPLES = {
    "oc": ["jpmc.fa.oraclecloud.com",                       # 2 pages of India rows
           "fa-ewjt-saasfaprod1.fa.ocs.oraclecloud.com",    # EXL: 12 pages, mostly non-tech
           "eeho.fa.us2.oraclecloud.com"],                  # Oracle: few India rows, 1 page
    "ic": ["careers-walterpmoore",     # 30 India rows on 2 pages, real dates on the job page
           "careers-shure",            # 7 India rows; the job page date is GENERATED -> NO-DATE
           "careers-quest",            # codes behind a super-region: APJ-IN-TG-Hyderabad
           "careers-teksystems"],      # only US-IN-Indianapolis: EMPTY under the India scope
    "tl": ["hyatt/1",                  # 17 pages under the India facet; the list has a date
           "worleyparsons/ext",        # no date column: the date is on the job page
           "cu/2",                     # no India facet value: read unscoped -> NO-INDIA
           "schneider/1"],             # no location column and no date column
    "tk": ["whatfix101",               # India rows; country NAME in the feed
           "exotel",                   # 5 of 31 rows have no country: the city text decides
           "adidevtechnologies",       # 133 rows in one feed (the page shows 100): NO-INDIA
           "browserstack"],            # an account left open since 2014: NO-FRESH
    "hb": ["7844",                     # Numerator: the most India rows; a date can be ahead
           "7648",                     # Kibo Commerce: Pune rows coded `IND- MH- Pune`
           "6481",                     # Veracode: US, GB and DE rows, country code `us` or `US`
           "6871"],                    # Bronco Energy: US only -> NO-INDIA
}


def _location(row):
    from src.pipeline.location_contract import parse_location
    return parse_location(
        row.get("location"), structured_places=row.get("structured_places"),
        work_mode=row.get("work_mode"), remote_scope=row.get("remote_scope"),
        india_context=bool(row.get("india_context")), location_source="listing")


def _clock(source, row):
    from src.pipeline.freshness import evaluate
    return evaluate(SimpleNamespace(
        source=source, url=row.get("url") or "", published=row.get("published"),
        source_posted_value=row.get("source_posted_value"),
        publication_precision=row.get("publication_precision"),
        publication_provenance=row.get("publication_provenance")))


def check(code, slug, details=3):
    """One board. Returns (verdict, counts, sample lines)."""
    from src.config import Config
    from src.sources import ats

    Config.ARCHIVE_ENABLED = False            # a check must not write archive files
    fetcher = ats.FETCHERS.get(code)
    if not fetcher:
        return "FAILED", {"failure": f"no fetcher for code {code!r}"}, []

    started = time.perf_counter()
    result = fetcher(slug)
    counts = {"seconds": round(time.perf_counter() - started, 1)}
    if result is None:
        return "FAILED", dict(counts, failure="no usable response"), []
    company, rows, _etag = result
    outcome = getattr(result, "outcome", "changed")
    metadata = getattr(result, "metadata", None) or {}
    counts.update(company=company, rows=len(rows), pages=metadata.get("page_count"),
                  reported_total=metadata.get("reported_total"))
    if outcome == "failed":
        return "FAILED", dict(counts, failure=getattr(result, "failure_kind", None)), []

    source = ats.ATS_SOURCE.get(code, code)
    eligibility, clocks, india, waiting = Counter(), Counter(), [], []
    for row in rows:
        facts = _location(row)
        eligibility[facts.india_eligibility] += 1
        if facts.india_eligibility != "eligible":
            continue
        spec = row.get("_detail_spec") or {}
        if spec.get("date_from_detail") and row.get("published") is None:
            # The list has no date for this row. Its job page does (or does not).
            if not spec.get("stale_hint"):
                waiting.append(row)
            continue
        clock = _clock(source, row)
        clocks[f"{clock.decision}:{clock.reason}"] += 1
        india.append((row, clock))
    counts.update(eligible=eligibility["eligible"], ineligible=eligibility["ineligible"],
                  unknown=eligibility["unknown"],
                  no_url=sum(1 for row in rows if not row.get("url")),
                  with_detail_step=sum(1 for row in rows if row.get("_detail_spec")))

    lines = []
    fresh = [(row, clock) for row, clock in india if clock.decision == "fresh"]
    sample = [row for row, _clock_facts in (fresh or india)][:max(0, details)]
    checked = waiting[:max(0, details)]
    for row in sample + checked:
        spec = row.get("_detail_spec")
        line = (f"{str(row.get('title'))[:44]:46} | {str(row.get('location'))[:26]:28} | "
                f"{str(row.get('source_posted_value'))[:20]:20}")
        if spec:
            update, status = ats.fetch_ats_detail(spec)
            final = dict(row, **(update or {}))
            clock = _clock(source, final)
            if row in checked:
                clocks[f"{clock.decision}:{clock.reason}"] += 1
                india.append((final, clock))
            text = str(final.get("role_evidence_raw") or "")
            line += (f" | {clock.decision}\n          detail={status} description={len(text)} "
                     f"chars experience={final.get('experience')!r} "
                     f"job_type={final.get('job_type')!r} "
                     f"india_after_detail={_location(final).india_eligibility}")
        else:
            line += (f" | {_clock(source, row).decision}\n          description="
                     f"{len(str(row.get('role_evidence_raw') or ''))} chars")
        lines.append(line + f"\n          {row.get('url')}")
    fresh = [(row, clock) for row, clock in india if clock.decision == "fresh"]
    counts.update(fresh=len(fresh), clock=dict(clocks))
    if waiting:
        counts.update(date_on_job_page=len(waiting), job_pages_checked=len(checked))

    if outcome == "partial":
        return "PARTIAL", dict(counts, failure=getattr(result, "failure_kind", None)), lines
    if not rows:
        return "EMPTY", counts, lines
    if not eligibility["eligible"]:
        return "NO-INDIA", counts, lines
    if fresh:
        return "OK", counts, lines
    if india and all(clock.decision == "no_date" for _row, clock in india):
        return "NO-DATE", counts, lines
    return "NO-FRESH", counts, lines


def run(code, boards, details):
    from src.sources.ats import ATS_NAME
    print(f"\n{'=' * 96}\n{code} ({ATS_NAME.get(code, '?')})\n{'=' * 96}")
    for board in boards:
        try:
            verdict, counts, lines = check(code, board, details)
        except Exception as error:
            print(f"  {board}  RAISED {type(error).__name__}: {str(error)[:120]}")
            continue
        print(f"  {board}  ->  {verdict}")
        print(f"      {counts}")
        for line in lines:
            print(f"      - {line}")


def main():
    args = [arg for arg in sys.argv[1:] if arg.strip()]
    details = 3
    if "--details" in args:
        position = args.index("--details")
        details = int(args[position + 1])
        del args[position:position + 2]
    if args and args[0] not in SAMPLES:
        sys.exit(f"unknown platform {args[0]!r}. known: {', '.join(SAMPLES)}")
    if len(args) >= 2:
        targets = {args[0]: args[1:]}
    elif args:
        targets = {args[0]: SAMPLES[args[0]]}
    else:
        targets = SAMPLES

    print("live source check — no Mongo, no bot, no writes")
    for code, boards in targets.items():
        run(code, boards, details)
    print("\nverdicts: OK=has deliverable rows · NO-FRESH=dated but old · NO-DATE=never "
          "deliverable · NO-INDIA=alive, no India rows · EMPTY=no postings · "
          "FAILED/PARTIAL=look at the failure kind\n")


if __name__ == "__main__":
    main()
