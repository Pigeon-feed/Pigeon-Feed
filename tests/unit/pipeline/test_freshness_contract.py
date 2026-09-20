from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

from src.pipeline.freshness import evaluate, internshala_url_time

NOW = datetime(2026, 9, 20, 12, tzinfo=timezone.utc)


def _raw(source, published, **kw):
    return SimpleNamespace(source=source, published=published, url=kw.pop("url", "https://x/job"),
                           **kw)


def test_exact_source_has_one_24_hour_boundary():
    facts = evaluate(_raw("greenhouse.io", NOW - timedelta(hours=23),
                          publication_precision="exact",
                          publication_provenance="greenhouse.first_published"), now=NOW)
    assert facts.decision == "fresh"
    assert facts.deliverable_until == NOW + timedelta(hours=1)
    assert facts.first_published_at == NOW - timedelta(hours=23)


def test_day_precision_sources_get_48_hours_from_calendar_boundary():
    facts = evaluate(_raw("workable.com", datetime(2026, 9, 19, tzinfo=timezone.utc),
                          publication_precision="day"), now=NOW)
    assert facts.decision == "fresh"
    assert facts.deliverable_until == datetime(2026, 9, 21, tzinfo=timezone.utc)


def test_missing_and_materially_future_dates_fail_closed():
    assert evaluate(_raw("greenhouse.io", None), now=NOW).decision == "no_date"
    assert evaluate(_raw("greenhouse.io", NOW + timedelta(hours=1)), now=NOW).reason == "future"


def test_naukri_clock_is_labelled_activity_not_first_publication():
    facts = evaluate(_raw("naukri.com", NOW - timedelta(hours=2)), now=NOW)
    assert facts.freshness_basis == "source_activity"
    assert facts.source_activity_at is not None
    assert facts.first_published_at is None


def test_internshala_uses_only_trailing_url_epoch():
    epoch = int((NOW - timedelta(hours=2)).timestamp())
    assert internshala_url_time(f"https://internshala.com/job/foo-{epoch}", now=NOW)
    assert internshala_url_time(f"https://internshala.com/{epoch}/job/foo", now=NOW) is None


def test_cutshort_refresh_cannot_launder_an_old_native_entity():
    created = NOW - timedelta(days=30)
    refreshed = NOW - timedelta(minutes=5)
    facts = evaluate(_raw(
        "cutshort.io", refreshed, source_created_at=created,
        source_refreshed_at=refreshed, publication_precision="exact",
        publication_provenance="cutshort.object_id",
    ), now=NOW)
    assert facts.decision == "stale"
    assert facts.published_time == created
    assert facts.source_refreshed_at == refreshed
