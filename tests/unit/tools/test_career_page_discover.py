import sys
import urllib.error
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import career_page_discover as cd  # noqa: E402


def test_load_domains_deduplicates_and_keeps_rank_order(tmp_path):
    path = tmp_path / "domains.txt"
    path.write_text("Acme Inc\nexample.com\nhttps://www.example.com/jobs\nbeta.test\n",
                    encoding="utf-8")
    assert cd.load_domains(path, 2) == ["example.com", "beta.test"]


def test_same_site_career_links_ignore_external_links():
    text = """
      <a href="/about">About</a><a href="/careers">Careers</a>
      <a href="https://example.com/join-us">Join</a>
      <a href="https://jobs.lever.co/acme">Jobs</a>
    """
    assert cd._same_site_career_links(text, "https://example.com/", "example.com") == [
        "https://example.com/careers", "https://example.com/join-us"]


def test_crawl_retains_bounded_network_error_reason(monkeypatch):
    def fail(*_args, **_kwargs):
        raise urllib.error.URLError("connection refused by test")

    monkeypatch.setattr(cd, "_read_response", fail)
    result = cd.crawl_domain("example.com", timeout=1, max_bytes=1000, max_pages=1,
                             respect_robots=False)

    assert result["findings"] == []
    assert result["errors"] == ["URLError:<urlopen error connection refused by test>:/"]
