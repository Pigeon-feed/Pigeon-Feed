"""Harvest ATS board URLs out of public text corpora -> candidate JSON for the prober.

The idea: people post their hiring links in public. Hacker News' monthly "Who is hiring?" threads
are twelve years of engineers pasting `boards.greenhouse.io/<company>` at each other, and Algolia
indexes every comment with a free, key-less API. Unlike a crawl this sees EMBEDDED boards too,
because a human pastes the canonical board URL regardless of how the company renders its careers
page.

Small but free and fast: ~6,200 HN comments mention our platforms, which dedupes to a few thousand
distinct slugs. Nothing here rivals Wayback; it is a cheap top-up that skews toward exactly the
startup/tech companies users recognise.

PAGINATION IS CAPPED. Algolia refuses to page beyond ~1,000 results per query (page 20 at
hitsPerPage=100 returns zero and reports nbPages=0), so a single query can never reach the 2,914
Greenhouse mentions. We slice by creation-time window instead -- each window stays under the cap,
and the windows together cover the whole corpus.

USAGE
  python tools/mention_harvest.py --source hn --out data/cand_hn.json
  python tools/ats_prober.py --candidates data/cand_hn.json --platform gh,lv,as,sr,wk,bz \
      --target prod --execute
"""
import argparse
import html as _html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HN_API = "https://hn.algolia.com/api/v1/search"
UA = "pigeon-feed board discovery (contact: kinageatwork@gmail.com)"

