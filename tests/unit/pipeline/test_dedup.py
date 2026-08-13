"""dedup_key (company + normalized title + location) and db.dedup_and_ledger
(within-batch collapse preferring ATS + gap-aware ledger drop)."""
from src.pipeline.ghost import dedup_key
from tests.conftest import make_job


class TestDedupKey:
    def test_same_role_same_location_collapse(self):
        # title-city stripped by normalization; same location arg -> same key
        # CHANGED 2026-08-14: "Senior" and "II" are different rungs and no longer merge.
        # What this test is really about -- the CITY in the title being ignored, because the
        # location is keyed separately -- is asserted at the same seniority.
        k1 = dedup_key("Senior Software Engineer - Bangalore", "Acme", "Bangalore")
        k2 = dedup_key("Senior Software Engineer Bangalore", "Acme", "Bangalore")
        assert k1 == k2
        assert dedup_key("Software Engineer II", "Acme", "Bangalore") != k1

    def test_same_role_different_location_separate(self):
        # different cities are delivered separately (framework §9.4) -> different keys
        k1 = dedup_key("Software Engineer", "Acme", "Bangalore")
        k2 = dedup_key("Software Engineer", "Acme", "Hyderabad")
        assert k1 != k2

    def test_different_company_differs(self):
        assert dedup_key("Software Engineer", "Acme", "Remote") != \
               dedup_key("Software Engineer", "Globex", "Remote")

    def test_different_role_differs(self):
        assert dedup_key("Data Scientist", "Acme", "Remote") != \
               dedup_key("Software Engineer", "Acme", "Remote")

    def test_reqid_and_years_stripped(self):
        k1 = dedup_key("Backend Engineer (Req #12345)", "Acme", "Remote")
        k2 = dedup_key("Backend Engineer 3+ years", "Acme", "Remote")
        assert k1 == k2

    def test_location_defaults_empty(self):
        assert dedup_key("SWE", "Acme") == dedup_key("SWE", "Acme", "")


class TestDedupAndLedger:
    def test_within_batch_collapse_prefers_ats(self, mock_db):
        agg = make_job(_id="a", dedup_key="k1", source="linkedin.com")
        ats = make_job(_id="b", dedup_key="k1", source="greenhouse.io")
        other = make_job(_id="c", dedup_key="k2", source="indeed.com")
        survivors, reposts = mock_db.dedup_and_ledger([agg, ats, other])
        assert len(survivors) == 2
        k1_survivor = next(s for s in survivors if s.dedup_key == "k1")
        assert k1_survivor.source == "greenhouse.io"   # ATS won the collision
        assert reposts == 0

    def test_new_keys_survive_and_are_recorded(self, mock_db):
        survivors, reposts = mock_db.dedup_and_ledger(
            [make_job(_id="a", dedup_key="k1", source="greenhouse.io")])
        assert len(survivors) == 1 and reposts == 0
        assert mock_db.seen_jobs.find_one({"_id": "k1"}) is not None

    def test_keyless_kept(self, mock_db):
        survivors, _ = mock_db.dedup_and_ledger([
            make_job(_id="a", dedup_key=None, source="x"),
            make_job(_id="b", dedup_key=None, source="x")])
        assert len(survivors) == 2
