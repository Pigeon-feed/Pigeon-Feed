"""Internet Archive (Wayback CDX) -> ATS board slugs.

WHY THIS BEATS COMMON CRAWL FOR SOME PLATFORMS
Common Crawl is one crawl per month and obeys robots.txt at crawl time. The Wayback Machine has
been archiving since 1996, ingests from many sources besides its own crawler, and does not honour
robots.txt for archival crawls. Consequence measured 2026-07-29:

    host                          CDX pages   note
    boards.greenhouse.io                286
    job-boards.greenhouse.io            153
    jobs.lever.co                       367   <-- Common Crawl has ZERO (CCBot is Disallow: /)
    jobs.ashbyhq.com                     40
    apply.workable.com                  244
    jobs.smartrecruiters.com            298
    careers.smartrecruiters.com          17
    breezy.hr        (domain mode)      178
    keka.com         (domain mode)       23
                                      -----
                                     ~1,600 pages, ~3k records each ~= 4-5M archived URLs

**Wayback finds Lever, which Common Crawl structurally cannot.** That alone justifies this tool.

THE CATCH, AND WHY THE PROBER IS MANDATORY AFTER THIS
These are HISTORICAL URLs. A slug archived in 2019 may be a company that folded, or moved ATS.
This tool therefore does NOT write boards by default -- it emits a candidate JSON for
tools/ats_prober.py to validate. Inserting unvalidated Wayback slugs would fill the catalog with
dead boards, each burning a poll slot until the registry's 8-strike rule retires it (weeks).
Validating instead costs ~1 cheap request each (~70/s measured), i.e. minutes.

    python tools/wayback_import.py --platform lv --out lever_candidates.json
    python tools/ats_prober.py --candidates lever_candidates.json --platform lv --target prod --execute

Resumable: every fetched (host, page) is checkpointed, so a killed run resumes where it stopped.
Be gentle -- archive.org is a nonprofit and the CDX endpoint is slow; default concurrency is low
on purpose.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

CDX = "http://web.archive.org/cdx/search/cdx"

# mode "path" -> slug is the first path segment of a fixed host
# mode "domain" -> slug is the subdomain label under a registered domain
# EMBED URLs carry the slug in the QUERY STRING, not the path, and they are the single densest
# source we have found. A company that iframes its board never produces a crawlable
# `boards.greenhouse.io/acme` page -- but the iframe's own URL,
# `boards.greenhouse.io/embed/job_board?for=acme`, IS archived.
#
# Measured 2026-08-01: `boards.greenhouse.io/embed/job_board*` has 23 CDX pages, and a 200-record
# sample yielded 143 distinct slugs -- ~4x the slug density of ordinary board URLs, because each
# board contributes one embed URL rather than one URL per job posting.
#
# We threw ALL of these away until now: the path extractor took the first segment, got "embed",
# and the infra filter dropped it. This is exactly the embedded-board class Common Crawl cannot
# see, so it is the highest-value thing left in Wayback.
QUERY_SLUG = {
    "gh": ("boards.greenhouse.io/embed*", re.compile(r"[?&]for=([A-Za-z0-9._-]{2,63})", re.I)),
    # HireBridge: the board is a numeric company id in the query string (`?cid=7648`), on
    # several hosts of the vendor's domain (`recruit.`, `www.`). 38 CDX pages on 2026-10-03.
    "hb": ("hirebridge.com", re.compile(r"[?&]cid=(\d{2,7})(?!\d)", re.I)),
}

PLATFORMS = {
    "gh": {"mode": "path", "hosts": ["boards.greenhouse.io", "job-boards.greenhouse.io"]},
    "lv": {"mode": "path", "hosts": ["jobs.lever.co"]},
    "as": {"mode": "path", "hosts": ["jobs.ashbyhq.com"]},
    "sr": {"mode": "path", "hosts": ["jobs.smartrecruiters.com", "careers.smartrecruiters.com"]},
    "wk": {"mode": "path", "hosts": ["apply.workable.com"]},
    "zp": {"mode": "path", "hosts": ["recruitcareers.zappyhire.com"]},
    "bz": {"mode": "domain", "domain": "breezy.hr"},
    "ke": {"mode": "domain", "domain": "keka.com"},
    "zr": {"mode": "domain", "domain": "zohorecruit.com"},
    "gt": {"mode": "domain", "domain": "greythr.com"},
    "ic": {"mode": "domain", "domain": "icims.com"},     # 1,691 CDX pages on 2026-10-03
    # Trakstar Hire was RecruiterBox; `{slug}.recruiterbox.com` still redirects to the same
    # slug. 21 CDX pages under the new name and 40 under the old one on 2026-10-03.
    "tk": {"mode": "domain", "domain": "hire.trakstar.com", "also": ["recruiterbox.com"]},
    # Only the query string names a HireBridge board, so the domain is read in query mode.
    "hb": {"mode": "domain", "domain": "hirebridge.com", "query_only": True},
}

# shared with tools/cc_duckdb_import.py -- route segments and infra subdomains are not tenants
_INFRA = {
    "www", "app", "apps", "api", "apis", "admin", "portal", "my", "account", "accounts",
    "dashboard", "login", "auth", "sso", "id", "mail", "static", "assets", "img", "images",
    "media", "files", "docs", "help", "support", "status", "blog", "news", "careers", "career",
    "jobs", "job", "dev", "test", "qa", "staging", "demo", "sandbox", "beta", "internal",
    "embed", "v1", "v0", "job_board", "job-boards", "boards", "posting-api", "widget", "search",
    "public", "privacy", "terms", "about", "en", "en-us", "css", "js", "fonts", "cdn", "cdn-cgi",
    "p", "o", "b", "u", "s", "c", "e", "index.html", "robots.txt", "sitemap.xml", "favicon.ico",
}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_BAD_SUFFIX = (".xml", ".json", ".txt", ".ico", ".png", ".jpg", ".css", ".js", ".gif", ".svg")


def _domains(cfg):
    """The domain of a `domain`-mode platform, then any former domain of the same vendor."""
    return [cfg["domain"]] + list(cfg.get("also") or [])


def clean(slug):
    s = (slug or "").strip().lower()
    if not s or s in _INFRA or not _SLUG.match(s) or s.endswith(_BAD_SUFFIX):
        return None
    return s


def _url(host_or_domain, mode, page=None, num_pages=False):
    url_q = host_or_domain if host_or_domain.endswith("*") else (
        (host_or_domain + "*") if mode == "path" else host_or_domain)
    q = {"url": url_q,
         "output": "text", "fl": "original", "collapse": "urlkey",
         "filter": "statuscode:200"}
    if mode == "domain":
        q["matchType"] = "domain"
    if num_pages:
        q = {"url": url_q, "showNumPages": "true"}
        if mode == "domain":
            q["matchType"] = "domain"
    else:
        q["page"] = str(page)
    return CDX + "?" + urllib.parse.urlencode(q)


def _get(url, timeout=180, retries=4):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pigeon-discovery/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(min(60, 5 * (2 ** attempt)))     # archive.org throttles; back off hard
    raise RuntimeError(f"CDX failed after {retries} tries: {type(last).__name__}: {last}")


def num_pages(target, mode):
    txt = _get(_url(target, mode, num_pages=True), timeout=120).strip()
    return int(txt) if txt.isdigit() else 0


def extract(code, text, query_mode=False):
    cfg, out = PLATFORMS[code], set()
    if query_mode:
        # slug lives in the query string (e.g. ...?for=acme), not the path
        _, rx = QUERY_SLUG[code]
        for line in text.splitlines():
            m = rx.search(urllib.parse.unquote(line.strip()))
            if m:
                s2 = clean(m.group(1))
                if s2:
                    out.add(s2)
        return out
    if cfg["mode"] == "path":
        pats = [re.compile(rf"^https?://{re.escape(h)}/([^/?#\s]+)", re.I) for h in cfg["hosts"]]
    else:
        pats = [re.compile(rf"^https?://([a-z0-9][a-z0-9-]{{1,62}})\.{re.escape(domain)}", re.I)
                for domain in _domains(cfg)]
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for p in pats:
            m = p.match(line)
            if m:
                s = clean(urllib.parse.unquote(m.group(1)))
                if s:
                    out.add(s)
                break
    return out


class Store:
    """Page-level checkpoint + accumulated slugs. ~1,600 slow pages: resumability is not optional."""

    def __init__(self, path):
        self.cx = sqlite3.connect(path)
        self.cx.execute("CREATE TABLE IF NOT EXISTS pages (target TEXT, page INT, n INT, "
                        "PRIMARY KEY (target, page))")
        self.cx.execute("CREATE TABLE IF NOT EXISTS slugs (ats TEXT, slug TEXT, "
                        "PRIMARY KEY (ats, slug))")
        self.cx.commit()

    def done(self, target):
        return {r[0] for r in self.cx.execute("SELECT page FROM pages WHERE target=?", (target,))}

    def add(self, code, target, page, slugs):
        self.cx.executemany("INSERT OR IGNORE INTO slugs VALUES (?,?)",
                            [(code, s) for s in slugs])
        self.cx.execute("INSERT OR REPLACE INTO pages VALUES (?,?,?)", (target, page, len(slugs)))
        self.cx.commit()

    def slugs(self, code):
        return sorted(r[0] for r in self.cx.execute("SELECT slug FROM slugs WHERE ats=?", (code,)))

    def counts(self):
        return dict(self.cx.execute("SELECT ats, COUNT(*) FROM slugs GROUP BY ats"))


def harvest(code, store, max_pages=0, delay=1.0, verbose=True):
    cfg = PLATFORMS[code]
    targets = cfg["hosts"] if cfg["mode"] == "path" else _domains(cfg)
    if code in QUERY_SLUG:
        targets = ([] if cfg.get("query_only") else targets) + [QUERY_SLUG[code][0]]
    for target in targets:
        total = num_pages(target, cfg["mode"])
        done = store.done(target)
        todo = [p for p in range(total) if p not in done]
        if max_pages:
            todo = todo[:max_pages]
        print(f"[{code}] {target}: {total} pages, {len(done)} done, fetching {len(todo)}", flush=True)
        t0 = time.time()
        for i, page in enumerate(todo, 1):
            try:
                qm = code in QUERY_SLUG and target == QUERY_SLUG[code][0]
                slugs = extract(code, _get(_url(target, cfg["mode"], page=page)), query_mode=qm)
            except Exception as e:
                print(f"  {target} page {page} FAILED: {type(e).__name__}: {str(e)[:70]}", flush=True)
                continue
            store.add(code, target, page, slugs)
            if verbose and (i % 10 == 0 or i == len(todo)):
                have = len(store.slugs(code))
                print(f"  {target} {i}/{len(todo)} pages  |  {have:,} distinct {code} slugs  "
                      f"({(time.time()-t0)/max(i,1):.1f}s/page)", flush=True)
            if delay:
                time.sleep(delay)                    # archive.org is a nonprofit; be gentle
    return store.slugs(code)


def main():
    ap = argparse.ArgumentParser(description="Wayback CDX -> ATS candidate slugs")
    ap.add_argument("--platform", default="all", help=f"comma list or 'all' ({','.join(PLATFORMS)})")
    ap.add_argument("--max-pages", type=int, default=0, help="cap pages per host (sizing runs)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between CDX requests")
    ap.add_argument("--checkpoint", default="data/wayback.db")
    ap.add_argument("--out", help="write {ats:[slug,...]} JSON (feed this to ats_prober.py)")
    ap.add_argument("--sizes", action="store_true", help="only print page counts, fetch nothing")
    args = ap.parse_args()

    codes = list(PLATFORMS) if args.platform == "all" else [c.strip() for c in args.platform.split(",")]
    bad = [c for c in codes if c not in PLATFORMS]
    if bad:
        sys.exit(f"ERROR: unknown platform(s) {bad}. Known: {','.join(PLATFORMS)}")

    if args.sizes:
        grand = 0
        for c in codes:
            cfg = PLATFORMS[c]
            for t in (cfg["hosts"] if cfg["mode"] == "path" else _domains(cfg)):
                n = num_pages(t, cfg["mode"])
                grand += n
                print(f"  {c:<4} {t:<32} {n:>5} pages  (~{n*3000:,} archived urls)")
        print(f"\n  TOTAL {grand} pages (~{grand*3000:,} archived urls)")
        return

    os.makedirs(os.path.dirname(args.checkpoint) or ".", exist_ok=True)
    store = Store(args.checkpoint)
    for c in codes:
        harvest(c, store, args.max_pages, args.delay)

    counts = store.counts()
    print(f"\n{'ats':<6}{'candidate slugs':>18}")
    for c in codes:
        print(f"{c:<6}{counts.get(c, 0):>18,}")
    print(f"{'ALL':<6}{sum(counts.get(c, 0) for c in codes):>18,}")

    if args.out:
        json.dump({c: store.slugs(c) for c in codes}, open(args.out, "w"))
        print(f"\ncandidates -> {args.out}")
        print("NEXT: validate before inserting -- these are HISTORICAL urls, many boards are dead:")
        print(f"  python tools/ats_prober.py --candidates {args.out} "
              f"--platform {','.join(codes)} --target prod --execute")


if __name__ == "__main__":
    main()