# platform code -> regex capturing the tenant slug out of a board URL found in free text.
# Anchored on the host so a bare mention of the company name can't produce a false slug.
PATTERNS = {
    "gh": re.compile(r"(?:job-)?boards\.greenhouse\.io/(?:embed/job_board/?\?(?:[^&\s\"']*&)*for=)?"
                     r"([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "lv": re.compile(r"jobs\.lever\.co/([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "as": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "sr": re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "wk": re.compile(r"apply\.workable\.com/([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "bz": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.breezy\.hr", re.I),
    "ke": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.keka\.com", re.I),
    "zr": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.zohorecruit\.com", re.I),
    "gt": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.greythr\.com", re.I),
    "zp": re.compile(r"recruitcareers\.zappyhire\.com/([A-Za-z0-9][A-Za-z0-9._-]{1,62})", re.I),
    "ic": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.icims\.com", re.I),
    # Trakstar Hire, and RecruiterBox, its former name (the old host redirects to the new).
    "tk": re.compile(r"([A-Za-z0-9][A-Za-z0-9-]{1,62})\.(?:hire\.trakstar|recruiterbox)\.com",
                     re.I),
    # HireBridge names a board by a numeric company id in the query string.
    "hb": re.compile(r"hirebridge\.com(?::\d+)?/[^\s\"'<>]*?[?&]cid=(\d{2,7})(?!\d)", re.I),
}
# search terms per platform -- the host string people actually paste
TERMS = {
    "gh": ["boards.greenhouse.io", "job-boards.greenhouse.io"],
    "lv": ["jobs.lever.co"], "as": ["jobs.ashbyhq.com"],
    "sr": ["jobs.smartrecruiters.com", "careers.smartrecruiters.com"],
    "wk": ["apply.workable.com"], "bz": ["breezy.hr"], "ke": ["keka.com"],
    "zr": ["zohorecruit.com"], "gt": ["greythr.com"], "zp": ["recruitcareers.zappyhire.com"],
    "ic": ["icims.com"], "tk": ["hire.trakstar.com", "recruiterbox.com"],
    "hb": ["hirebridge.com"],
}
# route segments and platform infra that are never a tenant
_INFRA = {
    "www", "app", "api", "embed", "v1", "v0", "job_board", "job-boards", "boards", "jobs", "job",
    "careers", "career", "static", "assets", "cdn", "cdn-cgi", "help", "support", "blog", "docs",
    "posting-api", "widget", "accounts", "search", "login", "signup", "about", "index.html",
    "en", "en-us", "public", "company", "companies", "hire", "hiring", "apply", "my", "id",
}
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_BAD_SUFFIX = (".xml", ".json", ".txt", ".ico", ".png", ".jpg", ".css", ".js", ".html")


def clean(slug):
    s = (slug or "").strip().lower().rstrip(".,;:)/\"'")
    if not s or s in _INFRA or not _SLUG.match(s) or s.endswith(_BAD_SUFFIX):
        return None
    return s


def _get(url, retries=4, timeout=45):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            last = e
            time.sleep(min(30, 3 * (2 ** attempt)))
    raise RuntimeError(f"HN query failed: {type(last).__name__}: {last}")


def hn_windows(start_year=2011, end_year=2027):
    """(from_ts, to_ts) pairs, one per half-year. Each window stays well under Algolia's ~1,000
    result ceiling, and together they span the whole HN archive."""
    import calendar
    out = []
    for y in range(start_year, end_year):
        for (m0, m1) in ((1, 7), (7, 13)):
            a = calendar.timegm((y, m0, 1, 0, 0, 0))
            b = calendar.timegm((y + (1 if m1 == 13 else 0), 1 if m1 == 13 else m1, 1, 0, 0, 0))
            out.append((a, b))
    return out


def harvest_hn(codes, delay=0.4, verbose=True):
    found = {c: set() for c in codes}
    windows = hn_windows()
    for code in codes:
        raw_hits = 0
        for term in TERMS.get(code, []):
            for (a, b) in windows:
                q = urllib.parse.urlencode({
                    "query": term, "tags": "comment", "hitsPerPage": 100,
                    "numericFilters": f"created_at_i>={a},created_at_i<{b}"})
                try:
                    data = _get(f"{HN_API}?{q}")
                except Exception as e:
                    if verbose:
                        print(f"  [{code}] window {a} FAILED ({type(e).__name__})", flush=True)
                    continue
                hits = data.get("hits") or []
                raw_hits += len(hits)
                for h in hits:
                    # HN serves comment HTML with entity-encoded URLs:
                    #   https:&#x2F;&#x2F;boards.greenhouse.io&#x2F;acme
                    # so a regex expecting a literal "/" matches nothing. Unescape FIRST --
                    # without this, 2,400 Greenhouse comments yielded only 23 slugs.
                    text = _html.unescape(" ".join(str(h.get(k) or "") for k in
                                          ("comment_text", "story_text", "url", "title")))
                    for m in PATTERNS[code].finditer(text):
                        s = clean(m.group(1))
                        if s:
                            found[code].add(s)
                # a window that fills the page probably truncated -> note it, do not silently lose
                if len(hits) >= 100 and verbose:
                    print(f"  [{code}] window {a}-{b} returned a FULL page; may be truncated",
                          flush=True)
                if delay:
                    time.sleep(delay)
        if verbose:
            print(f"[{code}] {raw_hits} comments scanned -> {len(found[code])} distinct slugs",
                  flush=True)
    return found


def main():
    ap = argparse.ArgumentParser(description="Harvest ATS board URLs from public text (HN)")
    ap.add_argument("--source", default="hn", choices=["hn"])
    ap.add_argument("--platform", default="all",
                    help=f"comma list or 'all' ({','.join(PATTERNS)})")
    ap.add_argument("--out", required=True, help="candidate JSON for tools/ats_prober.py")
    ap.add_argument("--delay", type=float, default=0.4)
    args = ap.parse_args()

    codes = list(PATTERNS) if args.platform == "all" else [c.strip() for c in args.platform.split(",")]
    bad = [c for c in codes if c not in PATTERNS]
    if bad:
        sys.exit(f"ERROR: unknown platform(s) {bad}")

    found = harvest_hn(codes, delay=args.delay)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    json.dump({c: sorted(v) for c, v in found.items() if v}, open(args.out, "w"))
    total = sum(len(v) for v in found.values())
    print(f"\n{'ats':<6}{'slugs':>8}")
    for c in codes:
        print(f"{c:<6}{len(found[c]):>8,}")
    print(f"{'ALL':<6}{total:>8,}")
    print(f"\ncandidates -> {args.out}")
    print("NEXT (these are mentions, not proof -- validate before inserting):")
    print(f"  python tools/ats_prober.py --candidates {args.out} "
          f"--platform {','.join(codes)} --target prod --execute")


if __name__ == "__main__":
    main()
