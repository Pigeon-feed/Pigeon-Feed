"""Trakstar Hire (`tk`) in the discovery tools: the prober's verdict and the slug harvest.

A phantom board burns a poll slot for ever, so the prober must fail closed. No network.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "tools"))

import ats_prober  # noqa: E402
import cc_duckdb_import  # noqa: E402
import mention_harvest  # noqa: E402
import wayback_import  # noqa: E402

FEED = ('<?xml version="1.0" encoding="utf-8"?>\n<rss version="2.0"><channel>'
        "<title>Jobs at Whatfix</title>{items}</channel></rss>")
ITEM = "<item><title>Consultant</title><link>http://x.hire.trakstar.com/jobs/fk1</link></item>"


def _verdict(monkeypatch, status, text):
    asked = []

    async def _text(sess, url, method="GET", json_body=None, timeout=25):
        asked.append(url)
        return status, text
    monkeypatch.setattr(ats_prober, "_text", _text)
    ok, _status = asyncio.run(ats_prober.check(None, "tk", "whatfix101"))
    return ok, asked


class TestProber:
    def test_a_feed_with_an_opening_is_a_board(self, monkeypatch):
        ok, asked = _verdict(monkeypatch, 200, FEED.format(items=ITEM))
        assert ok is True
        assert asked == ["https://whatfix101.hire.trakstar.com/jobfeeds/whatfix101"]

    @pytest.mark.parametrize("status,text", [
        (404, ""),                                       # not a tenant
        (200, FEED.format(items="")),                    # a tenant with no opening
        (200, "<html><body>Trakstar Hire</body></html>"),  # a page, not the feed
        (0, ""),                                         # transport failure
        (503, FEED.format(items=ITEM)),
    ])
    def test_anything_else_is_not_a_board(self, monkeypatch, status, text):
        assert _verdict(monkeypatch, status, text)[0] is False

    def test_the_catalog_page_is_the_careers_page(self):
        assert ats_prober.BOARD_URL["tk"].format(slug="exotel") == \
            "https://exotel.hire.trakstar.com/"
        assert "tk" in ats_prober.ATS_CODES


class TestHarvest:
    URLS = "\n".join([
        "https://whatfix101.hire.trakstar.com/jobs/fk0zl6i/",
        "http://exotel.recruiterbox.com/jobs/fk01",            # the former name
        "https://hire.trakstar.com/blog/hiring-tips",           # the vendor's own site
        "https://app.recruiterbox.com/widget/1/openings/",      # vendor infrastructure
        "https://www.hire.trakstar.com/",
    ])

    def test_wayback_reads_both_names_of_the_vendor(self):
        assert wayback_import.extract("tk", self.URLS) == {"whatfix101", "exotel"}
        assert wayback_import._domains(wayback_import.PLATFORMS["tk"]) == [
            "hire.trakstar.com", "recruiterbox.com"]

    def test_a_platform_with_one_domain_is_unchanged(self):
        assert wayback_import._domains(wayback_import.PLATFORMS["ic"]) == ["icims.com"]

    def test_mentions_read_both_names_of_the_vendor(self):
        found = {mention_harvest.clean(m)
                 for m in mention_harvest.PATTERNS["tk"].findall(self.URLS)} - {None}
        assert found == {"whatfix101", "exotel"}

    @pytest.mark.parametrize("host,slug", [
        ("whatfix101.hire.trakstar.com", "whatfix101"),
        ("hire.trakstar.com", None),
        ("www.trakstar.com", None),
        ("app.hire.trakstar.com", None),
    ])
    def test_common_crawl_hosts(self, host, slug):
        assert cc_duckdb_import.extract_slug(host, cc_duckdb_import.PLATFORMS["tk"]) == slug
