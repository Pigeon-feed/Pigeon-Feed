"""The environment/constant split in src/config.py.

The rule: if a setting differs between one deployment and the next it is an environment
variable; if it describes how the code behaves it is a constant.

Only three kinds stay in the environment — secrets, per-host addresses, and the ON/OFF
switches. Switches specifically, because they are how one server runs the browser sources
while another runs everything else.

Why a test guards this. Tuning values used to be env vars too, and `.env` plus the OCI Vault
bundle pinned the old board pacing — so editing the defaults in config.py changed nothing in
production and nothing said so. A constant cannot be silently overridden, and this test stops
one drifting back into `os.getenv`.
"""
import io
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from src.config import Config

_SRC = io.open("src/config.py", encoding="utf-8").read()

# Every name config.py still reads from the environment.
ENV_NAMES = set()
ENV_NAMES |= set(re.findall(r'os\.getenv\(\s*"([A-Z0-9_]+)"', _SRC))
ENV_NAMES |= set(re.findall(r'_flag\(\s*"([A-Z0-9_]+)"', _SRC))
ENV_NAMES |= set(re.findall(r'_int_env\(\s*"([A-Z0-9_]+)"', _SRC))
for _a, _b in re.findall(r'_secret\(\s*"([A-Z0-9_]+)"\s*,\s*"([A-Z0-9_]+)"', _SRC):
    ENV_NAMES |= {_a, _b}
# The conditional credential form: os.getenv("X_DEV" if _DEV else "X")
ENV_NAMES |= set(re.findall(r'else\s+"([A-Z0-9_]+)"\s*\)', _SRC))

SWITCHES = [
    "ATS_INGESTER_ENABLED", "ATS_DELIVER", "WORKDAY_ENABLED", "WORKDAY_DELIVER",
    "NICHE_ENABLED", "NICHE_DELIVER", "JOBSPY_ENABLED", "JOBSPY_DELIVER",
    "WELLFOUND_ENABLED", "WELLFOUND_DELIVER",
    "RSS_ENABLED", "DELIVERY_ENABLED", "CAPACITY_ALERT_ENABLED",
    "FRESH_MODE", "ARCHIVE_ENABLED", "LISTING_BACKUP_ENABLED",
]

# Tuning values that MUST NOT be readable from the environment.
CONSTANTS = [
    "MAX_DELIVER_AGE_HOURS", "DELIVERY_MAX_PER_RUN", "DELIVERY_PACE_SECONDS",
    "ATS_TICK_MINUTES", "ATS_MAX_BOARDS_PER_RUN", "ATS_FETCH_WORKERS",
    "WORKDAY_TICK_MINUTES", "WORKDAY_MAX_BOARDS_PER_RUN", "WORKDAY_FETCH_WORKERS",
    "NICHE_TICK_MINUTES", "NICHE_MAX_TARGETS_PER_TICK", "NICHE_CUTSHORT_DETAIL_PER_TICK",
    "JOBSPY_TICK_MINUTES", "JOBSPY_HOURS_OLD", "SOURCE_MISFIRE_GRACE_CYCLES",
    "LISTING_TIER_HOT_H", "LISTING_TIER_FAST_H", "LISTING_TIER_MEDIUM_H",
    "LISTING_TIER_SLOW_H", "LISTING_TIER_FLOOR_H", "LISTING_SEED_WINDOW_S",
    "LISTING_SEEN_TTL_DAYS", "LISTING_MAX_RESOLVE_ATTEMPTS", "NICHE_ZERO_NEW_ALERT_HOURS",
    "POLL_FAST_H", "POLL_MEDIUM_H", "POLL_SLOW_H", "POLL_FLOOR_H", "POLL_NEW_H",
    "POLL_DORMANT_H", "POLL_PROBATION_CHECKS", "POLL_MAX_BOARD_FAILURES",
    "REGISTRY_RECONCILE_H", "REGISTRY_SEED_SPREAD_H",
    "ATS_ENUM_CAP", "WORKDAY_ENUM_CAP", "ATS_MAX_PAGES_PER_BOARD", "ATS_SR_COUNTRY",
    "ATS_SR_MAX_DETAIL_FETCHES", "NICHE_UNSTOP_MAX_PAGES", "NICHE_INTERNSHALA_MAX_PAGES",
    "NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES", "LEDGER_GAP_DAYS",
    "SOURCE_LISTING_TTL_DAYS", "LISTING_UNPROCESSED_TTL_DAYS", "ARCHIVE_DEDUP_DAYS",
    "ARCHIVE_FILE_HOURS", "ARCHIVE_RETRY_MAX_MB", "ARCHIVE_UPLOAD_ALERT_HOURS",
    "ARCHIVE_MAX_LOCAL_MB",
    "ARCHIVE_PREFIX",
    "LISTING_BACKUP_PREFIX", "OCI_BUCKET_NAME", "OCI_OBJECT_NAMESPACE",
    "CIRCUIT_FAIL_THRESHOLD", "CIRCUIT_COOLDOWN_MINUTES", "CAPACITY_LIMIT_MB",
    "CAPACITY_ALERT_JOBS_PER_DAY", "CAPACITY_ALERT_PROJECTED_PCT", "CAPACITY_CHECK_H",
]


