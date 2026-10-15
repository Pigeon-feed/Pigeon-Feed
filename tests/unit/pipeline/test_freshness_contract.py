from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import mongomock

from src.pipeline.freshness import (
    POLICY_VERSION, delivery_compatibility_branches, evaluate, internshala_url_time,
    precision_from_source_value,
)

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


def test_oracle_list_date_is_a_calendar_day_clock():
    """Oracle's `PostedDate` has no time, so it gets the day policy and never the exact one."""
    posted = datetime(2026, 9, 19, tzinfo=timezone.utc)
    facts = evaluate(_raw("oraclecloud.com", posted, publication_precision="day",
                          publication_provenance="oracle.PostedDate"), now=NOW)
    assert facts.decision == "fresh" and facts.freshness_policy == "calendar-day-48h"
    assert facts.deliverable_until == datetime(2026, 9, 21, tzinfo=timezone.utc)
    mislabelled = evaluate(_raw("oraclecloud.com", posted, publication_precision="exact"),
                           now=NOW)
    assert (mislabelled.decision, mislabelled.reason) == ("no_date", "precision_mismatch")


def test_fixed_calendar_day_sources_do_not_accept_an_unverified_clock():
    for source in ("workable.com", "zohorecruit.com", "myworkdayjobs.com"):
        day = evaluate(_raw(source, datetime(2026, 9, 20, tzinfo=timezone.utc),
                            publication_precision="day"), now=NOW)
        exact = evaluate(_raw(source, NOW, publication_precision="exact"), now=NOW)
        assert day.decision == "fresh"
        assert exact.reason == "precision_mismatch"


def test_high_traffic_exact_and_day_rows_share_the_12_hour_window():
    day = evaluate(_raw("indeed.com", datetime(2026, 9, 20, 5, tzinfo=timezone.utc),
                        publication_precision="day", source_posted_value="rounded 05:00"), now=NOW)
    exact = evaluate(_raw("indeed.com", NOW - timedelta(hours=2),
                          publication_precision="exact"), now=NOW)
    assert day.decision == exact.decision == "fresh"
    assert day.deliverable_until == datetime(2026, 9, 20, 12, tzinfo=timezone.utc)
    assert exact.deliverable_until == NOW + timedelta(hours=10)
    assert day.source_posted_value == "rounded 05:00"


def test_rounded_day_clock_later_today_is_not_a_future_posting():
    early = datetime(2026, 9, 20, 1, tzinfo=timezone.utc)
    facts = evaluate(_raw("indeed.com", datetime(2026, 9, 20, 5, tzinfo=timezone.utc),
                          publication_precision="day"), now=early)
    assert facts.decision == "fresh"
    assert facts.published_time == datetime(2026, 9, 20, tzinfo=timezone.utc)


def test_relative_hour_has_a_conservative_boundary_and_native_clocks_reject_it():
    facts = evaluate(_raw("linkedin.com", NOW - timedelta(hours=4),
                          publication_precision="hour"), now=NOW)
    assert facts.decision == "fresh"
    assert facts.deliverable_until == NOW + timedelta(hours=7)
    assert evaluate(_raw("naukri.com", NOW, publication_precision="hour"), now=NOW).reason == "precision_mismatch"


def test_precision_is_taken_from_the_source_value_before_datetime_conversion():
    assert precision_from_source_value("2026-09-20") == "day"
    assert precision_from_source_value("2026-09-20T10:12:00Z") == "exact"
    assert precision_from_source_value("4 hours ago") == "hour"
    assert precision_from_source_value("3 days ago") == "day"
    assert precision_from_source_value(1789899120000) == "exact"
    assert precision_from_source_value(None) == "unknown"


def test_older_linkedin_detail_queue_row_is_classified_on_replay():
    from src.adapters.jobspy import JobSpyAdapter
    row = {"title": "Engineer", "url": "https://linkedin.com/jobs/view/123",
           "src": "linkedin", "published": NOW - timedelta(hours=4),
           "posted_text": "4 hours ago"}
    raw = JobSpyAdapter()._to_raw(row)
    assert raw.publication_precision == "hour"
    assert raw.source_posted_value == "4 hours ago"
    assert evaluate(raw, now=NOW).decision == "fresh"


def test_missing_and_materially_future_dates_fail_closed():
    assert evaluate(_raw("greenhouse.io", None), now=NOW).decision == "no_date"
    assert evaluate(_raw("greenhouse.io", NOW + timedelta(hours=1)), now=NOW).reason == "future"


def test_naukri_clock_is_labelled_activity_not_first_publication():
    facts = evaluate(_raw("naukri.com", NOW - timedelta(hours=2)), now=NOW)
    assert facts.freshness_basis == "source_activity"
    assert facts.source_activity_at is not None
    assert facts.first_published_at is None
    assert facts.freshness_policy == "naukri-activity-12h"
    assert facts.deliverable_until == NOW + timedelta(hours=10)
    assert facts.freshness_policy_version == POLICY_VERSION == "job-freshness/v3"


def test_ats_calendar_day_policy_stays_48_hours():
    facts = evaluate(_raw("myworkdayjobs.com", datetime(2026, 9, 19, tzinfo=timezone.utc),
                          publication_precision="day"), now=NOW)
    assert facts.freshness_policy == "calendar-day-48h"
    assert facts.deliverable_until == datetime(2026, 9, 21, tzinfo=timezone.utc)


def test_delivery_compatibility_clamps_only_old_high_traffic_rows():
    jobs = mongomock.MongoClient().db.jobs
    jobs.insert_many([
        {"_id": "old-linkedin-exact-stale", "source": "linkedin.com",
         "freshness_policy_version": "job-freshness/v2", "publication_precision": "exact",
         "published_time": NOW - timedelta(hours=13),
         "deliverable_until": NOW + timedelta(hours=11)},
        {"_id": "old-linkedin-exact-fresh", "source": "linkedin.com",
         "freshness_policy_version": "job-freshness/v2", "publication_precision": "exact",
         "published_time": NOW - timedelta(hours=11),
         "deliverable_until": NOW + timedelta(hours=13)},
        {"_id": "old-linkedin-hour-stale", "source": "linkedin.com",
         "freshness_policy_version": "job-freshness/v2", "publication_precision": "hour",
         "published_time": NOW - timedelta(hours=11, minutes=30),
         "deliverable_until": NOW + timedelta(hours=11, minutes=30)},
        {"_id": "old-ats", "source": "myworkdayjobs.com",
         "freshness_policy_version": "job-freshness/v2", "publication_precision": "day",
         "published_time": NOW - timedelta(hours=30),
         "deliverable_until": NOW + timedelta(hours=18)},
        {"_id": "legacy-other", "source": "internshala.com",
         "published_time": NOW - timedelta(hours=23)},
    ])

    query = {"$or": delivery_compatibility_branches(NOW, NOW - timedelta(hours=24))}
    assert {row["_id"] for row in jobs.find(query)} == {
        "old-linkedin-exact-fresh", "old-ats", "legacy-other",
    }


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
    assert facts.freshness_basis == "source_created"
    assert facts.first_published_at is None
    assert facts.source_refreshed_at == refreshed
