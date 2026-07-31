"""Company-name / domain candidate lists -> a file the prober can consume.

WHY THIS IS THE HIGH-VALUE SOURCE
Crawl-derived discovery (Common Crawl, Wayback) is structurally blind to EMBEDDED boards: a
company that iframes its ATS inside its own careers page has no public `boards.greenhouse.io/x`
URL to crawl or archive. Big, recognisable companies are exactly the ones that do this.

Measured 2026-07-31 against the 26,738-board prod catalog: of 112 well-known companies, 23 were
live on our platforms but absent from the catalog -- Stripe, Airbnb, Coinbase, Databricks, GitLab,
Datadog, Pinterest, Lyft, DoorDash, Atlassian, Swiggy, Accenture and friends. **All 23 were
recovered by probing nothing but the company NAME** normalised to a slug. So a big list of company
names is the direct fix for the head of the distribution, which is the part users notice.

SOURCES (all free, all verified live 2026-07-31)
  wikidata    871,424 companies via SPARQL -- no key. Names + official websites.
  tranco      top-1M ranked domains (~23.6 MB csv.zip). Rank order = probe-best-first.
  ccwebgraph  Common Crawl domain vertices (~0.84 GB gz, ~200M domains, rank-ordered).
  sec         SEC EDGAR company_tickers.json, ~12k US public companies.
              NOTE: SEC 403s any request without a User-Agent carrying contact info.

USAGE
  python tools/company_candidates.py --source wikidata --out data/cand_wikidata.txt
  python tools/company_candidates.py --source tranco --limit 200000 --out data/cand_tranco.txt
  python tools/company_candidates.py --source sec --out data/cand_sec.txt
  python tools/company_candidates.py --source ccwebgraph --limit 500000 --out data/cand_ccwg.txt

Then feed the file straight to the prober (it does name/domain -> slug normalisation itself):
  python tools/ats_prober.py --candidates data/cand_wikidata.txt \
      --platform gh,lv,as,sr,wk --target prod --execute

Output is ONE NAME OR DOMAIN PER LINE, in source order (rank first where the source is ranked),
so a truncated run still probes the most valuable candidates. Wikidata is checkpointed because
WDQS is slow and rate-limited; re-running resumes at the next unfetched page.
"""
import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile

UA = "pigeon-feed board discovery (contact: kinageatwork@gmail.com)"

# Words that make a slug guess useless -- legal suffixes and generic corp nouns. Stripping them
# is what turns "Acme Technologies Private Limited" into the "acme" a slug actually uses.
_LEGAL = r"(?:\s+(?:inc|inc\.|llc|ltd|ltd\.|limited|corp|corp\.|corporation|company|co|co\.|gmbh|" \
         r"ag|sa|s\.a\.|bv|b\.v\.|nv|plc|pty|pvt|private|holdings?|group|international|" \
         r"technologies|technology|solutions|services|systems|labs?|software)\b)+$"
_LEGAL_RE = re.compile(_LEGAL, re.I)
_SKIP = {"google", "facebook", "youtube", "twitter", "instagram", "wikipedia", "amazon",
         "microsoft", "apple", "linkedin", "tiktok", "reddit", "netflix", "yahoo", "bing"}


