import pytest

from src.reporting.workday_snapshot import endpoint_batches, endpoint_key, normalize_catalog_rows


def test_normalize_catalog_rows_rejects_incomplete_and_duplicate_rows():
    with pytest.raises(ValueError, match="invalid Workday catalog row"):
        normalize_catalog_rows([{"_id": "a", "host": "h", "tenant": "t"}])
    with pytest.raises(ValueError, match="duplicate Workday board id"):
        normalize_catalog_rows([
            {"_id": "a", "host": "h", "tenant": "t", "site": "s"},
            {"_id": "a", "host": "h2", "tenant": "t2", "site": "s2"},
        ])


def test_endpoint_batches_keep_case_variants_together_and_respect_limit():
    rows = normalize_catalog_rows([
        {"_id": "a", "host": "H", "tenant": "Tenant", "site": "External"},
        {"_id": "b", "host": "h", "tenant": "tenant", "site": "external"},
        {"_id": "c", "host": "h2", "tenant": "t2", "site": "s2"},
        {"_id": "d", "host": "h3", "tenant": "t3", "site": "s3"},
    ])
    batches = endpoint_batches(rows, 3)
    assert [len(batch) for batch in batches] == [3, 1]
    assert {row["id"] for row in batches[0]} == {"a", "b", "c"}
    assert endpoint_key(batches[0][0]) == endpoint_key(batches[0][1])


def test_endpoint_batches_reject_non_positive_limit():
    with pytest.raises(ValueError, match="positive"):
        endpoint_batches([], 0)
