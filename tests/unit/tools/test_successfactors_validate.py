import sys
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[3] / "tools"
sys.path.insert(0, str(TOOLS))

import successfactors_validate as sf  # noqa: E402


def test_classic_table_and_empty_page_are_distinguished():
    live = '<span class="paginationLabel">Results 1 - 25 of 2,227</span><tr class="data-row">'
    assert sf.classify_classic(live) == ("live", 2227, "classic_table", 0.98)
    empty = '<script>jobs2web</script><span class="paginationLabel">0 results</span>'
    assert sf.classify_classic(empty) == ("empty", 0, "classic", 0.85)
    assert sf.classify_classic('<tr class="data-row">') == (
        "live", None, "classic_table", 0.98)


def test_unify_requires_structured_search_keys():
    assert sf.classify_unify({"totalJobs": 12, "jobSearchResult": []}) == (
        "live", 12, "unify", 0.99)
    assert sf.classify_unify({"totalJobs": 0, "jobSearchResult": []}) == (
        "empty", 0, "unify", 0.99)
    assert sf.classify_unify({"jobs": []}) is None


def test_unify_india_count_requires_row_level_country_evidence():
    assert sf.unify_rows_are_india({"jobSearchResult": [
        {"response": {"jobLocationShort": "Bengaluru, IND-29, IND, 560035"}},
        {"response": {"jobLocationCountry": "India"}},
    ]})
    assert not sf.unify_rows_are_india({"jobSearchResult": [
        {"response": {"jobLocationShort": "San Diego, CA, USA"}},
    ]})
