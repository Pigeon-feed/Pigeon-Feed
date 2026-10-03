from src.sources.description_capabilities import (
    DESCRIPTION_CAPABILITIES,
    INLINE,
    SELECTIVE_DETAIL,
    TITLE_ONLY,
    description_capability,
    title_only_reason,
)


def test_every_scheduled_platform_has_one_explicit_description_capability():
    assert DESCRIPTION_CAPABILITIES == {
        "lever": INLINE,
        "ashby": INLINE,
        "indeed": INLINE,
        "naukri": INLINE,
        "unstop": INLINE,
        "cutshort": INLINE,
        "wellfound": INLINE,
        "keka": INLINE,
        "zoho": INLINE,
        "greythr": INLINE,
        "internshala": INLINE,
        "trakstar": INLINE,
        "hirebridge": INLINE,
        "greenhouse": SELECTIVE_DETAIL,
        "smartrecruiters": SELECTIVE_DETAIL,
        "workable": SELECTIVE_DETAIL,
        "workday": SELECTIVE_DETAIL,
        "linkedin": SELECTIVE_DETAIL,
        "breezy": SELECTIVE_DETAIL,
        "oracle": SELECTIVE_DETAIL,
        "icims": SELECTIVE_DETAIL,
        "taleo": SELECTIVE_DETAIL,
        "zappyhire": TITLE_ONLY,
    }
    assert len(DESCRIPTION_CAPABILITIES) == 23


def test_unknown_sources_fail_closed_and_title_only_reason_is_bounded():
    try:
        description_capability("new-platform")
    except KeyError:
        pass
    else:  # pragma: no cover - a silent default is exactly what this contract forbids
        raise AssertionError("unknown platform silently acquired a capability")
    assert title_only_reason("zappyhire") == "source_has_no_description_endpoint"
    assert len(title_only_reason("zappyhire")) <= 96
