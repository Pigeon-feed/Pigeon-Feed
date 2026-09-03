"""Common Crawl (via DuckDB) board discovery for the India-native ATS platforms.

This is the SecurityTrails fallback (ST has no free tier anymore). It queries Common Crawl's
public columnar URL index directly from S3 with DuckDB -- no AWS account, no download of the
300 GB index: DuckDB reads only the Parquet byte-ranges that match, using the index's SURT sort
so `url_host_registered_domain = 'keka.com'` prunes to a handful of row-groups.

RUN IT IN GOOGLE COLAB (datacenter bandwidth to S3 >> a home laptop; the work is network-bound,
not CPU-bound). In a Colab cell:

    !pip install -q duckdb pymongo
    # upload this file (or paste it), then:
    import cc_duckdb_import as cc
    cc.run(crawl="CC-MAIN-2026-XX",                 # <- a RECENT crawl id (see note below)
           mongo_uri="mongodb+srv://...",           # your Atlas URI (Colab can reach it)
           execute=False)                           # False = preview; True = upsert Mongo

Find the latest crawl id at https://commoncrawl.org/get-started (or
https://index.commoncrawl.org/collinfo.json) -- they look like CC-MAIN-2026-13.

COVERAGE CAVEAT: Common Crawl is a web CRAWL, not passive DNS -- it finds tenants whose careers
pages CC actually crawled. That's broader than HTTP Archive (CC crawls far more of the web) but
LESS complete than passive DNS. Expect partial coverage of the low-traffic long tail; top up the
rest later via aggregator-outbound-link harvesting. Wildcards don't matter here (CC indexes real
URLs, not certs), so unlike Certificate Transparency this actually works.

The rest (slug extraction, infra filtering, catalog upsert + version stamp) is identical to the
BigQuery/SecurityTrails path, so the server's registry reconcile syncs the results the same way.
"""
import argparse
import gzip
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Load feed/.env so a bare `python tools/cc_duckdb_import.py` finds MONGO_URI / MONGO_URI_DEV
# without the caller exporting anything. Best-effort: absent dotenv or .env is not an error.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
except Exception:
    pass

# CC-MAIN-2026-25 was fully imported on 2026-07-28 (9,033 boards). Re-scanning it costs ~1-2 h
# for zero new boards, so the default run starts at the NEXT-newest crawl. Override with --crawls.
ALREADY_IMPORTED = {"CC-MAIN-2026-25"}
DEFAULT_CRAWL_COUNT = 3

