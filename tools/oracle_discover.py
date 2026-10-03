"""Find Oracle Recruiting Cloud tenants and seed them into the durable Mongo catalog.

WHY ORC NEEDS ITS OWN TOOL
`tools/ats_prober.py` probes a SLUG against a fixed vendor host. ORC has no vendor host: every
tenant has its own, and the host encodes the customer's pod and region
(`eeho.fa.us2.oraclecloud.com`, `fa-ewjt-saasfaprod1.fa.ocs.oraclecloud.com`). The pod code is
not derivable from a company name, and guessing it is ~457k hosts per region.

So the pipeline is: harvest hosts -> ask each host about itself -> validate -> upsert.

  1. HOSTS come from the Wayback CDX index, queried per host family with `matchType=domain`.
     A domain-wide query for `oraclecloud.com` filtered by path times out (504); the narrower
     per-family queries return promptly.
  2. ONE BOARD PER HOST. The requisitions API ignores the site number (measured 2026-10-02: no
     site, a retired site and a site that does not exist return the same rows), so the board is
     `oc:{host}` in the normal ATS catalog and the feed reads it with `fetch_oracle`.
  3. A LIVE CAREER SITE IS STILL REQUIRED. ORC publishes `recruitingCESites`, which lists every
     career site of a tenant with its `StatusCode`. A tenant with no `ORA_ACTIVE` site has no
     public job page to send a candidate to, so it is not a board. The active site also
     supplies the only name the API has for the employer.
  4. VALIDATION FAILS CLOSED, like every predicate in ats_prober.py: an active site AND a
     requisition list that parses AND a non-zero total.

USAGE (dry run is the default; nothing is written without --execute)
    python tools/oracle_discover.py
    python tools/oracle_discover.py --target prod --execute
    python tools/oracle_discover.py --hosts hosts.txt --target prod --execute   # skip the harvest
    python tools/oracle_discover.py --limit 200                                 # cap the hosts

`company_name` is written only when a board is first inserted, so a name corrected by hand in
the catalog survives a re-run. Read the dry-run list before `--execute`: the name is the site
name a tenant administrator typed ("JPMC Candidate Experience page"), cleaned by a small rule.

Resumable: every host verdict is checkpointed to SQLite, so a killed run resumes without
re-probing. Safe to stop and restart.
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
_SITES_API = "/hcmRestApi/resources/latest/recruitingCESites"

# ORC host families. A tenant sits under exactly one of these, and the CDX index is queried
# per family because a single domain-wide query over oraclecloud.com times out.
#   {pod}.fa.{region}.oraclecloud.com   -- the classic Fusion pods
#   {pod}.fa.oraclecloud.com            -- region-less, seen on at least one large tenant
#   fa-{pod}-saasfaprod1.fa.ocs.oraclecloud.com -- the newer OCI-hosted shape
HOST_FAMILIES = [
    "fa.oraclecloud.com",
    "fa.ocs.oraclecloud.com",
    "fa.us2.oraclecloud.com",
    "fa.us6.oraclecloud.com",
    "fa.us10.oraclecloud.com",
    "fa.em2.oraclecloud.com",
    "fa.em3.oraclecloud.com",
    "fa.ap1.oraclecloud.com",
    "fa.ca2.oraclecloud.com",
]

# A hostname that could serve a career site. Anything else CDX returns for these domains
# (login endpoints, static asset hosts) is filtered by the probe anyway, but skipping the
# obvious infra saves requests.
_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{2,90}\.oraclecloud\.com$")
_INFRA = ("login.", "idcs-", "objectstorage.", "console.", "auth.", "cloud.")
# Oracle's own non-production pods. They answer the jobs API perfectly and serve TEST data --
# one `-dev13-` host advertised 6,221 postings -- so nothing downstream can tell them from a
# real employer. Only the hostname can. A phantom board burns a poll slot forever.
_NONPROD = re.compile(r"(?:^|[.\-])(?:dev|test|tst|uat|stage|staging|demo|sandbox|qa|preprod|"
                      r"train|trn)(?:\d+)?(?:[.\-]|$)", re.I)
# What a tenant administrator adds around the employer name in a career-site name.
_SITE_NOISE = re.compile(
    r"[\s\-–|:]*\b(?:candidate experience|talent acquisition|external careers?|careers?|"
    r"jobs?|recruit(?:ing|ment))\b.*$", re.I)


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
    """Host-level verdicts, so a killed run resumes without re-probing."""

    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.cx = sqlite3.connect(path)
        self.cx.execute("CREATE TABLE IF NOT EXISTS hosts ("
                        "host TEXT PRIMARY KEY, site TEXT, total INTEGER, "
                        "verdict TEXT, checked_at INTEGER, india INTEGER DEFAULT 0, name TEXT)")
        try:        # a checkpoint written before the name column existed
            self.cx.execute("ALTER TABLE hosts ADD COLUMN name TEXT")
        except sqlite3.OperationalError:
            pass
        self.cx.commit()

    def seen(self):
        return {r[0] for r in self.cx.execute("SELECT host FROM hosts")}

    def record(self, host, site, total, verdict, india=0, name=None):
        self.cx.execute(
            "INSERT OR REPLACE INTO hosts(host,site,total,verdict,checked_at,india,name) "
            "VALUES (?,?,?,?,?,?,?)", (host, site, total, verdict, int(time.time()), india, name))
        self.cx.commit()

    def boards(self):
        return list(self.cx.execute(
            "SELECT host, site, total, india, name FROM hosts WHERE verdict='board' "
            "ORDER BY india DESC, host"))

    def counts(self):
        return dict(self.cx.execute("SELECT verdict, COUNT(*) FROM hosts GROUP BY verdict"))


# --------------------------------------------------------------- stage 1: hosts
def _cdx(family, page, timeout=90):
    q = urllib.parse.urlencode({"url": family, "matchType": "domain", "fl": "original",
                                "collapse": "urlkey", "filter": "statuscode:200",
                                "limit": 20000, "page": page})
    req = urllib.request.Request(f"{CDX}?{q}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def harvest_hosts(families, max_pages=3, delay=1.0, verbose=True):
    """Distinct candidate hostnames from the CDX index, per family."""
    found = set()
    for fam in families:
        for page in range(max_pages):
            try:
                text = _cdx(fam, page)
            except Exception as e:
                if verbose:
                    print(f"[cdx] {fam} page {page}: {type(e).__name__} — skipping rest")
                break
            hosts = set()
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    h = urllib.parse.urlparse(line).netloc.lower().split(":")[0]
                except Exception:
                    continue
                if not h or not _HOST_RE.match(h) or h.startswith(_INFRA):
                    continue
                if _NONPROD.search(h):
                    continue
                if h == fam or not h.endswith("." + fam):
                    continue
                hosts.add(h)
            found |= hosts
            if verbose:
                print(f"[cdx] {fam:34} page {page}: {len(hosts):5} hosts "
                      f"(running total {len(found)})")
            if not hosts:
                break
            time.sleep(delay)
    return sorted(found)


# --------------------------------------------------------------- stage 2+3: validate
def active_site(host):
    """(site number, site name) of the career site a candidate is sent to, or None.

    Most sites on a tenant are retired -- their names say so ("FOR REFERENCE ONLY - REPLACED
    BY", "Backup", "Baseline DO NOT UPDATE") -- and only `StatusCode` separates them. When a
    tenant runs several active sites the choice is stable (lowest SequenceNumber, then lowest
    site number), so a re-run does not change the stored name.
    """
    from src.sources.ats import _get_json
    data = _get_json(f"https://{host}{_SITES_API}?onlyData=true&limit=50", timeout=25)
    if not isinstance(data, dict):
        raise RuntimeError("sites API unreadable")
    live = [s for s in (data.get("items") or [])
            if isinstance(s, dict) and s.get("SiteNumber")
            and str(s.get("StatusCode") or "").upper() == "ORA_ACTIVE"]
    if not live:
        return None

    def order(site):
        try:
            sequence = float(site.get("SequenceNumber"))
        except (TypeError, ValueError):
            sequence = 1e9
        return sequence, str(site.get("SiteNumber"))

    chosen = sorted(live, key=order)[0]
    return str(chosen["SiteNumber"]), str(chosen.get("SiteName") or "").strip()


def company_name(site_name, host):
    """The employer name for the catalog: the site name without the words around it."""
    cleaned = _SITE_NOISE.sub("", site_name or "").strip(" -–|:")
    return cleaned or (site_name or "").strip() or host.split(".", 1)[0]


def _requisitions(host, scope=""):
    """(total, rows) of one small listing request, or None when the API cannot be read."""
    from src.sources.ats import _ORACLE_API, _get_json
    data = _get_json(f"https://{host}{_ORACLE_API}?onlyData=true"
                     "&expand=requisitionList.secondaryLocations"
                     f"&finder=findReqs;limit=25,offset=0,sortBy=POSTING_DATES_DESC{scope}",
                     timeout=30)
    items = data.get("items") if isinstance(data, dict) else None
    head = items[0] if items and isinstance(items[0], dict) else None
    if head is None or not isinstance(head.get("requisitionList"), list):
        return None
    total = head.get("TotalJobsCount")
    return (int(total) if isinstance(total, (int, float)) else 0), head["requisitionList"]


def india_count(host):
    """How many India postings the tenant advertises. 0 when that cannot be shown.

    `location=India` is the same scope the fetcher uses. A tenant that does not know the name
    ignores it and answers with its whole board, so the count is trusted only when every
    returned row really is in India.
    """
    from src.sources.ats import _oracle_places
    scoped = _requisitions(host, ",location=India")
    if not scoped or not scoped[1]:
        return 0
    total, rows = scoped
    in_india = all(isinstance(r, dict) and any(p.get("country_code") == "IN"
                                               for p in _oracle_places(r)) for r in rows)
    return int(total) if in_india else 0


def check_host(host):
    """(verdict, site, total, india, name). Fails closed: anything ambiguous is not a board.

    verdict is one of:
      board       an ORA_ACTIVE site and a requisition list that parses with a non-zero total
      no_site     reachable, but publishes no active career site
      empty       an active site that currently advertises zero postings
      unreadable  the sites API or the jobs API could not be read

    `india` is measured, not assumed. The registry seeds a board with `has_india=1` on the
    `new` tier and a board without it on the dormant cadence (registry/boards.py
    `_mongo_to_row`), so claiming India for every board would put a catalog full of US-only
    universities and school districts -- most of what the harvest finds -- on the fast queue.
    """
    try:
        site = active_site(host)
    except Exception:
        return "unreadable", None, None, 0, None
    if not site:
        return "no_site", None, None, 0, None
    number, name = site[0], company_name(site[1], host)
    try:
        listing = _requisitions(host)
    except Exception:
        listing = None
    if listing is None:
        return "unreadable", number, None, 0, name
    if not listing[0]:
        # Same deliberate trade-off as the SmartRecruiters and Workable predicates: a real
        # board with zero open roles today is rejected, because we cannot prove it is one.
        return "empty", number, 0, 0, name
    try:
        india = india_count(host)
    except Exception:
        india = 0                    # unknown -> seed as dormant, never as fast
    return "board", number, int(listing[0]), india, name


def validate(store, hosts, delay=0.3, verbose=True):
    done = store.seen()
    todo = [h for h in hosts if h not in done]
    if verbose:
        print(f"[probe] {len(hosts)} candidates, {len(done)} already checked, "
              f"{len(todo)} to probe")
    for i, host in enumerate(todo, 1):
        verdict, site, total, india, name = check_host(host)
        store.record(host, site, total, verdict, india, name)
        if verbose and (verdict == "board" or i % 25 == 0):
            mark = "BOARD" if verdict == "board" else verdict
            print(f"  [{i}/{len(todo)}] {host:52} {mark:10} site={site} "
                  f"total={total} india={india} name={name!r}")
        time.sleep(delay)


# --------------------------------------------------------------- stage 4: upsert
def catalog_updates(boards, now):
    """(filter, update) per board, in the shape tools/ats_prober.py writes for every other ATS."""
    return [(
        {"_id": f"oc:{host}"},
        {"$set": {"ats": "oc", "slug": host,
                  "board_url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}",
                  "total_count": int(total or 0), "india_count": int(india or 0),
                  "has_india": bool(india), "source": "oracle_discover", "updated_at": now},
         # Insert-only, so a name or a switch corrected by hand survives a re-run.
         "$setOnInsert": {"company_name": name or host.split(".", 1)[0], "is_active": True,
                          "added_at": now}},
    ) for host, site, total, india, name in boards]


def upsert(db, boards):
    """Write validated boards into the durable Mongo catalog (`ats_boards`)."""
    now = datetime.now(timezone.utc)
    new = existing = 0
    # One update per board: a run finds tens of boards, not thousands.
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
    ap.add_argument("--hosts", help="file with one candidate host per line (skips the CDX harvest)")
    ap.add_argument("--families", default="all",
                    help=f"comma list or 'all' ({','.join(HOST_FAMILIES)})")
    ap.add_argument("--max-pages", type=int, default=3, help="CDX pages per family")
    ap.add_argument("--limit", type=int, default=0, help="cap candidate hosts")
    ap.add_argument("--delay", type=float, default=0.3, help="per-probe delay (politeness)")
    ap.add_argument("--checkpoint", default="data/oracle_discover.db")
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
        print(f"[oracle] target = {args.target.upper()}")

    store = Store(args.checkpoint)

    if args.hosts:
        with open(args.hosts, encoding="utf-8") as fh:
            hosts = sorted({l.strip().lower() for l in fh if l.strip()})
        print(f"[hosts] {len(hosts)} from {args.hosts}")
    else:
        fams = (HOST_FAMILIES if args.families == "all"
                else [f.strip() for f in args.families.split(",")])
        bad = [f for f in fams if f not in HOST_FAMILIES]
        if bad:
            sys.exit(f"ERROR: unknown families {bad}")
        hosts = harvest_hosts(fams, max_pages=args.max_pages)
        print(f"[hosts] {len(hosts)} candidates from CDX")

    if args.limit:
        hosts = hosts[:args.limit]

    validate(store, hosts, delay=args.delay)

    print("\nverdicts:", store.counts())
    boards = store.boards()
    print(f"boards found: {len(boards)}")
    with_india = sum(1 for b in boards if b[3])
    print(f"  of which advertise India postings: {with_india}")
    for host, site, total, india, name in boards[:40]:
        print(f"   {host:52} {site:10} total={total:<7} india={india:<6} name={name!r}")
    if len(boards) > 40:
        print(f"   ... and {len(boards) - 40} more")

    if not args.execute:
        print(f"\n(dry-run: {len(boards)} board(s) would be upserted — pass --execute)")
        return
    from pymongo import MongoClient
    result = upsert(MongoClient(uri)[args.db_name], boards)
    print(f"\nupserted into {args.db_name}.ats_boards: {result}")


if __name__ == "__main__":
    main()
