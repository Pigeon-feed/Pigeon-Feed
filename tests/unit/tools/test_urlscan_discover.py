import sqlite3
import sys
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import urlscan_discover as ud  # noqa: E402


def test_page_url_falls_back_from_page_to_task():
    assert ud._page_url({"page": {"url": "https://a.test"}}) == "https://a.test"
    assert ud._page_url({"task": {"url": "https://b.test"}}) == "https://b.test"


def test_search_result_page_can_be_extracted_without_result_trace():
    result = {"_id": "u", "page": {"url": "https://jobs.ashbyhq.com/acme/123"}}
    rows = ud.extract_findings(__import__("json").dumps(result),
                               source_url=ud._page_url(result))
    assert rows[0].canonical_url == "https://jobs.ashbyhq.com/acme"


def test_checkpoint_output_is_deterministic(tmp_path):
    db = tmp_path / "state.db"
    cx = ud._open_state(db)
    cx.execute("INSERT INTO findings VALUES (?,?,?,?,?,?)", [
        "u", "https://jobs.lever.co/acme", "lever", "https://jobs.lever.co/acme/1",
        "lever_board", "urlscan:u"])
    cx.commit()
    out = tmp_path / "rows.csv"
    ud._write_output(cx, out)
    cx.close()
    assert out.read_text(encoding="utf-8").splitlines()[1].startswith(
        "https://jobs.lever.co/acme,lever,")
