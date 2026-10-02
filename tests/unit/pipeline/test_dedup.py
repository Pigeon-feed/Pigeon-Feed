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

    def test_same_role_different_location_is_ONE_job(self):
        """CHANGED 2026-08-14. Location left the key entirely.

        It looked like it separated two real postings; measured over 6,833 production jobs it
        mostly split ONE posting that two boards described differently -- Indeed says
        "Maharashtra", Naukri says "Mumbai", and the user is sent it twice. Removing it
        collapses 80 further duplicate groups, including a job whose own title says "Remote"
        listed separately under Hyderabad, Chandigarh and Bangalore."""
        k1 = dedup_key("Software Engineer", "Acme", "Bangalore")
        k2 = dedup_key("Software Engineer", "Acme", "Hyderabad")
        assert k1 == k2

    def test_different_company_differs(self):
        assert dedup_key("Software Engineer", "Acme", "Remote") != \
               dedup_key("Software Engineer", "Globex", "Remote")

    def test_different_role_differs(self):
        assert dedup_key("Data Scientist", "Acme", "Remote") != \
               dedup_key("Software Engineer", "Acme", "Remote")

    def test_reqid_is_stripped_but_a_year_range_is_not(self):
        """A requisition id is a per-board artifact and must go. A year range in the TITLE is
        part of the title: "Software Engineer (2-4 years)" and "Software Engineer (5-8 years)"
        are two real postings for two different people, and the rule is that different titles
        are different jobs. Only 30 of 6,833 production titles carry one."""
        assert (dedup_key("Backend Engineer (Req #12345)", "Acme")
                == dedup_key("Backend Engineer", "Acme"))
        assert (dedup_key("Software Engineer (2-4 years)", "Acme")
                != dedup_key("Software Engineer (5-8 years)", "Acme"))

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
        assert mock_db.listings.delivery_eligible_at(["k1"]).get("k1") is not None

    def test_keyless_kept(self, mock_db):
        survivors, _ = mock_db.dedup_and_ledger([
            make_job(_id="a", dedup_key=None, source="x"),
            make_job(_id="b", dedup_key=None, source="x")])
        assert len(survivors) == 2