def clean_name(raw):
    """A company name -> the probe-worthy variants of it, best guess first.

    Returns a LIST, not one string, because suffix-stripping is genuinely ambiguous:
      "Acme Solutions Pvt Ltd" -> the slug is almost certainly "acme"
      "Urban Company"          -> "Company" IS the brand; stripping it loses the company
    Emitting both costs one extra probe (~14 ms) and avoids silently dropping real brands. The
    prober de-duplicates, so overlap between sources is free.
    """
    s = (raw or "").strip()
    if not s or len(s) > 80:
        return []
    # Trailing punctuation first: SEC writes "Apple Inc." and `inc\.` + `\b` never matches at
    # end-of-string (the boundary after "." doesn't exist), so the suffix survived un-stripped.
    s = re.sub(r"[.,;:]+$", "", s).strip()
    s = re.sub(r"[^\w\s&+-]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) < 2 or not re.search(r"[A-Za-z]", s):
        return []
    out = [s]
    stripped = _LEGAL_RE.sub("", s).strip()
    stripped = re.sub(r"[.,;:]+$", "", stripped).strip()
    if stripped and stripped.lower() != s.lower() and len(stripped) >= 2:
        out.append(stripped)
    return out


def clean_domain(raw):
    d = (raw or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0].split("?")[0]
    d = re.sub(r"^www\.", "", d)
    if "." not in d or len(d) > 100:
        return None
    label = d.split(".")[0]
    if label in _SKIP or len(label) < 2:
        return None
    return d


def _get(url, timeout=180, retries=4, headers=None):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(min(60, 5 * (2 ** attempt)))
    raise RuntimeError(f"GET failed after {retries}: {type(last).__name__}: {last}")


# ---------------------------------------------------------------- wikidata
WDQS = "https://query.wikidata.org/sparql"

# Two things were measured on 2026-07-31 and both shape this query:
#
#  1. `wdt:P31/wdt:P279*` (walk every subclass of "business") costs ~186 s per 2,000 rows.
#     Naming the common concrete types directly costs ~33 s for the same 2,000 -- 5.6x faster --
#     and loses only exotic long-tail subclasses we do not need.
#  2. DEEP OFFSET DOES NOT WORK. `OFFSET 100000` times out outright (WDQS re-scans to reach it),
#     so a single paged query can never walk 871k rows no matter how patient you are.
#
# Hence: partition by (country x type) so every offset stays shallow, instead of one deep scan.
# P856 (official website) is required -- it roughly halves the set but hands us a domain, which
# is a far better slug seed than a label, and it drops defunct stubs.
_WD_TYPES = ["wd:Q4830453", "wd:Q6881511", "wd:Q891723", "wd:Q783794"]  # business/enterprise/public co/company

_WD_COUNTRIES = """
SELECT ?c (COUNT(?item) AS ?n) WHERE {{
  VALUES ?t {{ {types} }}
  ?item wdt:P31 ?t . ?item wdt:P856 ?w . ?item wdt:P17 ?c .
}} GROUP BY ?c ORDER BY DESC(?n)
"""

_WD_PAGE = """
SELECT ?itemLabel ?website WHERE {{
  VALUES ?t {{ {types} }}
  ?item wdt:P31 ?t .
  ?item wdt:P856 ?website .
  {country_clause}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}
LIMIT {limit} OFFSET {offset}
"""


def _wd_query(sparql, timeout=200, retries=3):
    url = WDQS + "?" + urllib.parse.urlencode({"query": sparql, "format": "json"})
    return json.loads(_get(url, timeout=timeout, retries=retries,
                           headers={"Accept": "application/sparql-results+json"}))


def harvest_wikidata(out_path, page=2000, max_pages=0, state_path=None, delay=2.0):
    """Partitioned SPARQL harvest. Resumable: each finished (country, page) is checkpointed, so a
    rate-limit or timeout costs one chunk, not the run. WDQS is a free shared service and WILL
    throttle a hot loop -- `delay` is deliberate, do not drop it to 0."""
    state_path = state_path or (out_path + ".state")
    done = set(json.load(open(state_path)).get("chunks", [])) if os.path.exists(state_path) else set()
    seen = set()
    if os.path.exists(out_path):
        seen = {l.strip() for l in open(out_path, encoding="utf-8") if l.strip()}
    types = " ".join(_WD_TYPES)

    print("  resolving country partitions ...", flush=True)
    try:
        rows = _wd_query(_WD_COUNTRIES.format(types=types))["results"]["bindings"]
        countries = [(r["c"]["value"].rsplit("/", 1)[-1], int(r["n"]["value"])) for r in rows]
        print(f"  {len(countries)} countries; largest: "
              f"{', '.join(f'{c}({n:,})' for c, n in countries[:5])}", flush=True)
    except Exception as e:
        print(f"  country partition FAILED ({type(e).__name__}); falling back to one unpartitioned "
              f"scan (will only reach the first ~100k)", flush=True)
        countries = [(None, 0)]

    fh = open(out_path, "a", encoding="utf-8")
    chunks_done = 0
    try:
        for qid, _n in countries:
            clause = f"?item wdt:P17 wd:{qid} ." if qid else ""
            p = 0
            while True:
                key = f"{qid or 'ALL'}:{p}"
                if max_pages and chunks_done >= max_pages:
                    return len(seen)
                if key in done:
                    p += 1
                    continue
                try:
                    binds = _wd_query(_WD_PAGE.format(types=types, country_clause=clause,
                                                      limit=page, offset=p * page)
                                      )["results"]["bindings"]
                except Exception as e:
                    print(f"  {key} FAILED ({type(e).__name__}) -- skipping chunk", flush=True)
                    break
                if not binds:
                    done.add(key)
                    break
                new = 0
                for b in binds:
                    site = (b.get("website") or {}).get("value")
                    cands = [c for c in [clean_domain(site)] if c] + \
                            clean_name((b.get("itemLabel") or {}).get("value"))
                    for cand in cands:
                        if cand not in seen:
                            seen.add(cand)
                            fh.write(cand + "\n")
                            new += 1
                fh.flush()
                done.add(key)
                json.dump({"chunks": sorted(done)}, open(state_path, "w"))
                chunks_done += 1
                print(f"  {key}: +{new} new (total {len(seen):,})", flush=True)
                if len(binds) < page:
                    break                      # short page = last page for this country
                p += 1
                time.sleep(delay)
            time.sleep(delay)
    finally:
        fh.close()
    return len(seen)


# ---------------------------------------------------------------- tranco
def harvest_tranco(out_path, limit=0):
    """Top-1M ranked domains. Rank order is preserved so a truncated probe still covers the
    most-visited sites first."""
    raw = _get("https://tranco-list.eu/top-1m.csv.zip", timeout=300)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", "replace")
    n = 0
    with open(out_path, "w", encoding="utf-8") as fh:
        for row in csv.reader(io.StringIO(text)):
            if len(row) < 2:
                continue
            d = clean_domain(row[1])
            if d:
                fh.write(d + "\n")
                n += 1
                if limit and n >= limit:
                    break
    return n


# ---------------------------------------------------------------- sec edgar
def harvest_sec(out_path):
    """~12k US public companies. SEC returns 403 unless the User-Agent carries contact info."""
    data = json.loads(_get("https://www.sec.gov/files/company_tickers.json", timeout=120))
    seen, n = set(), 0
    with open(out_path, "w", encoding="utf-8") as fh:
        for v in (data.values() if isinstance(data, dict) else data):
            for nm in clean_name((v or {}).get("title")):
                if nm.lower() not in seen:
                    seen.add(nm.lower())
                    fh.write(nm + "\n")
                    n += 1
    return n


# ---------------------------------------------------------------- cc webgraph
def harvest_ccwebgraph(out_path, release="cc-main-2026-apr-may-jun", limit=0):
    """Domain RANKS (2.22 GB gz) -- NOT domain-vertices.

    The vertices file is sorted by reversed hostname, so its head is `10.aaa`, `aa.aaa`, ... --
    alphabetical junk, useless if you intend to truncate. `-domain-ranks.txt.gz` is ordered by
    harmonic centrality (best first), which is what makes `--limit` meaningful.

    Columns: harmonicc_pos, harmonicc_val, pr_pos, pr_val, host_rev, n_hosts
    `host_rev` is SURT-reversed (`com.stripe`) and is flipped back here.

    Streamed and decoded incrementally, so the 2.22 GB is never buffered -- fine on a laptop,
    and `--limit` stops the download early.
    """
    url = (f"https://data.commoncrawl.org/projects/hyperlinkgraph/{release}/domain/"
           f"{release}-domain-ranks.txt.gz")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    n = 0
    with urllib.request.urlopen(req, timeout=300) as resp:
        with gzip.GzipFile(fileobj=resp) as gz, open(out_path, "w", encoding="utf-8") as fh:
            for raw in io.TextIOWrapper(gz, encoding="utf-8", errors="replace"):
                if raw.startswith("#"):
                    continue                      # header row
                parts = raw.rstrip("\n").split("\t")
                if len(parts) < 5:
                    continue
                d = clean_domain(".".join(reversed(parts[4].split("."))))
                if d:
                    fh.write(d + "\n")
                    n += 1
                    if limit and n >= limit:
                        break
                    if n % 100000 == 0:
                        print(f"  {n:,} domains ...", flush=True)
    return n


SOURCES = {"wikidata": harvest_wikidata, "tranco": harvest_tranco,
           "sec": harvest_sec, "ccwebgraph": harvest_ccwebgraph}


def main():
    ap = argparse.ArgumentParser(description="Free company-name/domain candidate lists")
    ap.add_argument("--source", required=True, choices=list(SOURCES) + ["all"])
    ap.add_argument("--out", required=True, help="output file (one name/domain per line)")
    ap.add_argument("--limit", type=int, default=0, help="cap rows (tranco / ccwebgraph)")
    ap.add_argument("--page", type=int, default=5000, help="wikidata SPARQL page size")
    ap.add_argument("--max-pages", type=int, default=0, help="wikidata: stop after N pages")
    ap.add_argument("--release", default="cc-main-2026-apr-may-jun", help="ccwebgraph release")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    todo = list(SOURCES) if args.source == "all" else [args.source]
    total = 0
    for s in todo:
        path = args.out if len(todo) == 1 else f"{args.out}.{s}"
        print(f"[{s}] -> {path}")
        t0 = time.time()
        try:
            if s == "wikidata":
                n = harvest_wikidata(path, page=args.page, max_pages=args.max_pages)
            elif s == "tranco":
                n = harvest_tranco(path, limit=args.limit)
            elif s == "sec":
                n = harvest_sec(path)
            else:
                n = harvest_ccwebgraph(path, release=args.release, limit=args.limit)
            total += n
            print(f"[{s}] {n:,} candidates in {time.time()-t0:.0f}s\n")
        except Exception as e:
            print(f"[{s}] FAILED: {type(e).__name__}: {e}\n")
    print(f"TOTAL {total:,} candidates")
    print("\nNEXT — the prober normalises names/domains to slugs itself:")
    print(f"  python tools/ats_prober.py --candidates {args.out} "
          f"--platform gh,lv,as,sr,wk --target prod --execute")


if __name__ == "__main__":
    main()
