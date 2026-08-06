"""The boot config report: every switch is named, and every value says where it came from.

Why this is tested rather than trusted. The report exists because a switch flipped in the OCI
Vault bundle produced no visible signal anywhere — the deploy went green, the health gate
passed, and the only way to learn whether the value had arrived was to wait for logs to reach
Loki. A report that quietly omits a switch would rebuild exactly that blind spot, so the
coverage test below reads the switch list straight out of `config.py` and fails if the two
ever drift apart.
"""
import io
import re

import pytest
from prometheus_client import REGISTRY

from src import metrics
from src.config_report import (OTHER_SWITCHES, SOURCE_SWITCHES, origin, render_text,
                               switch_rows)

# Every name config.py declares with _flag() — i.e. every ON/OFF switch that exists.
_SRC = io.open("src/config.py", encoding="utf-8").read()
DECLARED_SWITCHES = set(re.findall(r'_flag\(\s*"([A-Z0-9_]+)"', _SRC))

REPORTED_SWITCHES = {n for pair in SOURCE_SWITCHES for n in pair} | set(OTHER_SWITCHES)


class TestEverySwitchIsReported:
    def test_no_switch_is_missing_from_the_report(self):
        missing = DECLARED_SWITCHES - REPORTED_SWITCHES
        assert not missing, (
            f"{sorted(missing)} are declared with _flag() but never reported. An unreported "
            f"switch is invisible after a deploy, which is the whole failure this report exists "
            f"to remove — add it to SOURCE_SWITCHES or OTHER_SWITCHES in src/config_report.py.")

    def test_the_report_invents_no_switch(self):
        extra = REPORTED_SWITCHES - DECLARED_SWITCHES
        assert not extra, (
            f"{sorted(extra)} are reported but not declared with _flag() in config.py. A name "
            f"that is not read from the environment cannot honestly carry an origin.")

    def test_development_mode_is_reported_first(self):
        """It decides whether Vault is read at all and which credentials are selected, so
        every row below it is conditional on this one."""
        assert switch_rows()[0][0] == "DEVELOPMENT_MODE"

    def test_rows_cover_every_switch_plus_development_mode(self):
        names = {name for name, _, _ in switch_rows()}
        assert names == REPORTED_SWITCHES | {"DEVELOPMENT_MODE"}


class TestOriginNamesTheLayerThatSuppliedTheValue:
    def test_vault_wins_when_the_bundle_injected_the_key(self, monkeypatch):
        """`vault` is the answer to the question the report was built for. It may only appear
        when load_oci_secrets() actually put that key in VAULT_KEYS on this boot."""
        monkeypatch.setattr("src.config_report.VAULT_KEYS", {"NICHE_ENABLED"})
        monkeypatch.setenv("NICHE_ENABLED", "1")
        assert origin("NICHE_ENABLED") == "vault"

    def test_env_when_the_environment_carried_it_without_vault(self, monkeypatch):
        monkeypatch.setattr("src.config_report.VAULT_KEYS", set())
        monkeypatch.setenv("NICHE_ENABLED", "1")
        assert origin("NICHE_ENABLED") == "env"

    def test_default_when_nothing_set_it(self, monkeypatch):
        monkeypatch.setattr("src.config_report.VAULT_KEYS", set())
        monkeypatch.delenv("NICHE_ENABLED", raising=False)
        assert origin("NICHE_ENABLED") == "default"

    def test_an_empty_string_still_counts_as_set(self, monkeypatch):
        """A blank line in the Vault bundle yields a SET-BUT-EMPTY var. `_flag` reads that as
        off, and the report must say the environment supplied it rather than blaming the
        default — otherwise a typo in the bundle looks like an untouched setting."""
        monkeypatch.setattr("src.config_report.VAULT_KEYS", set())
        monkeypatch.setenv("NICHE_ENABLED", "")
        assert origin("NICHE_ENABLED") == "env"


class TestTheReportLeaksNothing:
    def test_no_secret_name_appears(self):
        """The rendered text goes straight into a public CI log."""
        text = render_text()
        for secret in ("MONGO_URI", "TELEGRAM_BOT_TOKEN", "WORKER_API_KEY", "GROQ_API_KEYS",
                       "GEMINI_API_KEYS", "QDRANT_API_KEY", "PROXY_URL_1", "PROXY_URL_2",
                       "BOT_SERVICE_URL", "OCI_SECRET_ID"):
            assert secret not in text

    def test_every_row_is_a_bool_never_a_raw_value(self):
        for _name, on, _src in switch_rows():
            assert isinstance(on, bool)


class TestRendering:
    def test_shows_both_states_and_the_origin(self):
        text = render_text([("A_ENABLED", True, "vault"), ("B_ENABLED", False, "default")])
        assert "A_ENABLED" in text and "ON" in text
        assert "B_ENABLED" in text and "off" in text
        assert "(vault)" in text and "(default)" in text

    def test_counts_on_and_off(self):
        text = render_text([("A", True, "env"), ("B", False, "env"), ("C", False, "env")])
        assert "1 on / 2 off" in text


class TestGauges:
    def test_off_is_published_as_zero_not_omitted(self):
        """The point of the metric: an absent series looks identical to a source that is on but
        silently broken, so OFF has to be a real 0."""
        metrics.publish_config_flags([("TEST_OFF_FLAG", False, "default")])
        assert REGISTRY.get_sample_value(
            "feed_config_flag", {"flag": "TEST_OFF_FLAG", "origin": "default"}) == 0

    def test_on_is_one_and_carries_its_origin(self):
        metrics.publish_config_flags([("TEST_ON_FLAG", True, "vault")])
        assert REGISTRY.get_sample_value(
            "feed_config_flag", {"flag": "TEST_ON_FLAG", "origin": "vault"}) == 1

    def test_publishing_the_real_rows_never_raises(self):
        metrics.publish_config_flags(switch_rows())
