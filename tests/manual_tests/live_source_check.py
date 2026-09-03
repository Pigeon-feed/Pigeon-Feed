"""Is a source actually returning data RIGHT NOW? One board, one command, no side effects.

This sits below dev_run_once.py deliberately. That harness proves the whole chain (registry ->
pipeline -> Mongo -> bot) and needs dev credentials and a running bot to do it. This one answers
the narrower question you ask far more often -- "is the parser still matching today's markup?" --
and answers it with NO credentials, NO Mongo, NO bot and NO writes of any kind.

It exists because a source fails in ways a unit test cannot see. Every fetcher here is pinned by
tests against a fixture, and every one of those tests passes while the live site quietly changes
a class name, adds a bot wall, renumbers its pagination or stops publishing a date. Two of the
four platforms added in 2026-08 shipped with a bug that only appeared on the SECOND tenant, and
both bugs presented as an empty board rather than an error.

USAGE (run from the feed/ directory)
    python tests/manual_tests/live_source_check.py                  # every platform, sample boards
    python tests/manual_tests/live_source_check.py sf               # one platform, its samples
    python tests/manual_tests/live_source_check.py sf jobs.sap.com  # one specific board
    python tests/manual_tests/live_source_check.py oracle eeho.fa.us2.oraclecloud.com/CX_1

WHAT THE VERDICT MEANS
    OK          rows came back, they pass India+tech, and they carry real dates -> deliverable
    NO-DATE     rows came back but carry no posting date -> corpus only, NEVER delivered.
                Expected for Trakstar (the platform publishes none) and for SuccessFactors
                tenants that publish none. Anywhere else it is a regression.
    NO-INDIA    the board is alive and has no India tech roles. Normal for a US-only board.
    EMPTY       the board answered and returned no postings at all.
    DEAD        the fetcher returned None -- a health verdict. Repeated, this deactivates the
                board in the registry, so it is the one to look at first.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("DEVELOPMENT_MODE", "1")
os.environ.setdefault("MONGO_URI_DEV", "mongodb://localhost:27017/pigeon_live_check")

# Sample boards per platform. These are REAL, live boards chosen to exercise the awkward cases,
# not the happy path: a tenant that publishes no dates, a tenant with a different page size, a
# board with no India roles at all. Keep at least two per platform -- one tenant proves nothing,
# which is the lesson both Oracle and SuccessFactors taught.
SAMPLES = {
    "sf": ["jobs.sap.com",            # 25 tiles/page, full microdata
           "jobs.bayer.com"],         # 10 tiles/page, NO date anywhere -> expect NO-DATE
    "tk": ["browserstack",            # India roles, platform publishes no date -> expect NO-DATE
           "chargebee"],
    "ic": ["careers-intrepidsolutions",   # US-only -> expect NO-INDIA
           "careers-teleperformance"],
    "hb": ["7844",                    # 60 jobs, 14 India, dateless -> expect NO-DATE
           "5535"],                   # 849 jobs, all US -> expect NO-INDIA
    "tl": ["cu"],                     # University of Colorado; dated -> expect OK (US, no India)
    "oracle": ["eeho.fa.us2.oraclecloud.com/CX_1",
               "jpmc.fa.oraclecloud.com/CX_1001"],
}


def _fmt(n, width=5):
    return str(n).rjust(width)


def check_ats(code, slug):
    """One ATS-shaped board. Returns (verdict, counts, samples)."""
    from src.sources import ats
    from src.pipeline.categorize import is_india, classify_category

    fetcher = ats.FETCHERS.get(code)
    if not fetcher:
        return "DEAD", {}, [f"no fetcher registered for code {code!r}"]

    t0 = time.perf_counter()
    res = fetcher(slug)
    ms = int((time.perf_counter() - t0) * 1000)
    if res is None:
        return "DEAD", {"ms": ms}, []

    company, rows, _etag = res
    india = [r for r in rows if is_india(r.get("location") or "")]
    tech = [r for r in india if classify_category(r.get("title") or "")]
    dated = [r for r in tech if r.get("published")]
    counts = {"ms": ms, "company": company, "rows": len(rows),
              "india": len(india), "tech": len(tech), "dated": len(dated),
              "exp": sum(1 for r in tech if r.get("experience"))}

    if not rows:
        return "EMPTY", counts, []
    if not tech:
        return "NO-INDIA", counts, []
    verdict = "OK" if dated else "NO-DATE"
    return verdict, counts, (dated or tech)[:3]


def check_oracle(board):
    """One ORC board, given as "host/site"."""
    from src.sources import oracle
    from src.pipeline.categorize import is_india, classify_category

    if "/" not in board:
        return "DEAD", {}, ["oracle boards are 'host/siteNumber', e.g. eeho.fa.us2.oraclecloud.com/CX_1"]
    host, site = board.split("/", 1)

    t0 = time.perf_counter()
    # Resolve this tenant's own facet id -- it is NOT shared between tenants.
    loc = oracle.resolve_location_id(host, site, "India")
    try:
        rows, total = oracle.fetch(host, site, pages=1, location_id=loc)
    except Exception as e:
        return "DEAD", {"ms": int((time.perf_counter() - t0) * 1000),
                        "error": type(e).__name__}, []
    ms = int((time.perf_counter() - t0) * 1000)

    india = [r for r in rows if is_india(r.get("location") or "")]
    tech = [r for r in india if classify_category(r.get("title") or "")]
    dated = [r for r in tech if r.get("posted")]
    counts = {"ms": ms, "company": f"facet={loc or 'unscoped'}", "rows": len(rows),
              "india": len(india), "tech": len(tech), "dated": len(dated),
              "exp": 0, "total": total}
    if not rows:
        return "EMPTY", counts, []
    if not tech:
        return "NO-INDIA", counts, []
    return ("OK" if dated else "NO-DATE"), counts, (dated or tech)[:3]


def run(platform, boards):
    print(f"\n{'=' * 78}\n{platform.upper()}\n{'=' * 78}")
    for b in boards:
        try:
            if platform == "oracle":
                verdict, c, samples = check_oracle(b)
            else:
                verdict, c, samples = check_ats(platform, b)
        except Exception as e:
            print(f"  {b:44} RAISED {type(e).__name__}: {str(e)[:60]}")
            continue

        head = (f"  {b:44} {verdict:9}"
                f" rows={_fmt(c.get('rows', 0))} india={_fmt(c.get('india', 0))}"
                f" tech={_fmt(c.get('tech', 0))} dated={_fmt(c.get('dated', 0))}"
                f" {c.get('ms', 0)}ms")
        print(head)
        if c.get("company"):
            print(f"      {c['company']}")
        for r in samples:
            pub = r.get("published") or r.get("posted")
            print(f"      - {str(r.get('title'))[:40]:42}"
                  f" | {str(r.get('location'))[:22]:24} | {str(pub)[:10]}")


def main():
    args = [a for a in sys.argv[1:] if a.strip()]
    if args and args[0] not in SAMPLES:
        sys.exit(f"unknown platform {args[0]!r}. known: {', '.join(SAMPLES)}")

    if len(args) >= 2:
        targets = {args[0]: args[1:]}
    elif len(args) == 1:
        targets = {args[0]: SAMPLES[args[0]]}
    else:
        targets = SAMPLES

    print("live source check — no Mongo, no bot, no writes")
    for platform, boards in targets.items():
        run(platform, boards)
    print("\nverdicts: OK=deliverable · NO-DATE=corpus only · NO-INDIA=alive, no India tech "
          "· EMPTY=no postings · DEAD=health failure\n")


if __name__ == "__main__":
    main()
