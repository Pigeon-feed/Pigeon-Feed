"""Second-chance detail enrichment — the fix for quality depending on whether a phone was awake.

LinkedIn publishes the experience requirement only in the job description, one extra request per
job. When a phone is slow or benched mid-tick, rows are written with `experience_required=None`,
and the bot's scorer reads an unknown experience as MATCH-ALL — the job is sent to a fresher and
to a ten-year engineer alike.

Nothing revisited those rows before this module: the structured sources set
`needs_enrichment = False`, so the RSS worker skips them by design. Measured 2026-08-07, the
same code on the same board minutes apart: **85.0% banded on a healthy proxy, 65.3% when it was
benched.** The requests were simply never made.
"""
import pytest

from src.config import Config


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Pacing is real in production and pure delay in a test."""
    import src.sources.linkedin as li
    monkeypatch.setattr(li.time, "sleep", lambda *_: None)


@pytest.fixture
def E():
    from src.pipeline import enrich_detail
    return enrich_detail


@pytest.fixture
def db(mock_db):
    return mock_db


def _job(_id, url="https://in.linkedin.com/jobs/view/software-engineer-at-cisco-4450283552",
         title="Software Engineer", status="pending"):
    return {"_id": _id, "job_url": url, "title": title, "source": "linkedin.com",
            "status": "processed", "detail_status": status, "experience_required": None}


DETAIL_HTML = """
<div class="description__text"><p>We need 3-5 years of backend experience.</p></div>
<ul><li class="description__job-criteria-item">
  <h3 class="description__job-criteria-subheader">Seniority level</h3>
  <span class="description__job-criteria-text">Mid-Senior level</span></li>
  <li class="description__job-criteria-item">
  <h3 class="description__job-criteria-subheader">Employment type</h3>
  <span class="description__job-criteria-text">Full-time</span></li></ul>
"""
SILENT_HTML = '<div class="description__text"><p>Join our great team!</p></div>'


class TestTheDebtIsSettledCorrectly:
    def test_a_pending_job_gets_its_experience(self, E, db):
        db.jobs.insert_one(_job("a"))
        res = E.enrich_pending_details(db, http=lambda u, p=None: (200, DETAIL_HTML))
        assert res["enriched"] == 1
        doc = db.jobs.find_one({"_id": "a"})
        assert doc["experience_required"] == "3-5 years"
        assert doc["detail_status"] == "done"

    def test_a_genuinely_silent_jd_is_settled_not_retried_forever(self, E, db):
        """The description was read and says nothing. Re-reading it would never change that, so
        the debt is closed -- otherwise the sweep re-scans the same rows every few minutes."""
        db.jobs.insert_one(_job("a"))
        res = E.enrich_pending_details(db, http=lambda u, p=None: (200, SILENT_HTML))
        assert res["unavailable"] == 1
        assert db.jobs.find_one({"_id": "a"})["detail_status"] == "done"

    def test_a_deleted_posting_is_marked_unavailable(self, E, db):
        db.jobs.insert_one(_job("a"))
        E.enrich_pending_details(db, http=lambda u, p=None: (410, ""))
        assert db.jobs.find_one({"_id": "a"})["detail_status"] == "unavailable"

    def test_a_refusal_leaves_the_debt_owed(self, E, db):
        """429 is temporary. Marking it done would lose the row's only chance at being placed."""
        db.jobs.insert_one(_job("a"))
        res = E.enrich_pending_details(db, http=lambda u, p=None: (429, ""))
        assert res["still_pending"] == 1
        assert db.jobs.find_one({"_id": "a"})["detail_status"] == "pending"

    def test_a_url_with_no_id_is_not_rescanned_forever(self, E, db):
        db.jobs.insert_one(_job("a", url="https://in.linkedin.com/jobs/view/no-id-here"))
        E.enrich_pending_details(db, http=lambda u, p=None: (200, DETAIL_HTML))
        assert db.jobs.find_one({"_id": "a"})["detail_status"] == "unavailable"

    def test_it_stops_hammering_a_dead_link(self, E, db, monkeypatch):
        monkeypatch.setattr(Config, "DETAIL_ENRICH_MISS_LIMIT", 3, raising=False)
        for i in range(10):
            db.jobs.insert_one(_job(f"j{i}"))
        calls = []

        def dead(u, p=None):
            calls.append(u)
            raise OSError("connection reset")

        E.enrich_pending_details(db, http=dead)
        assert len(calls) == 3, f"a dead link must cost 3 requests, not {len(calls)}"

    def test_it_never_raises(self, E, db, monkeypatch):
        """Best-effort by contract, exactly like the embedding sweep. A failure anywhere in this
        module -- including the query itself -- must never touch ingestion or delivery."""
        class _Boom:
            def find(self, *a, **k):
                raise RuntimeError("mongo is having a day")

        class _DB:
            jobs = _Boom()

        res = E.enrich_pending_details(_DB(), http=lambda u, p=None: (200, DETAIL_HTML))
        assert res["error"] == "RuntimeError"
        assert res["enriched"] == 0

    def test_only_pending_rows_are_touched(self, E, db):
        db.jobs.insert_one(_job("done", status="done"))
        db.jobs.insert_one({"_id": "never", "job_url": "x", "title": "t",
                            "status": "processed"})
        res = E.enrich_pending_details(db, http=lambda u, p=None: (200, DETAIL_HTML))
        assert res["scanned"] == 0


class TestTheJobIdComesFromTheUrl:
    """Storing LinkedIn's id separately would be a second source of truth for the same fact."""

    @pytest.mark.parametrize("url,want", [
        ("https://in.linkedin.com/jobs/view/software-engineer-at-cisco-4450283552", "4450283552"),
        ("https://in.linkedin.com/jobs/view/a-b-c-4434255786?trk=x", "4434255786"),
        ("https://in.linkedin.com/jobs/view/no-digits", None),
        ("", None),
        (None, None),
    ])
    def test_extracts_the_trailing_id(self, E, url, want):
        assert E._linkedin_job_id(url) == want


class TestNoHealthyProxyKeepsTheDebt:
    def test_rows_stay_pending_when_no_phone_is_usable(self, E, db, monkeypatch):
        """Silently marking them done would lose the debt permanently."""
        from src.sources import proxy_pool
        db.jobs.insert_one(_job("a"))
        monkeypatch.setattr(Config, "JOBSPY_ALLOW_DIRECT", False, raising=False)
        monkeypatch.setattr(proxy_pool.ProxyPool, "choose", lambda self, **k: (None, None))
        monkeypatch.setattr(proxy_pool, "_POOL", None, raising=False)
        res = E.enrich_pending_details(db)
        assert res["still_pending"] == 1
        assert db.jobs.find_one({"_id": "a"})["detail_status"] == "pending"
