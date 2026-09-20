import pytest

from tools import compare_discovery_coverage as tool


def test_execute_is_a_required_network_safety_latch(monkeypatch):
    called = []
    monkeypatch.setattr(tool, "run", lambda args: called.append(args))
    with pytest.raises(SystemExit) as exc:
        tool.main(["--path", "indeed"])
    assert exc.value.code == 2
    assert called == []


def test_proxy_is_required_for_a_proxied_board_unless_direct_is_explicit():
    args = tool._parser().parse_args(["--path", "linkedin", "--execute"])
    args.proxy_url = None
    with pytest.raises(ValueError, match="proxy"):
        tool.run(args)


def test_request_count_includes_search_and_detail_calls():
    assert tool._request_count({"pages": 3, "detail_calls": 4}) == 7


def test_residual_rotation_arguments_are_bounded_by_the_runner():
    args = tool._parser().parse_args([
        "--path", "indeed", "--execute", "--residual-offset", "12",
        "--residual-limit", "6"])
    assert args.residual_offset == 12 and args.residual_limit == 6


def test_comparator_disables_linkedin_detail_fetches(monkeypatch):
    captured = {}

    def fetch(target, filter_new, **kwargs):
        captured.update(kwargs)
        return [{"title": "Backend Engineer", "url": "https://example/jobs/1"}], {
            "pages": 1, "detail_calls": 0, "verdict": "ok"}

    from src.sources import jobspy
    monkeypatch.setattr(jobspy, "fetch_target", fetch)
    _rows, meta = tool._fetch_jobspy(
        {"kind": "linkedin"}, proxy_url="proxy", results=10, hours=6)
    assert captured["detail_budget"] == 0
    assert meta["requests"] == 1


def test_invalid_measurement_returns_a_failing_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(tool, "run", lambda args: {"measurement_valid": False})
    assert tool.main(["--path", "indeed", "--execute"]) == 1
    assert '"measurement_valid": false' in capsys.readouterr().out