# mode="host": tenant lives in the SUBDOMAIN  ({slug}.keka.com)      -> match url_host_name suffix
# mode="path": tenant lives in the FIRST PATH SEGMENT                -> split_part(url_path,'/',2)
#
# Path mode was missing entirely until 2026-07-28, which is why SIX of our eleven board kinds
# returned nothing from Common Crawl. Measured on CC-MAIN-2026-25 after adding it:
#   gh 2,847 | as 2,600 | wk 2,831 | sr 755 | lv 0 | zp 0  = 9,033 clean slugs (catalog was 4,838).
# lv is 0 BY DESIGN: jobs.lever.co/robots.txt has `User-agent: CCBot / Disallow: /`, so Common
# Crawl holds no Lever URLs at all. Lever must come from the prober, never from here.
# zp is ~0 because Zappyhire is genuinely near-absent from CC (1 raw slug, filtered as infra) --
# adding path mode does NOT recover it, despite what an earlier revision of the docs claimed.
PLATFORMS = {
    # --- India-native, subdomain-per-tenant ---
    "zr": {"mode": "host", "base": "zohorecruit.com",
           "board_url": "https://{slug}.zohorecruit.com/jobs/Careers"},
    "ke": {"mode": "host", "base": "keka.com",
           "board_url": "https://{slug}.keka.com/careers/"},
    "gt": {"mode": "host", "base": "greythr.com",
           "board_url": "https://{slug}.greythr.com/hire/jobs"},
    "bz": {"mode": "host", "base": "breezy.hr",
           "board_url": "https://{slug}.breezy.hr"},
    # --- global platforms, tenant in the path ---
    "gh": {"mode": "path",
           "hosts": ["job-boards.greenhouse.io", "boards.greenhouse.io"],
           "board_url": "https://boards.greenhouse.io/{slug}"},
    "lv": {"mode": "path", "hosts": ["jobs.lever.co"],          # always 0 -- CCBot is blocked
           "board_url": "https://jobs.lever.co/{slug}"},
    "as": {"mode": "path", "hosts": ["jobs.ashbyhq.com"],
           "board_url": "https://jobs.ashbyhq.com/{slug}"},
    "sr": {"mode": "path",
           "hosts": ["jobs.smartrecruiters.com", "careers.smartrecruiters.com"],
           "board_url": "https://careers.smartrecruiters.com/{slug}"},
    "wk": {"mode": "path", "hosts": ["apply.workable.com"],
           "board_url": "https://apply.workable.com/{slug}"},
    "zp": {"mode": "path", "hosts": ["recruitcareers.zappyhire.com"],
           "board_url": "https://recruitcareers.zappyhire.com/{slug}"},
    # --- added 2026-08-29 ---
    # iCIMS is subdomain-per-tenant, and the subdomain is usually prefixed
    # (`careers-acme`, `jobs-acme`), which the _INFRA filter below leaves alone because it
    # only drops BARE infra labels.
    "ic": {"mode": "host", "base": "icims.com",
           "board_url": "https://{slug}.icims.com/jobs/search"},
    # Trakstar Hire. BOTH hosts matter: `recruiterbox.com` is the older name and is what a
    # crawl from before the rename holds, while the 301 target is the canonical host today.
    # Same tenant slug on both, so they collapse to one board id.
    # `base` lists the SUFFIXES a slug sits in front of; `domains` lists the REGISTERED
    # domains to query CC with, which is a different thing whenever the board host has an
    # extra label. `acme.hire.trakstar.com` has registered domain `trakstar.com`, so querying
    # for "hire.trakstar.com" would match nothing at all.
    "tk": {"mode": "host", "base": ["recruiterbox.com", "hire.trakstar.com"],
           "domains": ["recruiterbox.com", "trakstar.com"],
           "board_url": "https://{slug}.hire.trakstar.com"},
    # NOTE: SuccessFactors is deliberately ABSENT. A CSB career site is hosted on the
    # CUSTOMER's own domain (jobs.sap.com), so there is no vendor host to enumerate tenants
    # from -- nothing to slice a slug out of. SF candidates come from probing company domains
    # (tools/company_candidates.py) with the `sf` predicate in ats_prober.py instead.
}
_INFRA = {
    "www", "app", "apps", "api", "apis", "admin", "portal", "my", "account", "accounts",
    "dashboard", "login", "auth", "sso", "id", "mail", "email", "smtp", "imap", "webmail",
    "mx", "ns", "ns1", "ns2", "dns", "vpn", "cdn", "static", "assets", "img", "images", "media",
    "files", "download", "downloads", "docs", "doc", "help", "support", "status", "blog", "news",
    "careers", "career", "jobs", "job", "dev", "test", "testing", "qa", "staging", "stage",
    "demo", "sandbox", "uat", "preprod", "beta", "alpha", "internal", "corp", "office", "git",
    "gitlab", "jenkins", "ci", "grafana", "metrics", "monitor", "kibana", "elastic", "redis",
    "db", "database", "cache", "proxy", "gateway", "lb", "autodiscover", "cpanel", "whm",
    "webdisk", "ftp", "sftp", "ssh", "relay", "go", "w1", "w2", "w3", "explore", "academy",
    "university", "community", "developers", "wiki", "hr", "signup", "signin", "trial", "book",
    "get", "start", "getstarted", "pricing", "product", "products", "partners", "partner",
}
# path mode picks up route segments a subdomain scan never sees, so it needs these too
_INFRA_PATH = {
    "embed", "v1", "v0", "job_board", "job-boards", "boards", "posting-api", "widget",
    "accounts", "companies", "company", "search", "public", "index.html", "privacy", "terms",
    "about", "en", "en-us", "css", "js", "fonts", "favicon.ico", "robots.txt", "sitemap.xml",
}
_INFRA_ALL = _INFRA | _INFRA_PATH
_BAD_SUFFIX = (".xml", ".json", ".txt", ".ico", ".png", ".jpg", ".css", ".js")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