class TestTuningValuesAreConstants:
    @pytest.mark.parametrize("name", CONSTANTS)
    def test_not_read_from_the_environment(self, name):
        assert name not in ENV_NAMES, (
            f"{name} is a tuning value and must be a plain constant. An env var can be pinned "
            f"in .env or the Vault bundle, which silently overrides the value in git.")

    @pytest.mark.parametrize("name", CONSTANTS)
    def test_still_exists_on_config(self, name):
        assert hasattr(Config, name)

    def test_an_env_var_cannot_override_a_constant(self):
        """The actual guarantee, checked without replacing Config in this pytest process."""
        env = os.environ.copy()
        env["ATS_MAX_BOARDS_PER_RUN"] = "9999"
        env["MAX_DELIVER_AGE_HOURS"] = "9999"
        code = (
            "from src.config import Config\n"
            "assert Config.ATS_MAX_BOARDS_PER_RUN == 80\n"
            "assert Config.MAX_DELIVER_AGE_HOURS == 24\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


class TestSwitchesStayInTheEnvironment:
    @pytest.mark.parametrize("name", SWITCHES)
    def test_switch_is_env_readable(self, name):
        assert name in ENV_NAMES, (
            f"{name} is a switch. Switches are how one server runs the browser sources while "
            f"another runs everything else, so they have to stay environment-settable.")

    @pytest.mark.parametrize("name", SWITCHES)
    def test_switch_is_a_bool(self, name):
        assert isinstance(getattr(Config, name), bool)

    @pytest.mark.parametrize("name", SWITCHES)
    def test_declared_default(self, name):
        """A fresh boot must fetch nothing and deliver nothing until a flag is explicitly
        flipped. Read the DECLARED default out of the source rather than reloading the module:
        a reload re-runs load_dotenv(), which repopulates the developer's own .env and would
        make this pass or fail depending on whose machine it ran on.

        RSS_ENABLED, CAPACITY_ALERT_ENABLED, FRESH_MODE, ARCHIVE_ENABLED and
        LISTING_BACKUP_ENABLED are the documented on-by-default exceptions; every other
        source switch must be off.
        """
        on_by_default = {"RSS_ENABLED", "CAPACITY_ALERT_ENABLED", "FRESH_MODE",
                         "ARCHIVE_ENABLED", "LISTING_BACKUP_ENABLED"}
        m = re.search(rf'_flag\(\s*"{name}"\s*(?:,\s*"([01])")?\s*\)', _SRC)
        assert m, f"{name} is not declared with _flag()"
        declared_on = m.group(1) == "1"
        assert declared_on is (name in on_by_default), (
            f"{name} default is {'ON' if declared_on else 'OFF'}; "
            f"every source switch must default OFF")


class TestSecretsAndDeploymentStayInTheEnvironment:
    @pytest.mark.parametrize("name", [
        "MONGO_URI", "TELEGRAM_BOT_TOKEN", "WORKER_API_KEY", "BOT_SERVICE_URL",
        "QDRANT_API_KEY", "GROQ_API_KEYS", "GEMINI_API_KEYS",
    ])
    def test_secret_is_env_readable(self, name):
        assert name in ENV_NAMES, "credentials can never be constants"

    @pytest.mark.parametrize("name", ["REGISTRY_DB_PATH", "METRICS_PORT", "LISTING_DB_PATH",
                                      "ARCHIVE_DIR"])
    def test_per_host_setting_is_env_readable(self, name):
        assert name in ENV_NAMES, "these genuinely differ between machines"

    def test_dev_variants_exist_for_every_credential(self):
        for prod, dev in re.findall(r'_secret\(\s*"([A-Z0-9_]+)"\s*,\s*"([A-Z0-9_]+)"', _SRC):
            assert dev.endswith("_DEV"), f"{prod} dev variant should be *_DEV, got {dev}"


def test_the_bot_address_is_used_without_a_trailing_slash(monkeypatch):
    """The feed appends "/api/v1/job-alerts". A stored trailing slash made that "//api/..." and
    the bot answered 405 to every push (2026-10-08)."""
    from src import config
    from src.delivery import bot_client

    assert config._base_url("https://bot.example/") == "https://bot.example"
    assert config._base_url(" https://bot.example// ") == "https://bot.example"
    assert config._base_url("https://bot.example") == "https://bot.example"
    assert config._base_url("") is None and config._base_url(None) is None

    posted = []

    class Response:
        status_code = 200
        text = "{}"

        def json(self):
            return {"intake_protocol": 2, "accepted_ids": ["1"]}

    def post(url, **_kwargs):
        posted.append(url)
        return Response()

    # `bot_client.Config`, not `config.Config`: other tests in this file reload `src.config`,
    # and the client keeps the class it imported.
    monkeypatch.setattr(bot_client.Config, "BOT_SERVICE_URL",
                        config._base_url("https://bot.example/"))
    monkeypatch.setattr(bot_client.Config, "WORKER_API_KEY", "k", raising=False)
    monkeypatch.setattr("curl_cffi.requests.post", post)
    client = bot_client.BotClient()
    assert client.post_job_alerts([{"id": "1"}])[0] is True
    assert client.post_job_alert({"id": "1"}) is True
    assert posted == ["https://bot.example/api/v1/job-alerts",
                      "https://bot.example/api/v1/job-alert"]
