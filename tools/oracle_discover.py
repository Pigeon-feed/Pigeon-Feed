"""Find Oracle Recruiting Cloud tenants and seed them into the durable Mongo catalog.

WHY ORC NEEDS ITS OWN TOOL
`tools/ats_prober.py` probes a SLUG against a fixed vendor host. ORC has neither half of that:
the host encodes the customer's pod and region (`eeho.fa.us2.oraclecloud.com`,
`fa-ewjt-saasfaprod1.fa.ocs.oraclecloud.com`) and the board is addressed by a (host, site
number) PAIR. There is no slug to interpolate, and the pod code is not derivable from a company
name -- so the prober's whole shape does not apply.

Brute force is out for the same reason Workday is excluded from the default sweep: a pod is a
4-character code, so guessing them is ~457k hosts per region before any site probing.

SO THE PIPELINE IS: harvest hosts -> ask each host for its own sites -> validate -> upsert.

  1. HOSTS come from the Wayback CDX index, queried per host family with `matchType=domain`.
     A domain-wide query for `oraclecloud.com` filtered by path times out (504); the narrower
     per-family queries return promptly.
  2. SITES are not guessed. ORC publishes `recruitingCESites`, which lists every career site a
     tenant runs with its `SiteNumber` and `StatusCode` -- so unlike the Workday prober, which
     sweeps a hand-written list of plausible site names, this asks and is told.
  3. ONE BOARD PER HOST. Measured 2026-09-04: three sites on one tenant returned byte-identical
     requisition ids, and every site on a host reports the same `TotalJobsCount`. The site
     controls branding, not which reqs exist. Seeding several sites per host would fetch the
     same jobs repeatedly and write the same `_id`s from different URLs.
  4. VALIDATION FAILS CLOSED, like every predicate in ats_prober.py. A tenant needs an
     `ORA_ACTIVE` site AND a requisition list that parses AND a non-zero total. Most sites on a
     tenant are decommissioned -- their names say so ("FOR REFERENCE ONLY - REPLACED BY",
     "Backup", "Baseline DO NOT UPDATE") -- and they still answer the jobs API perfectly well,
     so only `StatusCode` separates them.

USAGE (dry run is the default; nothing is written without --execute)
    python tools/oracle_discover.py --target prod
    python tools/oracle_discover.py --target prod --execute
    python tools/oracle_discover.py --hosts hosts.txt --execute     # skip the CDX harvest
    python tools/oracle_discover.py --limit 200                     # cap the candidate hosts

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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

CDX = "https://web.archive.org/cdx/search/cdx"
UA = "Mozilla/5.0 (compatible; pigeon-discovery/1.0; +job-board-catalog)"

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
                        "verdict TEXT, checked_at INTEGER, india INTEGER DEFAULT 0)")
        self.cx.execute("CREATE TABLE IF NOT EXISTS harvest ("
                        "family TEXT, page INTEGER, n INTEGER, PRIMARY KEY (family, page))")
        self.cx.commit()

    def seen(self):
        return {r[0] for r in self.cx.execute("SELECT host FROM hosts")}

    def record(self, host, site, total, verdict, india=0):
        self.cx.execute("INSERT OR REPLACE INTO hosts VALUES (?,?,?,?,?,?)",
                        (host, site, total, verdict, int(time.time()), india))
        self.cx.commit()

    def boards(self):
        return list(self.cx.execute(
            "SELECT host, site, total, india FROM hosts WHERE verdict='board' "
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


def harvest_hosts(store, families, max_pages=3, delay=1.0, verbose=True):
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
def check_host(host):
    """(verdict, site, total, india). Fails closed: anything ambiguous is not a board.

    verdict is one of:
      board       an ORA_ACTIVE site whose requisition list parses with a non-zero total
      no_site     reachable, but publishes no active career site
      empty       an active site that currently advertises zero postings
      unreadable  the sites API or the jobs API could not be read

    `india` is measured, not assumed. The registry seeds a board with `has_india=1` onto the
    aggressive `new` tier and a board without it straight onto the 7-day dormant cadence (see
    registry/boards.py::_mongo_to_row), so claiming India for every board would put a catalog
    full of US-only universities and school districts -- which is most of what the CDX harvest
    turns up -- on the fast queue forever.
    """
    from src.sources import oracle
    try:
        site = oracle.active_site(host)
    except Exception:
        return "unreadable", None, None, 0
    if not site:
        return "no_site", None, None, 0
    try:
        ok, total = oracle.probe(host, site)
    except Exception:
        return "unreadable", site, None, 0
    if not ok:
        return "unreadable", site, None, 0
    if not total:
        # Same deliberate trade-off as the SmartRecruiters and Workable predicates: a real
        # board with zero open roles today is rejected, because we cannot prove it is one.
        return "empty", site, 0, 0

    india = 0
    try:
        loc = oracle.resolve_location_id(host, site, "India")
        if loc:
            _ok, india_total = oracle.probe(host, site, loc)
            india = int(india_total or 0)
    except Exception:
        india = 0                    # unknown -> seed as dormant, never as fast
    return "board", site, int(total), india


def validate(store, hosts, delay=0.3, verbose=True):
    done = store.seen()
    todo = [h for h in hosts if h not in done]
    if verbose:
        print(f"[probe] {len(hosts)} candidates, {len(done)} already checked, "
              f"{len(todo)} to probe")
    for i, host in enumerate(todo, 1):
        verdict, site, total, india = check_host(host)
        store.record(host, site, total, verdict, india)
        if verbose and (verdict == "board" or i % 25 == 0):
            mark = "BOARD" if verdict == "board" else verdict
            print(f"  [{i}/{len(todo)}] {host:52} {mark:10} site={site} "
                  f"total={total} india={india}")
        time.sleep(delay)


# --------------------------------------------------------------- stage 4: upsert
def upsert(boards, execute, target, db_name):
    """Write validated boards into the durable Mongo catalog (`oracle_boards`)."""
    if not execute:
        print(f"\n(dry-run: {len(boards)} board(s) would be upserted — pass --execute)")
        return 0
    _load_repo_env()
    os.environ.setdefault("DEVELOPMENT_MODE", "1" if target == "dev" else "0")
    from src.database.db import Database

    col = Database().db["oracle_boards"]
    n = 0
    for host, site, total, india in boards:
        # `_id` mirrors the registry's board id so the Mongo catalog and the SQLite polling
        # engine agree on identity (see registry/boards.py::_mongo_to_row).
        col.update_one(
            {"_id": f"{host}/{site}"},
            {"$set": {"host": host, "site": site, "total_count": int(total or 0),
                      "india_count": int(india or 0), "has_india": bool(india),
                      "is_active": True, "source": "oracle_discover"},
             "$setOnInsert": {"added_at": time.time()}},
            upsert=True)
        n += 1
    print(f"\nupserted {n} board(s) into {db_name}.oracle_boards")
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hosts", help="file with one candidate host per line (skips the CDX harvest)")
    ap.add_argument("--families", default="all",
                    help=f"comma list or 'all' ({','.join(HOST_FAMILIES)})")
    ap.add_argument("--max-pages", type=int, default=3, help="CDX pages per family")
    ap.add_argument("--limit", type=int, default=0, help="cap candidate hosts")
    ap.add_argument("--delay", type=float, default=0.3, help="per-probe delay (politeness)")
    ap.add_argument("--checkpoint", default="data/oracle_discover.db")
    ap.add_argument("--target", choices=["dev", "prod"], default="dev")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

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
        hosts = harvest_hosts(store, fams, max_pages=args.max_pages)
        print(f"[hosts] {len(hosts)} candidates from CDX")

    if args.limit:
        hosts = hosts[:args.limit]

    validate(store, hosts, delay=args.delay)

    print("\nverdicts:", store.counts())
    boards = store.boards()
    print(f"boards found: {len(boards)}")
    with_india = sum(1 for b in boards if b[3])
    print(f"  of which advertise India postings: {with_india}")
    for host, site, total, india in boards[:20]:
        print(f"   {host:52} {site:10} total={total:<7} india={india}")
    if len(boards) > 20:
        print(f"   ... and {len(boards) - 20} more")

    upsert(boards, args.execute, args.target, args.db_name)


if __name__ == "__main__":
    main()