def _query_domains(cfg):
    """Registered domains to hand DuckDB. Defaults to the bases; see the `tk` entry for why
    they are not always the same list."""
    d = cfg.get("domains")
    if not d:
        return _bases(cfg)
    return [d] if isinstance(d, str) else list(d)


def _bases(cfg):
    """`base` may be ONE domain or several. Trakstar Hire is the reason: the same tenant slug
    is served from `{slug}.recruiterbox.com` (pre-rename, which is what an older crawl holds)
    and `{slug}.hire.trakstar.com` (today). They must map to ONE code -- a second dict key
    would mint an `ats` code with no fetcher behind it, i.e. phantom boards."""
    b = cfg["base"]
    return [b] if isinstance(b, str) else list(b)


def extract_slug(host, cfg):
    base = next((b for b in _bases(cfg) if host.endswith("." + b)), None)
    if base is None:
        return None
    prefix = host[: -(len(base) + 1)]
    backend = cfg.get("backend")
    if backend:
        if not prefix.endswith("." + backend):
            return None
        prefix = prefix[: -(len(backend) + 1)]
    if "." in prefix or "*" in prefix or prefix in _INFRA or not _SLUG_RE.match(prefix):
        return None
    return prefix


def _connect_duckdb():
    import duckdb
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")   # we read via https:// -> anonymous, no S3 LIST
    # Remote parquet reads are flaky over a long union; retry rather than abort. The progress bar
    # is off because it emits thousands of \r frames that drown the real log in a Colab cell.
    for pragma in ("SET enable_progress_bar=false;", "SET http_retries=10;",
                   "SET http_retry_backoff=4;", "SET http_timeout=300000;",
                   "SET http_keep_alive=true;"):
        try:
            con.execute(pragma)
        except Exception:
            pass                                   # older duckdb builds lack some of these
    return con


def list_crawls(n=12):
    """The n most recent REAL crawl ids, newest first.

    Crawl ids are CC-MAIN-YYYY-WW where WW is an ISO week, and the spacing is NOT uniform
    (…2026-25, 2026-21, 2026-17, 2026-12, 2026-08, 2026-04…). Guessing them by subtracting 4
    produces ids that 404. Always take them from here.
    """
    import json
    with urllib.request.urlopen("https://index.commoncrawl.org/collinfo.json", timeout=60) as r:
        return [c["id"] for c in json.load(r)[:n]]


