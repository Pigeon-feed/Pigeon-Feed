"""Extract the free first-page sample from a BuiltWith technology report.

This intentionally does not automate login, pagination, or a paid export.  It captures only the
hostnames BuiltWith publishes on the public report page, plus the page's stated current-customer
count.  A licensed full CSV export can go straight to ``board_inventory.py ingest``.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path


UA = "PigeonFeed-board-discovery/1.0 (+https://github.com/Pigeon-feed/Pigeon-Feed)"
DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,62})\.)+[a-z]{2,63}$", re.I)


class PublicTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.cell_depth = 0
        self.cell = []
        self.cells = []

    def handle_starttag(self, tag, _attrs):
        if tag.lower() == "table":
            self.table_depth += 1
        elif tag.lower() == "td" and self.table_depth:
            self.cell_depth += 1
            self.cell = []

    def handle_data(self, data):
        if self.cell_depth:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "td" and self.cell_depth:
            value = " ".join("".join(self.cell).split()).strip()
            if value:
                self.cells.append(value)
            self.cell_depth -= 1
        elif tag.lower() == "table" and self.table_depth:
            self.table_depth -= 1


def parse_public_page(text: str):
    parser = PublicTable()
    parser.feed(text)
    excluded = {"builtwith.com", "pro.builtwith.com", "trends.builtwith.com"}
    domains = sorted({value.lower().removeprefix("www.") for value in parser.cells
                      if DOMAIN.fullmatch(value.lower().removeprefix("www.")) and
                      value.lower().removeprefix("www.") not in excluded})
    match = re.search(r"list of all\s+([\d,]+)\s+current", html.unescape(text), re.I)
    reported = int(match.group(1).replace(",", "")) if match else None
    return domains, reported


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--technology", required=True)
    ap.add_argument("--platform", required=True,
                    help="inventory platform name, e.g. successfactors")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--input-html", type=Path,
                    help="parse a browser-saved public report instead of fetching it")
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args(argv)
    if not args.input_html and not args.execute:
        raise SystemExit("refusing network access without --execute")
    slug = urllib.parse.quote(args.technology, safe="")
    url = f"https://trends.builtwith.com/websitelist/{slug}"
    if args.input_html:
        text = args.input_html.read_text(encoding="utf-8", errors="replace")
    else:
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(request, timeout=45) as response:
            text = response.read(5_000_000).decode(
                response.headers.get_content_charset() or "utf-8", "replace")
    domains, reported = parse_public_page(text)
    if not domains:
        raise RuntimeError(
            "BuiltWith returned no public table rows (likely its reduced automation page); "
            "use a browser-saved HTML page or a licensed CSV export instead")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(("canonical_url", "ats_platform", "reported_current_customers",
                         "source_page"))
        writer.writerows((f"https://{domain}", args.platform, reported, url)
                         for domain in domains)
    print(json.dumps({"technology": args.technology, "public_sample_domains": len(domains),
                      "reported_current_customers": reported, "output": str(args.out)},
                     indent=2))


if __name__ == "__main__":
    main()
