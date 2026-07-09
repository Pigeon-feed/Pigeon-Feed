"""Fuzzy dedup operations: dedup_key (normalize away city/seniority/req-id/years)
and dedup_against_db (within-batch collapse + drop keys already in the DB).

Imported from src.services.ghost_filter for now; moves to src.jobs.pipeline in Stage D.
"""
from unittest.mock import MagicMock

from src.services.ghost_filter import dedup_key, dedup_against_db
from tests.conftest import make_job


class TestDedupKey:
    def test_same_role_different_cities_collapse(self):
        k1 = dedup_key("Senior Software Engineer - Bangalore", "Acme")
        k2 = dedup_key("Software Engineer II, Mumbai", "Acme")
        assert k1 == k2

    def test_different_company_differs(self):
        assert dedup_key("Software Engineer", "Acme") != dedup_key("Software Engineer", "Globex")

    def test_different_role_differs(self):
        assert dedup_key("Data Scientist", "Acme") != dedup_key("Software Engineer", "Acme")

    def test_reqid_and_years_stripped(self):
        k1 = dedup_key("Backend Engineer (Req #12345)", "Acme")
        k2 = dedup_key("Backend Engineer 3+ years", "Acme")
        assert k1 == k2


class TestDedupAgainstDb:
    @staticmethod
    def _coll(existing_keys=()):
        coll = MagicMock()
        coll.find.return_value = [{"dedup_key": k} for k in existing_keys]
        return coll

    def test_within_batch_collapse(self):
        schemas = [
            make_job(_id="a", dedup_key="k1"),
            make_job(_id="b", dedup_key="k1"),
            make_job(_id="c", dedup_key="k2"),
        ]
        survivors = dedup_against_db(schemas, self._coll())
        assert len(survivors) == 2
        assert {s.dedup_key for s in survivors} == {"k1", "k2"}

    def test_drops_keys_already_in_db(self):
        schemas = [make_job(_id="a", dedup_key="k1"), make_job(_id="c", dedup_key="k2")]
        survivors = dedup_against_db(schemas, self._coll(existing_keys=["k1"]))
        assert [s.dedup_key for s in survivors] == ["k2"]

    def test_missing_key_is_kept(self):
        schemas = [make_job(_id="a", dedup_key=None), make_job(_id="b", dedup_key=None)]
        survivors = dedup_against_db(schemas, self._coll())
        assert len(survivors) == 2