def cc_index_files(crawl, subset="warc", retries=4):
    """The columnar-index parquet file URLs for a crawl, from CC's published manifest. We use the
    manifest instead of an S3 glob because the bucket FORBIDS anonymous LIST (403) -- but
    anonymous GET of each file over https://data.commoncrawl.org works fine.

    Retries because data.commoncrawl.org rate-limits heavy readers with 403/503 (observed
    2026-07-28 after ~900 index-file reads from one IP). A transient block here would otherwise
    abort a multi-hour run at the very first step. A genuine 404 (bad crawl id) still raises.
    """
    manifest = f"https://data.commoncrawl.org/crawl-data/{crawl}/cc-index-table.paths.gz"
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(manifest, headers={"User-Agent": "pigeon-discovery/1.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                paths = gzip.decompress(r.read()).decode().splitlines()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:                       # bad crawl id -- retrying will not help
                raise
            last = e
            time.sleep(min(90, 10 * (2 ** attempt)))
        except Exception as e:
            last = e
            time.sleep(min(90, 10 * (2 ** attempt)))
    else:
        raise RuntimeError(f"manifest fetch failed for {crawl}: {type(last).__name__}: {last}")
    base = "https://data.commoncrawl.org/"
    files = [base + p.strip() for p in paths
             if p.strip().endswith(".parquet") and f"subset={subset}" in p]
    if not files:
        raise RuntimeError(f"no index files in manifest for {crawl} (bad crawl id? check collinfo.json)")
    return files


_SLUG_PATH_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")   # path slugs may carry . and _


def query_cc(base_domain, files, con):
    """Distinct hostnames under base_domain. Reads the explicit file list (no glob -> no S3
    LIST); DuckDB prunes to the row-groups whose url_host_registered_domain covers the domain."""
    sql = ("SELECT DISTINCT url_host_name FROM read_parquet(?) "
           "WHERE url_host_registered_domain = ?")
    rows = con.execute(sql, [files, base_domain]).fetchall()
    return {r[0].strip().lower() for r in rows if r[0]}


def query_cc_paths(hosts, files, con):
    """First path segment per host -> the tenant slug for path-based platforms.

    `fetch_status = 200` drops redirects/404s the crawler recorded, which is a free liveness
    signal. Returns {slug: hits}; the caller filters infra.
    """
    sql = """
        SELECT lower(split_part(url_path, '/', 2)) AS slug, count(*) AS hits
        FROM read_parquet(?)
        WHERE url_host_name IN ({}) AND fetch_status = 200
        GROUP BY 1
    """.format(",".join("?" * len(hosts)))
    out = {}
    for slug, hits in con.execute(sql, [files] + list(hosts)).fetchall():
        if slug:
            out[slug] = out.get(slug, 0) + hits          # two statements ON PURPOSE, see note below
    return out


# NOTE for anyone editing the aggregation above: do NOT collapse it to
#   agg.setdefault(k, {})[s] = agg[k].get(s, 0) + n
# Python evaluates the RHS first, so `agg[k]` raises KeyError on a key's FIRST appearance and the
# whole batch is lost. That bug silently dropped two entire platforms during the 2026-07-28 scan.


def _scan_batched(files, con, fn, batch=10, label=""):
    """Run `fn(chunk)` over the index files in batches, isolating failures.

    Remote reads of ~300 parquet files do fail intermittently ('Failed to decompress GZIP block'),
    and one bad read must not discard an hour of scanning. Returns (merged, failed_batches).
    """
    merged, failed = {}, []
    for i in range(0, len(files), batch):
        chunk = files[i:i + batch]
        for attempt in (1, 2):
            try:
                for k, v in fn(chunk).items():
                    merged[k] = merged.get(k, 0) + v
                break
            except Exception as e:
                if attempt == 2:
                    failed.append(i)
                    print(f"  [{label}] files[{i}:{i+batch}] FAILED {type(e).__name__}: {str(e)[:70]}")
                else:
                    time.sleep(5)
    return merged, failed


def clean_slugs(raw):
    """Drop infra/asset path segments. Shared by path mode and the --slugs-json importer."""
    return {s for s in raw
            if s not in _INFRA_ALL and _SLUG_PATH_RE.match(s) and not s.endswith(_BAD_SUFFIX)}


def _boards_from_slugs(code, slugs):
    cfg = PLATFORMS[code]
    return [{"_id": f"{code}:{s}", "ats": code, "slug": s,
             "board_url": cfg["board_url"].format(slug=s)} for s in sorted(slugs)]


def discover_all(codes, files, con, batch=10):
    """Scan the index files ONCE for every requested platform, not once PER platform.

    The old per-platform loop re-read all index files 10 times. With an 8-crawl union that is
    2,400 files x 10 platforms = 24,000 file reads, which is why a Colab run could spend hours
    and still be only halfway down the platform list. Grouping by extraction mode makes it
    2 passes: one `url_host_name IN (...)` for the path platforms, one
    `url_host_registered_domain IN (...)` for the subdomain platforms.
    """
    path_codes = [c for c in codes if PLATFORMS[c]["mode"] == "path"]
    host_codes = [c for c in codes if PLATFORMS[c]["mode"] == "host"]
    out = {c: set() for c in codes}

    if path_codes:
        host_to_code = {h: c for c in path_codes for h in PLATFORMS[c]["hosts"]}
        hosts = sorted(host_to_code)
        sql = """
            SELECT url_host_name AS host, lower(split_part(url_path,'/',2)) AS slug, count(*) AS n
            FROM read_parquet(?)
            WHERE url_host_name IN ({}) AND fetch_status = 200
            GROUP BY 1,2
        """.format(",".join("?" * len(hosts)))
        print(f"[cc] path-mode pass: {len(hosts)} hosts for {','.join(path_codes)}")

        def q(chunk):
            got = {}
            for host, slug, n in con.execute(sql, [chunk] + hosts).fetchall():
                if slug:
                    got[(host, slug)] = got.get((host, slug), 0) + n
            return got

        merged, failed = _scan_batched(files, con, q, batch, "path")
        for (host, slug), _ in merged.items():
            s = clean_slugs({slug})
            if s:
                out[host_to_code[host]].update(s)
        if failed:
            print(f"[cc] path-mode: {len(failed)} batches FAILED -- rerun to fill")

    if host_codes:
        dom_to_code = {b: c for c in host_codes for b in _query_domains(PLATFORMS[c])}
        doms = sorted(dom_to_code)
        sql = ("SELECT DISTINCT url_host_registered_domain AS dom, url_host_name AS host "
               "FROM read_parquet(?) WHERE url_host_registered_domain IN ({})"
               ).format(",".join("?" * len(doms)))
        print(f"[cc] host-mode pass: {len(doms)} domains for {','.join(host_codes)}")

        def q2(chunk):
            return {(d, h): 1 for d, h in con.execute(sql, [chunk] + doms).fetchall() if h}

        merged, failed = _scan_batched(files, con, q2, batch, "host")
        for (dom, host), _ in merged.items():
            code = dom_to_code.get(dom)
            if not code:
                continue
            s = extract_slug(host.strip().lower(), PLATFORMS[code])
            if s:
                out[code].add(s)
        if failed:
            print(f"[cc] host-mode: {len(failed)} batches FAILED -- rerun to fill")

    boards = []
    for c in codes:
        print(f"[{c}] {len(out[c])} clean tenant boards")
        boards.extend(_boards_from_slugs(c, out[c]))
    return boards


def discover(code, files, con, batch=10):
    cfg = PLATFORMS[code]
    if cfg["mode"] == "host":
        print(f"[cc] {code}: scanning {len(files)} index files for {cfg['base']} ...")
        subs = query_cc(cfg["base"], files, con)
        slugs = {s for s in (extract_slug(h, cfg) for h in subs) if s}
        print(f"[{code}] {len(subs)} crawled hostnames -> {len(slugs)} clean tenant boards")
    else:
        hosts = cfg["hosts"]
        print(f"[cc] {code}: scanning {len(files)} index files for {', '.join(hosts)} ...")
        raw, failed = _scan_batched(files, con,
                                    lambda ch: query_cc_paths(hosts, ch, con), batch, code)
        slugs = clean_slugs(raw)
        note = f" ({len(failed)} batches FAILED -- rerun to fill)" if failed else ""
        print(f"[{code}] {len(raw)} raw path segments -> {len(slugs)} clean tenant boards{note}")
    return _boards_from_slugs(code, slugs)


def upsert_mongo(boards, mongo_uri, db_name):
    from pymongo import MongoClient, UpdateOne
    db = MongoClient(mongo_uri)[db_name]
    now = datetime.now(timezone.utc)
    ops = [UpdateOne(
        {"_id": b["_id"]},
        {"$set": {"ats": b["ats"], "slug": b["slug"], "board_url": b["board_url"],
                  "source": "commoncrawl", "updated_at": now},
         "$setOnInsert": {"has_india": False, "is_active": True, "added_at": now,
                          "total_count": 0, "india_count": 0}},
        upsert=True) for b in boards]
    res = db["ats_boards"].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one({"_id": "ats_boards_version"},
        {"$set": {"version": int(time.time()), "updated_at": now}}, upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count, "total": len(boards)}


def boards_from_slugs_json(path, platforms=None):
    """Build boards from an already-computed {ats_code: [slug, ...]} JSON.

    Two uses: (1) upsert a finished scan without paying for it twice, (2) hand off a Colab run's
    result to a laptop that holds the Mongo creds. Slugs are re-cleaned here, so a raw dump is fine.
    """
    import json
    data = json.load(open(path))
    codes = platforms or list(data)
    boards = []
    for code in codes:
        if code not in PLATFORMS:
            print(f"[{code}] unknown platform code -- skipped")
            continue
        slugs = clean_slugs(set(data.get(code, [])))
        boards.extend(_boards_from_slugs(code, slugs))
        print(f"[{code}] {len(data.get(code, []))} in json -> {len(slugs)} clean")
    return boards


def run(crawl, mongo_uri=None, db_name="content_pipeline", platforms=None, execute=False,
        sample=25, crawls=None, batch=10):
    """Colab-friendly entry point. Discovers boards for `platforms` (default: ALL) and, if
    execute=True, upserts them into Mongo + stamps the version.

    Pass `crawls=[...]` to UNION several monthly crawls -- each crawl samples different pages, so
    a company crawled in April but not June is otherwise lost. This is the single cheapest way to
    grow the catalog, and it is network-bound: run it in Colab, not on a laptop (a laptop sustains
    ~10-12s per index file => ~55 min PER CRAWL).
    """
    codes = platforms or list(PLATFORMS)
    con = _connect_duckdb()
    targets = crawls or ([crawl] if crawl else list_crawls(1))
    crawl_files, good, bad = {}, [], []
    for c in targets:
        try:
            f = cc_index_files(c)
        except Exception as e:
            # A mistyped/guessed crawl id 404s here. Skip it -- one bad id must not abort a
            # multi-hour union that has already resolved several valid crawls.
            bad.append(c)
            print(f"[cc] {c}: SKIPPED ({type(e).__name__}: {str(e)[:60]}). "
                  f"Valid ids: {', '.join(list_crawls(6))} ...")
            continue
        good.append(c)
        crawl_files[c] = f
        print(f"[cc] {c}: {len(f)} index files (via manifest, anonymous GET)")
    if not crawl_files:
        raise RuntimeError(f"no valid crawls resolved from {targets}; try list_crawls()")
    total_files = sum(len(f) for f in crawl_files.values())
    if len(good) > 1:
        print(f"[cc] {len(good)} crawls -> {total_files} index files, processed ONE CRAWL AT A TIME"
              + (f"  ({len(bad)} skipped: {', '.join(bad)})" if bad else ""))
    # Process CRAWL BY CRAWL and upsert after each. The union is just de-duplication, so the
    # final catalog is identical either way -- but this way a disconnect after crawl 5 keeps
    # 5 crawls' worth of boards instead of losing everything. Upsert is idempotent
    # ($setOnInsert), so re-running a crawl costs nothing but time.
    boards, seen = [], set()
    for ci, c in enumerate(good, 1):
        cfiles = crawl_files[c]
        print(f"\n[cc] === crawl {ci}/{len(good)}: {c} ({len(cfiles)} files) ===")
        try:
            found = discover_all(codes, cfiles, con, batch)
        except Exception as e:
            print(f"[cc] {c} FAILED: {type(e).__name__}: {e}")
            continue
        fresh = [b for b in found if b["_id"] not in seen]
        seen.update(b["_id"] for b in fresh)
        boards.extend(fresh)
        print(f"[cc] {c}: {len(found)} boards, {len(fresh)} new vs earlier crawls "
              f"(running total {len(boards)})")
        if execute and mongo_uri and fresh:
            print(f"[cc] {c} upsert:", upsert_mongo(fresh, mongo_uri, db_name))
    if not boards:
        print("no boards discovered.")
        return []
    by = {}
    for b in boards:
        by[b["ats"]] = by.get(b["ats"], 0) + 1
    print(f"\nTOTAL {len(boards)} boards: {by}")
    for b in boards[:sample]:
        print(f"  {b['_id']:<28} {b['board_url']}")
    if execute:
        if not mongo_uri:
            raise ValueError("mongo_uri is required when execute=True")
        # Boards were already upserted per crawl above; re-upserting the whole union here would
        # just repeat the same idempotent writes. Only stamp the version so reconcile picks up.
        print(f"\n[cc] {len(boards)} distinct boards upserted across {len(good)} crawl(s).")
        print("Done -- the server's registry reconcile syncs these on its next tick.")
    else:
        print("\n(preview only -- pass execute=True to upsert into Mongo)")
    return boards


def main():
    ap = argparse.ArgumentParser(description="Common Crawl (DuckDB) -> Mongo ats_boards")
    ap.add_argument("--crawl", help="Common Crawl id, e.g. CC-MAIN-2026-25")
    ap.add_argument("--crawls", help="comma-separated crawl ids to UNION (recommended; Colab)")
    ap.add_argument("--slugs-json", help="skip scanning; upsert an existing {ats:[slug,...]} JSON")
    ap.add_argument("--platform", choices=list(PLATFORMS) + ["all"], default="all")
    ap.add_argument("--batch", type=int, default=10, help="index files per batch (failure isolation)")
    ap.add_argument("--sample", type=int, default=25)
    ap.add_argument("--limit", type=int, default=0, help="cap boards upserted (for dev smoke tests)")
    # Bare `python tools/cc_duckdb_import.py` is the intended everyday invocation: scan the newest
    # not-yet-imported crawls and upsert them to PROD. It writes by default, so it announces the
    # target loudly before doing anything; --dry-run turns writing off.
    ap.add_argument("--execute", action="store_true", default=True,
                    help="write to Mongo (DEFAULT). Use --dry-run to preview instead.")
    ap.add_argument("--dry-run", dest="execute", action="store_false",
                    help="scan and report, write nothing")
    ap.add_argument("--target", choices=["dev", "prod"], default="prod",
                    help="dev -> MONGO_URI_DEV, prod -> MONGO_URI (default: prod)")
    ap.add_argument("--mongo-uri")
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()

    codes = list(PLATFORMS) if args.platform == "all" else [args.platform]
    uri = args.mongo_uri
    if args.execute and not uri:
        if not args.target:
            sys.exit("ERROR: --execute needs --target dev|prod (or an explicit --mongo-uri).")
        uri = os.getenv("MONGO_URI_DEV") if args.target == "dev" else os.getenv("MONGO_URI")
        if not uri:
            sys.exit(f"ERROR: env var for --target {args.target} is not set.")
        print(f"[cc] target = {args.target.upper()}")

    if args.slugs_json:
        boards = boards_from_slugs_json(args.slugs_json, codes)
        if args.limit:
            per, capped = {}, []
            for b in boards:                      # even spread across platforms, not just the first
                if per.get(b["ats"], 0) < args.limit:
                    per[b["ats"]] = per.get(b["ats"], 0) + 1
                    capped.append(b)
            boards = capped
        by = {}
        for b in boards:
            by[b["ats"]] = by.get(b["ats"], 0) + 1
        print(f"\nTOTAL {len(boards)} boards: {by}")
        for b in boards[: args.sample]:
            print(f"  {b['_id']:<28} {b['board_url']}")
        if args.execute:
            print("\nupsert:", upsert_mongo(boards, uri, args.db_name))
            print("Done -- the server's registry reconcile syncs these on its next tick.")
        else:
            print("\n(preview only -- pass --execute to upsert into Mongo)")
        return

    if args.crawls:
        crawls = [c.strip() for c in args.crawls.split(",")]
    elif args.crawl:
        crawls = None
    else:
        # No crawl specified -> newest crawls that have not already been imported.
        recent = list_crawls(DEFAULT_CRAWL_COUNT + len(ALREADY_IMPORTED))
        crawls = [c for c in recent if c not in ALREADY_IMPORTED][:DEFAULT_CRAWL_COUNT]
        print(f"[cc] no --crawl/--crawls given -> defaulting to the {len(crawls)} newest "
              f"not-yet-imported crawls: {', '.join(crawls)}")
        print(f"[cc] (skipping {', '.join(sorted(ALREADY_IMPORTED))} -- already imported)")

    banner = "WRITE to " + (args.target.upper() if not args.mongo_uri else "the given --mongo-uri")
    print(f"\n{'='*72}\n  Common Crawl -> ats_boards      MODE: "
          f"{banner if args.execute else 'DRY RUN (no writes)'}\n"
          f"  crawls: {', '.join(crawls) if crawls else args.crawl}\n"
          f"  platforms: {','.join(codes)}\n{'='*72}\n")
    run(args.crawl, mongo_uri=uri, db_name=args.db_name, platforms=codes,
        execute=args.execute, sample=args.sample, crawls=crawls, batch=args.batch)


if __name__ == "__main__":
    main()
