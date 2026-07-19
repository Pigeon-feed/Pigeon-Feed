"""SecurityTrails passive-DNS board discovery for the India-native ATS platforms.

Certificate Transparency FAILED for these because they wildcard their customer subdomains
(*.keka.com / *.zohorecruit.com), so individual tenants never get their own cert. Passive DNS
sees the actual subdomain RESOLUTIONS instead -- a wildcard cert can't hide DNS routing -- so
SecurityTrails' Subdomains API hands back the real tenant list. Free tier = 50 queries/month;
this needs 4 (one per platform).

The subdomain prefix IS the slug our fetchers key on (src/sources/ats.py fetch_zoho/keka/...).
Discovered boards are upserted into the same Mongo `ats_boards` catalog + version-stamped, so
the server's registry reconcile auto-syncs them (no SSH). We DON'T validate liveness here -- the
registry probes each board and prunes the dead/India-less ones, same as the BigQuery seeds.

PREREQS:  pip install pymongo   (a free SecurityTrails API key: https://securitytrails.com)
USAGE (preview, writes NOTHING):
  SECURITYTRAILS_KEY=... python tools/securitytrails_import.py --platform all --sample 25
EXECUTE (upsert Mongo + stamp version):
  SECURITYTRAILS_KEY=... MONGO_URI="mongodb+srv://..." \
      python tools/securitytrails_import.py --platform all --execute
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone

# platform code -> passive-DNS base + how to turn a subdomain into (slug, board_url).
# `backend` (Zappyhire) is the infra label between the tenant slug and the base.
PLATFORMS = {
    "zr": {"base": "zohorecruit.com", "board_url": "https://{slug}.zohorecruit.com/jobs/Careers"},
    "ke": {"base": "keka.com",        "board_url": "https://{slug}.keka.com/careers/"},
    "gt": {"base": "greythr.com",     "board_url": "https://{slug}.greythr.com/hire/jobs"},
    "zp": {"base": "zappyhire.com",   "board_url": "https://recruitcareers.zappyhire.com/{slug}",
           "backend": "zappyhire-multitenant-be-prod"},
}

_INFRA = {
    "www", "app", "apps", "api", "apis", "admin", "portal", "my", "account", "accounts",
    "dashboard", "login", "auth", "sso", "id", "mail", "email", "smtp", "imap", "webmail",
    "mx", "ns", "ns1", "ns2", "dns", "vpn", "cdn", "static", "assets", "img", "images",
    "media", "files", "download", "downloads", "docs", "doc", "help", "support", "status",
    "blog", "news", "careers", "career", "jobs", "job", "dev", "test", "testing", "qa",
    "staging", "stage", "demo", "sandbox", "uat", "preprod", "beta", "alpha", "internal",
    "corp", "office", "git", "gitlab", "jenkins", "ci", "grafana", "metrics", "monitor",
    "kibana", "elastic", "redis", "db", "database", "cache", "proxy", "gateway", "lb",
    "autodiscover", "cpanel", "whm", "webdisk", "ftp", "sftp", "ssh", "relay", "go", "w1",
    "w2", "w3", "explore", "academy", "university", "community", "developers", "wiki",
}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")   # a single clean DNS label


def extract_slug(host, cfg):
    """Turn a hostname into a tenant slug, or None if it's infra / multi-level / malformed."""
    base = cfg["base"]
    if not host.endswith("." + base):
        return None
    prefix = host[: -(len(base) + 1)]
    backend = cfg.get("backend")
    if backend:                                       # Zappyhire: tenant sits before the API label
        if not prefix.endswith("." + backend):
            return None
        prefix = prefix[: -(len(backend) + 1)]
    if "." in prefix or "*" in prefix:
        return None
    if prefix in _INFRA or not _SLUG_RE.match(prefix):
        return None
    return prefix


