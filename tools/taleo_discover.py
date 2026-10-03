"""Find Oracle Taleo Enterprise career sections and seed them into the durable Mongo catalog.

WHY TALEO NEEDS ITS OWN TOOL
A Taleo board is a (zone, career section) pair: `https://{zone}.taleo.net/careersection/
{section}/jobsearch.ftl`. Neither half can be guessed. A zone is an assigned code (`cu`, not
`colorado`; 2 of 69 guessed company names were zones), and the section name is the customer's
own (`1`, `2`, `ext`, `ex` were all seen). `tools/ats_prober.py` probes one guessed slug
against a fixed host, so it does not fit.

So the pipeline is: harvest pairs -> ask each section about itself -> validate -> upsert.

  1. PAIRS come from the Wayback CDX index of `taleo.net`. A captured URL names both the zone
     and the section. The index has about 1,090 pages; every page is checkpointed.
  2. A SECTION IS PUBLIC only if its page states a `portal` code and the jobs API answers
     with rows. A zone has several sections and most are not public job searches.
  3. ONE BOARD PER ZONE: the public section with the most postings. Two public sections of one
     zone can list the same requisitions under different URLs.
  4. INDIA IS READ FROM THE ZONE'S OWN FACET. The location facet names "India" with a count
     when India is among the 20 largest countries of the zone. That count is `india_count`.
     No such value means `has_india` is false, and the board starts on the dormant cadence.
  5. VALIDATION FAILS CLOSED, like every predicate in ats_prober.py.

USAGE (dry run is the default; nothing is written without --execute)
    python tools/taleo_discover.py --max-pages 40          # a sample of the index
    python tools/taleo_discover.py --target prod --execute
    python tools/taleo_discover.py --pairs pairs.txt       # one `zone/section` per line

`company_name` is written only when a board is first inserted, so a name corrected by hand in
the catalog survives a re-run. Read the dry-run list first: most section pages are titled
"Job Search", and the name then falls back to the zone code ("worleyparsons").

Resumable: index pages and section verdicts are checkpointed to SQLite.
"""
import argparse
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

CDX = "https://web.archive.org/cdx/search/cdx"
UA = "Mozilla/5.0 (compatible; pigeon-discovery/1.0; +job-board-catalog)"
# `tbe.taleo.net` is Taleo Business Edition, a different product: a host with two labels in
# front of taleo.net never matches this pattern.
_PAIR = re.compile(r"https?://([a-z0-9][a-z0-9-]{0,62})\.taleo\.net(?::\d+)?/careersection/"
                   r"([A-Za-z0-9_.\-]{1,40})/[A-Za-z]+\.ftl", re.I)
_NOT_SECTIONS = {"rest", "theme", "css", "js", "images", "careersection"}
_NOT_ZONES = {"www", "tbe", "login", "api"}


