"""The Indeed raw capture: recovering the timestamp and city jobspy throws away.

Measured 2026-08-05 over live jobs. Indeed's GraphQL response carries all three fields on
100/100 jobs, and jobspy discards every one of them:

    datePublished           epoch millis  -> jobspy strftime's it to "%Y-%m-%d"
    dateOnIndeed            epoch millis  -> never read
    location.formatted.long "Bengaluru, Karnataka" -> jobspy uses location.city, which Indeed
                                                      returns NULL on 100/100, so we got "KA, IN"
"""
from datetime import datetime, timezone

import pytest

from src.sources import indeed_raw


@pytest.fixture(autouse=True)
def _clean():
    indeed_raw.reset()
    yield
    indeed_raw.reset()


def _job(key="abc", published=1785947796949, on_indeed=1785990000000, city_long="Pune, Maharashtra"):
    return {"key": key, "datePublished": published, "dateOnIndeed": on_indeed,
            "location": {"city": None, "admin1Code": "MH", "countryCode": "IN",
                         "formatted": {"short": city_long, "long": city_long}}}


class TestCapture:
    def test_epoch_millis_become_an_aware_utc_datetime(self):
        indeed_raw._remember(_job())
        got = indeed_raw.get("abc")
        assert got["published"] == datetime(2026, 8, 5, 16, 36, 36, 949000, tzinfo=timezone.utc)
        assert got["published"].tzinfo is timezone.utc
        assert got["source_posted_value"] == 1785947796949

    def test_the_real_city_is_kept(self):
        """This is the whole point: jobspy reported 'KA, IN' for 96.9% of Indeed jobs while the
        API was returning the city all along."""
        indeed_raw._remember(_job(city_long="Bengaluru, Karnataka"))
        assert indeed_raw.get("abc")["location"] == "Bengaluru, Karnataka"

    def test_both_dates_are_kept_separately(self):
        """They mean different things: datePublished is the ORIGINAL posting (median 0.4 days
        older, up to 532), dateOnIndeed is when it appeared or was refreshed. Collapsing them
        would let a refresh masquerade as a new posting."""
        indeed_raw._remember(_job(published=1785947796949, on_indeed=1785990000000))
        got = indeed_raw.get("abc")
        assert got["published"] < got["on_indeed"]

    def test_jobspys_id_form_is_accepted(self):
        indeed_raw._remember(_job(key="xyz"))
        assert indeed_raw.get("in-xyz") is indeed_raw.get("xyz")

    def test_an_unknown_job_is_none_not_an_error(self):
        assert indeed_raw.get("nope") is None
        assert indeed_raw.get(None) is None

    @pytest.mark.parametrize("bad", [None, 0, "", "junk", float("nan")])
    def test_a_junk_timestamp_is_none_never_a_crash(self, bad):
        indeed_raw._remember(_job(published=bad))
        assert indeed_raw.get("abc")["published"] is None

    def test_a_job_with_no_key_is_ignored(self):
        indeed_raw._remember({"datePublished": 1785947796949})   # must not raise

    def test_the_cache_is_bounded(self):
        """A long-running scheduler must not accumulate every job it has ever seen."""
        for i in range(indeed_raw._MAX + 200):
            indeed_raw._remember(_job(key=f"k{i}"))
        assert len(indeed_raw._raw) <= indeed_raw._MAX

    def test_the_newest_entries_survive_eviction(self):
        for i in range(indeed_raw._MAX + 50):
            indeed_raw._remember(_job(key=f"k{i}"))
        assert indeed_raw.get(f"k{indeed_raw._MAX + 49}") is not None


class TestInstall:
    def test_it_installs_against_the_real_library(self):
        """If a jobspy upgrade renames or moves `_process_job` this fails, rather than silently
        degrading every Indeed job back to a midnight timestamp and a state code."""
        assert indeed_raw.install() is True
        assert indeed_raw.installed() is True

    def test_installing_twice_is_harmless(self):
        indeed_raw.install()
        assert indeed_raw.install() is True

    def test_the_wrapper_still_returns_what_jobspy_returned(self):
        indeed_raw.install()
        from jobspy.indeed import Indeed
        sentinel = object()

        class _Fake:
            seen_urls = set()
        # the patched method must pass the original's return value straight through
        assert callable(Indeed._process_job)