def fetch_st_subdomains(base_domain, api_key, timeout=30, retries=3):
    """SecurityTrails Subdomains API -> set of full hostnames. It returns bare prefixes; we
    join them back onto the base. Retries on transient HTTP errors."""
    url = (f"https://api.securitytrails.com/v1/domain/{base_domain}/subdomains"
           f"?children_only=false&include_inactive=false")
    last_err = None
    for attempt in range(1, retries + 1):
        print(f"[securitytrails] {base_domain}: attempt {attempt}/{retries} ...")
        try:
            req = urllib.request.Request(url, headers={"APIKEY": api_key, "accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            prefixes = data.get("subdomains") or []
            print(f"[securitytrails]   {base_domain}: {data.get('subdomain_count', len(prefixes))} subdomains")
            return {f"{p.strip().lower()}.{base_domain}" for p in prefixes if p.strip()}
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):                  # bad/exhausted key -> don't waste retries
                raise
            last_err = e
            print(f"[securitytrails]   HTTP {e.code} -- retry in 5s")
            time.sleep(5)
        except Exception as e:
            last_err = e
            print(f"[securitytrails]   {type(e).__name__} -- retry in 5s")
            time.sleep(5)
    raise last_err


def discover(code, api_key):
    cfg = PLATFORMS[code]
    subs = fetch_st_subdomains(cfg["base"], api_key)
    boards, seen = [], set()
    for host in subs:
        slug = extract_slug(host, cfg)
        if not slug or slug in seen:
            continue
        seen.add(slug)
        boards.append({"_id": f"{code}:{slug}", "ats": code, "slug": slug,
                       "board_url": cfg["board_url"].format(slug=slug)})
    print(f"[{code}] {len(subs)} hostnames -> {len(boards)} clean tenant boards")
    return boards


def upsert_mongo(boards, mongo_uri, db_name):
    from pymongo import MongoClient, UpdateOne
    db = MongoClient(mongo_uri)[db_name]
    now = datetime.now(timezone.utc)
    ops = [UpdateOne(
        {"_id": b["_id"]},
        {"$set": {"ats": b["ats"], "slug": b["slug"], "board_url": b["board_url"],
                  "source": "securitytrails", "updated_at": now},
         "$setOnInsert": {"has_india": False, "is_active": True, "added_at": now,
                          "total_count": 0, "india_count": 0}},
        upsert=True) for b in boards]
    res = db["ats_boards"].bulk_write(ops, ordered=False)
    db["registry_meta"].update_one({"_id": "ats_boards_version"},
        {"$set": {"version": int(time.time()), "updated_at": now}}, upsert=True)
    return {"upserted_new": res.upserted_count, "matched_existing": res.matched_count, "total": len(boards)}


def main():
    ap = argparse.ArgumentParser(description="SecurityTrails passive DNS -> Mongo ats_boards")
    ap.add_argument("--platform", required=True, choices=list(PLATFORMS) + ["all"])
    ap.add_argument("--api-key", default=os.getenv("SECURITYTRAILS_KEY"))
    ap.add_argument("--sample", type=int, default=10, metavar="N", help="preview N slugs (no write)")
    ap.add_argument("--execute", action="store_true", help="upsert results into Mongo")
    ap.add_argument("--mongo-uri", default=os.getenv("MONGO_URI"))
    ap.add_argument("--db-name", default=os.getenv("DB_NAME", "content_pipeline"))
    args = ap.parse_args()

    if not args.api_key:
        sys.exit("ERROR: --api-key (or SECURITYTRAILS_KEY) is required.")
    codes = list(PLATFORMS) if args.platform == "all" else [args.platform]
    boards = []
    for code in codes:
        try:
            boards.extend(discover(code, args.api_key))
        except Exception as e:
            print(f"[{code}] FAILED: {type(e).__name__}: {e}")

    if not boards:
        sys.exit("no boards discovered.")
    by = {}
    for b in boards:
        by[b["ats"]] = by.get(b["ats"], 0) + 1
    print(f"\nTOTAL {len(boards)} boards: {by}")
    for b in boards[: args.sample]:
        print(f"  {b['_id']:<28} {b['board_url']}")

    if not args.execute:
        print("\n(preview only -- re-run with --execute to upsert into Mongo)")
        return
    if not args.mongo_uri:
        sys.exit("ERROR: --mongo-uri (or MONGO_URI) required for --execute.")
    print("\nupsert:", upsert_mongo(boards, args.mongo_uri, args.db_name))
    print("Done -- the server's registry reconcile will sync these on its next tick.")


if __name__ == "__main__":
    main()