def _load_repo_env():
    """Best-effort load of feed/.env so the tool works without manual exports."""
    path = os.path.join(os.path.dirname(HERE), ".env")
    if not os.path.exists(path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(path)
    except Exception:
        pass


# --------------------------------------------------------------- checkpoint
class Store:
    """Index pages already read, pairs found, and the verdict of each pair."""

    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.cx = sqlite3.connect(path)
        self.cx.execute("CREATE TABLE IF NOT EXISTS pages (page INTEGER PRIMARY KEY, n INTEGER)")
        self.cx.execute("CREATE TABLE IF NOT EXISTS pairs (slug TEXT PRIMARY KEY, verdict TEXT, "
                        "total INTEGER, india INTEGER DEFAULT 0, name TEXT, checked_at INTEGER)")
        self.cx.commit()

    def pages_done(self):
        return {r[0] for r in self.cx.execute("SELECT page FROM pages")}

    def add_page(self, page, slugs):
        self.cx.executemany("INSERT OR IGNORE INTO pairs(slug) VALUES (?)", [(s,) for s in slugs])
        self.cx.execute("INSERT OR REPLACE INTO pages VALUES (?,?)", (page, len(slugs)))
        self.cx.commit()

    def add_pairs(self, slugs):
        self.cx.executemany("INSERT OR IGNORE INTO pairs(slug) VALUES (?)", [(s,) for s in slugs])
        self.cx.commit()

    def unchecked(self):
        return [r[0] for r in self.cx.execute(
            "SELECT slug FROM pairs WHERE verdict IS NULL ORDER BY slug")]

    def record(self, slug, verdict, total, india, name):
        self.cx.execute("UPDATE pairs SET verdict=?, total=?, india=?, name=?, checked_at=? "
                        "WHERE slug=?", (verdict, total, india, name, int(time.time()), slug))
        self.cx.commit()

    def boards(self):
        """One board per zone: its public section with the most postings."""
        best = {}
        for slug, total, india, name in self.cx.execute(
                "SELECT slug, total, india, name FROM pairs WHERE verdict='board'"):
            zone = slug.split("/", 1)[0]
            if zone not in best or (total or 0) > (best[zone][1] or 0):
                best[zone] = (slug, total, india, name)
        return sorted(best.values(), key=lambda b: (-(b[2] or 0), b[0]))

    def counts(self):
        return dict(self.cx.execute(
            "SELECT COALESCE(verdict,'unchecked'), COUNT(*) FROM pairs GROUP BY 1"))


# --------------------------------------------------------------- stage 1: pairs
def pairs_in(text):
    """Every `zone/section` named by the captured URLs in one index page."""
    found = set()
    for zone, section in _PAIR.findall(text or ""):
        zone, section = zone.lower(), urllib.parse.unquote(section)
        if zone not in _NOT_ZONES and section.lower() not in _NOT_SECTIONS:
            found.add(f"{zone}/{section}")
    return found


def _cdx(params, timeout=180, retries=3):
    url = f"{CDX}?{urllib.parse.urlencode(params)}"
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as error:               # archive.org throttles; back off
            last = error
            time.sleep(8 * (attempt + 1))
    raise RuntimeError(f"CDX failed after {retries} tries: {last!r}")


def harvest(store, max_pages=0, delay=1.0, verbose=True):
    """Read index pages not read yet. `max_pages` reads that many, spread over the index."""
    total = _cdx({"url": "taleo.net", "matchType": "domain", "showNumPages": "true"},
                 timeout=120).strip()
    total = int(total) if total.isdigit() else 0
    done = store.pages_done()
    step = max(1, total // max_pages) if max_pages else 1
    todo = [page for page in range(0, total, step) if page not in done]
    if verbose:
        print(f"[cdx] {total} index pages, {len(done)} done, reading {len(todo)}")
    for count, page in enumerate(todo, 1):
        try:
            text = _cdx({"url": "taleo.net", "matchType": "domain", "output": "text",
                         "fl": "original", "collapse": "urlkey", "filter": "statuscode:200",
                         "page": str(page)})
        except Exception as error:
            print(f"[cdx] page {page} failed: {str(error)[:80]}")
            continue
        found = pairs_in(text)
        store.add_page(page, found)
        if verbose and (found or count % 20 == 0):
            print(f"[cdx] page {page}: {len(found)} pair(s)", flush=True)
        time.sleep(delay)


# --------------------------------------------------------------- stage 2+3: validate
def check_pair(slug):
    """(verdict, total, india, name). Fails closed: anything ambiguous is not a board.

    verdict is one of:
      board       a portal code, a row list that parses and a non-zero total
      no_portal   the section page states no portal code (not a public job search)
      empty       a public section that lists zero postings today
      unreadable  the section page or the jobs API could not be read
    """
    from src.sources import ats
    site, failure = ats._taleo_site(slug)
    if site is None:
        return ("no_portal" if failure == "configuration" else "unreadable"), None, 0, None
    zone, _, _section = slug.partition("/")
    name = site["company"] or zone.replace("-", " ").title()
    data, outcome, _kind, _retry = ats._post_json_typed(
        f"https://{zone}.taleo.net/careersection/rest/jobboard/searchjobs"
        f"?lang=en&portal={site['portal']}", ats._taleo_body(1), headers=ats._TALEO_HEADERS,
        timeout=30)
    if outcome != "changed" or not isinstance(data, dict) or not isinstance(
            data.get("requisitionList"), list):
        return "unreadable", None, 0, name
    paging = data.get("pagingData") if isinstance(data.get("pagingData"), dict) else {}
    total = int(paging.get("totalCount") or 0)
    if not total or not data["requisitionList"]:
        # Same deliberate trade-off as the other predicates: a real section with zero open
        # roles today is rejected, because we cannot prove it is one.
        return "empty", 0, 0, name
    return "board", total, india_count(data), name


def india_count(data):
    """The count the zone's own location facet gives for India. 0 when it names no India."""
    for facet in data.get("facetResults") or []:
        if not isinstance(facet, dict) or facet.get("id") != "LOCATION":
            continue
        for value in facet.get("facetValueResults") or []:
            if isinstance(value, dict) and str(value.get("text") or "").strip().lower() == "india":
                try:
                    return int(str(value.get("quantity") or "0").replace(",", ""))
                except ValueError:
                    return 0
    return 0


def validate(store, delay=0.3, verbose=True):
    todo = store.unchecked()
    if verbose:
        print(f"[probe] {len(todo)} section(s) to probe")
    for count, slug in enumerate(todo, 1):
        try:
            verdict, total, india, name = check_pair(slug)
        except Exception:
            verdict, total, india, name = "unreadable", None, 0, None
        store.record(slug, verdict, total, india, name)
        if verbose and (verdict == "board" or count % 25 == 0):
            print(f"  [{count}/{len(todo)}] {slug:44} {verdict:10} total={total} "
                  f"india={india} name={name!r}", flush=True)
        time.sleep(delay)


# --------------------------------------------------------------- stage 4: upsert
def catalog_updates(boards, now):
    """(filter, update) per board, in the shape tools/ats_prober.py writes for every other ATS."""
    updates = []
    for slug, total, india, name in boards:
        zone, _, section = slug.partition("/")
        updates.append((
            {"_id": f"tl:{slug}"},
            {"$set": {"ats": "tl", "slug": slug,
                      "board_url": (f"https://{zone}.taleo.net/careersection/"
                                    f"{urllib.parse.quote(section, safe='')}/jobsearch.ftl"),
                      "total_count": int(total or 0), "india_count": int(india or 0),
                      "has_india": bool(india), "source": "taleo_discover", "updated_at": now},
             # Insert-only, so a name or a switch corrected by hand survives a re-run.
             "$setOnInsert": {"company_name": name or zone, "is_active": True,
                              "added_at": now}}))
    return updates


def upsert(db, boards):
    """Write validated boards into the durable Mongo catalog (`ats_boards`)."""
    now = datetime.now(timezone.utc)
    new = existing = 0
    for query, update in catalog_updates(boards, now):
        result = db["ats_boards"].update_one(query, update, upsert=True)
        new += 1 if result.upserted_id is not None else 0
        existing += result.matched_count
    if new or existing:
        # The registry reconcile reads this version to notice a changed catalog.
        db["registry_meta"].update_one({"_id": "ats_boards_version"},
            {"$set": {"version": int(time.time()), "updated_at": now}}, upsert=True)
    return {"upserted_new": new, "matched_existing": existing, "total": new + existing}


def main():
    _load_repo_env()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pairs", help="file with one zone/section per line (skips the harvest)")
    ap.add_argument("--max-pages", type=int, default=0,
                    help="read this many index pages, spread over the index (0 = all)")
    ap.add_argument("--delay", type=float, default=0.3, help="per-probe delay (politeness)")
    ap.add_argument("--checkpoint", default="data/taleo_discover.db")
    ap.add_argument("--target", choices=["dev", "prod"])
    ap.add_argument("--mongo-uri")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    uri = args.mongo_uri
    if args.execute and not uri:
        if not args.target:
            sys.exit("ERROR: --target dev|prod required (or an explicit --mongo-uri).")
        uri = os.getenv("MONGO_URI_DEV") if args.target == "dev" else os.getenv("MONGO_URI")
        if not uri:
            sys.exit(f"ERROR: env var for --target {args.target} not set.")
        print(f"[taleo] target = {args.target.upper()}")

    store = Store(args.checkpoint)
    if args.pairs:
        with open(args.pairs, encoding="utf-8") as fh:
            store.add_pairs(sorted({line.strip() for line in fh if "/" in line}))
    else:
        harvest(store, max_pages=args.max_pages)
    validate(store, delay=args.delay)

    print("\nverdicts:", store.counts())
    boards = store.boards()
    print(f"boards found (one per zone): {len(boards)}")
    print(f"  of which list India postings: {sum(1 for b in boards if b[2])}")
    for slug, total, india, name in boards[:60]:
        print(f"   {slug:44} total={total!s:<7} india={india!s:<6} name={name!r}")
    if len(boards) > 60:
        print(f"   ... and {len(boards) - 60} more")

    if not args.execute:
        print(f"\n(dry-run: {len(boards)} board(s) would be upserted — pass --execute)")
        return
    from pymongo import MongoClient
    result = upsert(MongoClient(uri)[args.db_name], boards)
    print(f"\nupserted into {args.db_name}.ats_boards: {result}")


if __name__ == "__main__":
    main()
