import os
import json
import base64
from dotenv import load_dotenv
import logging
import random
import threading
# --- NEW IMPORT ---
from pythonjsonlogger import jsonlogger
import sys

load_dotenv()

def load_oci_secrets():
    """Fetches JSON secret from OCI Vault and injects into environment."""
    if os.getenv("DEVELOPMENT_MODE") == "1":
        print("Development mode detected; skipping OCI secrets load.")
        return

        
    secret_id = os.getenv("OCI_SECRET_ID")
    if not secret_id or secret_id.strip() == "" or secret_id == None:
        print("No OCI_SECRET_ID found; skipping OCI secrets load.")
        return
    
    try:
        import oci
        # Use Instance Principal for Auth (No keys needed on disk)
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        client = oci.secrets.SecretsClient({}, signer=signer)
        
        response = client.get_secret_bundle(secret_id)
        base64_payload = response.data.secret_bundle_content.content
        secret_str = base64.b64decode(base64_payload).decode('utf-8')
        
        try:
            # 1. Try parsing as JSON first
            secrets_dict = json.loads(secret_str)
            print("OCI Secret format detected: JSON")
        except json.JSONDecodeError:
            # 2. If JSON fails, assume it's KEY=VALUE (.env format)
            print("OCI Secret format detected: KEY=VALUE (parsing as .env)")
            secrets_dict = {}
            # simple parsing of KEY=VALUE lines
            for line in secret_str.splitlines():
                if '=' in line and not line.startswith('#'):
                    key, value = line.split('=', 1)
                    # Remove surrounding quotes if present
                    secrets_dict[key.strip()] = value.strip().strip("'").strip('"')

        # Inject into environment
        count = 0
        for key, value in secrets_dict.items():
            os.environ[key] = str(value)
            count += 1
        
        print(f"Successfully loaded {count} secrets from OCI Vault.")
    except Exception as e:
        print(f"Failed to load OCI secrets: {e}. Falling back to local env.")
        
load_oci_secrets()


def _int_env(name, default):
    """int(os.getenv(name, default)) crashes when the var is SET-BUT-EMPTY (getenv
    returns '' not the default). Treat empty/blank/garbage as the default."""
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else int(default)
    except (TypeError, ValueError):
        return int(default)


def _float_env(name, default):
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else float(default)
    except (TypeError, ValueError):
        return float(default)


# A lock to ensure that the key index is updated atomically in a multi-threaded environment.
key_lock = threading.Lock()

def _csv_keys(raw):
    """Split a comma-separated key list, dropping blanks.

    `[k.strip() for k in raw.split(",")]` kept every empty slot, so `GROQ_API_KEYS=" "`
    became `[""]` and `"k1,,k2"` became `["k1", "", "k2"]`. Both are TRUTHY lists, so the
    round-robin happily handed out an empty key and those calls 401'd -- silently, because
    every LLM call site is fail-open (returns None on error). A trailing comma in the .env
    was enough to poison one call in N.
    """
    return [k.strip() for k in (raw or "").split(",") if k.strip()]


class Config:
    # --- UPDATED: GROQ KEYS SETUP ---
    _groq_keys_str = os.getenv("GROQ_API_KEYS" if os.getenv("DEVELOPMENT_MODE") != "1" else "GROQ_API_KEY_DEV")
    GROQ_API_KEYS = _csv_keys(_groq_keys_str)
    # Initialize the index for the current Groq API key.
    _current_groq_key_index = 0

    # --- GEMINI KEYS SETUP ---
    GEMINI_API_KEY_DIGEST = os.getenv("GEMINI_API_KEY_DIGEST") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    GEMINI_API_KEY_FINAL_SUMMARIZER = os.getenv("GEMINI_API_KEY_FINAL_SUMMARIZER") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    _api_keys_str = os.getenv("GEMINI_API_KEYS") if os.getenv("DEVELOPMENT_MODE") != "1" else os.getenv("GEMINI_API_KEY_DEV")
    GEMINI_API_KEYS = _csv_keys(_api_keys_str)

    # Initialize the index for the current Gemini API key.
    _current_api_key_index = 0

    FORCE_CHECK_ALL = 0
    MONGO_URI = (
        os.getenv("MONGO_URI_DEV")
        if os.getenv("DEVELOPMENT_MODE") == "1"
        else os.getenv("MONGO_URI")
    )
    TELEGRAM_BOT_TOKEN = (
        os.getenv("TELEGRAM_BOT_TOKEN_DEV")
        if os.getenv("DEVELOPMENT_MODE") == "1"
        else os.getenv("TELEGRAM_BOT_TOKEN")
    )
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
    
    BOT_SERVICE_URL = os.getenv("BOT_SERVICE_URL_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("BOT_SERVICE_URL")
    WORKER_API_KEY = os.getenv("WORKER_API_KEY_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("WORKER_API_KEY")
    
    QDRANT_URL = os.getenv("QDRANT_URL", "https://YOUR-CLUSTER.cloud.qdrant.io")
    QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
    
    PIGEON_CLAW_API_URL = os.getenv("PIGEON_CLAW_API_URL_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("PIGEON_CLAW_API_URL")
    PIGEON_CLAW_API_KEY = os.getenv("PIGEON_CLAW_API_KEY_DEV") if os.getenv("DEVELOPMENT_MODE") == "1" else os.getenv("PIGEON_CLAW_API_KEY")

    # --- ATS Ingester (T2 direct-from-company-careers supply). Both default OFF. ---
    ATS_INGESTER_ENABLED = os.getenv("ATS_INGESTER_ENABLED", "0") == "1"  # run the scheduled jobs at all
    ATS_DELIVER = os.getenv("ATS_DELIVER", "0") == "1"                    # push ingested jobs to real users
    # slugs enumerated per host from Common Crawl during registry refresh. Higher =
    # more boards discovered = more India jobs, but slower/heavier. Tune on server.
    ATS_ENUM_CAP = _int_env("ATS_ENUM_CAP", 2500)

    # --- JobSpy Ingester (T1 volume: Indeed/Naukri/LinkedIn India). Default OFF. ---
    JOBSPY_ENABLED = os.getenv("JOBSPY_ENABLED", "0") == "1"
    JOBSPY_DELIVER = os.getenv("JOBSPY_DELIVER", "0") == "1"
    # residential proxies ("user:pass@host:port", comma-separated) — REQUIRED to
    # unlock Naukri (recaptcha) + LinkedIn (rate-limit). Indeed works without them.
    _jobspy_proxies = os.getenv("JOBSPY_PROXIES")
    JOBSPY_PROXIES = [p.strip() for p in _jobspy_proxies.split(",")] if _jobspy_proxies else None

    # --- Niche India sources (Unstop / Cutshort / Internshala). Default OFF. ---
    NICHE_ENABLED = os.getenv("NICHE_ENABLED", "0") == "1"
    NICHE_DELIVER = os.getenv("NICHE_DELIVER", "0") == "1"
    # None of the three listings is recency-sorted and none accepts a sort parameter (verified
    # against the live APIs), so a shallow read CANNOT see new postings however often it runs --
    # a job can sit on a page we never reach. Both corpora are small (~1.8k each), so the fetchers
    # walk the whole listing and let the seen_jobs ledger absorb the repeats. These caps are
    # safety rails against an unbounded loop, not a tuning knob for coverage.
    # Unstop reports `last_page` (observed 34 for jobs, 26 for internships) and the fetcher stops
    # there, so this rail is never normally reached.
    NICHE_UNSTOP_MAX_PAGES = _int_env("NICHE_UNSTOP_MAX_PAGES", 40)
    # Internshala reports no page count, so the rail is what actually bounds the walk. Five of the
    # six tech categories end by page 15; `it-jobs` is a broad bucket that runs past 120 pages
    # (4,800+ postings). Sampling it by depth showed jobs posted in the last 24h spread evenly to
    # ~page 80 (p1:5, p40:5, p80:4 of 40) and then drying up (p120:0) -- there IS no recency order
    # to exploit, so depth is the only way to reach a new posting, but the far tail is dead weight.
    # 100 covers every category in full plus the fresh-bearing part of it-jobs. `niche_truncated`
    # is logged whenever this rail is what stopped a walk, so a wrong value is visible, not silent.
    NICHE_INTERNSHALA_MAX_PAGES = _int_env("NICHE_INTERNSHALA_MAX_PAGES", 100)
    # Internshala's /internships/ tree is a separate corpus from /jobs/ above and behaves
    # oppositely. Measured the same day: /jobs/ pages held 10-12% of postings under 24h,
    # /internships/ pages 52-76%. And unlike /jobs/ it IS recency-ordered (page 1 median age
    # 1 day, page 5 -> 6 days, page 10 -> 14 days, exhausted by page 20).
    # NOTE this is now a DISCOVERY rail, not a walk depth: the tier policy is what keeps the
    # deep pages cheap (they earn the 24h floor within a few quiet visits, ~1 fetch/day each),
    # so the rail only has to sit above the tree's real end for the queue to find it.
    NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES = _int_env("NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES", 20)

    # --- Niche pacing: how much of the listing queue one tick drains ---
    # The niche adapter no longer walks the listings on an alarm; it drains a few targets from
    # the durable SQLite queue every NICHE_TICK_MINUTES. Sizing, from measured page counts:
    # Unstop 64 pages + Internshala /jobs/ ~137 + /internships/ ~150 + Cutshort 18 = ~370
    # targets. Holding the unordered listings at the 2h tier and the internship front pages at
    # 1h works out to ~4,000 requests/day, i.e. ~2.8/minute -- against the same coverage
    # arriving today as twelve ~400-request bursts. 8 per tick on a 2-minute tick is 5,760/day
    # of capacity, leaving headroom for a backlog to drain without ever bursting.
    NICHE_TICK_MINUTES = _float_env("NICHE_TICK_MINUTES", 2.0)
    NICHE_MAX_TARGETS_PER_TICK = _int_env("NICHE_MAX_TARGETS_PER_TICK", 8)
    # Cutshort's date lives on each job's own page, so it costs one GET per job. Spread over
    # the day this is ~2,000 details/day of capacity, far more than the platform produces --
    # and unlike the old rotating window it is spent ONLY on jobs whose date we do not have.
    NICHE_CUTSHORT_DETAIL_PER_TICK = _int_env("NICHE_CUTSHORT_DETAIL_PER_TICK", 3)

    # --- Listing queue + seen-URL cache (shared by any aggregator source) ---
    # Pace queues. `floor` is a hard product requirement, not a tuning knob: every listing page
    # is fetched at least once a day whatever its history, which also means the seen-cache can
    # never permanently hide a page from us.
    LISTING_TIER_HOT_H = _float_env("LISTING_TIER_HOT_H", 1.0)
    LISTING_TIER_FAST_H = _float_env("LISTING_TIER_FAST_H", 2.0)
    LISTING_TIER_MEDIUM_H = _float_env("LISTING_TIER_MEDIUM_H", 4.0)
    LISTING_TIER_SLOW_H = _float_env("LISTING_TIER_SLOW_H", 8.0)
    LISTING_TIER_FLOOR_H = _float_env("LISTING_TIER_FLOOR_H", 24.0)
    # Cold-start spread: a freshly seeded queue would otherwise come due all at once.
    LISTING_SEED_WINDOW_S = _int_env("LISTING_SEED_WINDOW_S", 1800)
    # Deliberately SHORTER than the 10-day Mongo retention. Re-processing a still-listed job
    # while its document exists is a no-op (`add_jobs` uses `$setOnInsert`), so a weekly
    # re-parse costs almost nothing and buys two things: edits to a live posting get picked up,
    # and the cache can never drift permanently out of step with the collection.
    LISTING_SEEN_TTL_DAYS = _int_env("LISTING_SEEN_TTL_DAYS", 7)
    # How many times a two-step row may fail its second fetch before we stop trying. Guards the
    # per-tick detail budget: without a cap, a row that can never resolve is retried forever and
    # (being the oldest) crowds out every newly discovered job.
    LISTING_MAX_RESOLVE_ATTEMPTS = _int_env("LISTING_MAX_RESOLVE_ATTEMPTS", 3)
    # Consecutive ticks that read listings but found NOTHING new before we warn. This is the
    # only way the seen-cache can fail invisibly -- every fetch succeeds, nothing errors, and
    # the feed silently stops producing -- so it needs its own signal. 120 ticks is ~4 hours at
    # the 2-minute default: long enough that a genuinely quiet spell will not trip it.
    NICHE_ZERO_NEW_ALERT_TICKS = _int_env("NICHE_ZERO_NEW_ALERT_TICKS", 120)

    # --- Naukri browser fetcher (HEADED Chromium; needs xvfb on server). Default OFF. ---
    NAUKRI_ENABLED = os.getenv("NAUKRI_ENABLED", "0") == "1"
    NAUKRI_DELIVER = os.getenv("NAUKRI_DELIVER", "0") == "1"
    NAUKRI_HEADLESS = os.getenv("NAUKRI_HEADLESS", "0") == "1"  # keep 0 — headless is Access-Denied

    # --- Freshness: only NOTIFY users about jobs posted within this window (hours).
    # Jobs older than this are still stored (dedup/corpus) but never pushed — so a
    # deep board backfill of months-old jobs can't spam users. Founder chose 24h.
    MAX_DELIVER_AGE_HOURS = _int_env("MAX_DELIVER_AGE_HOURS", 24)
    # --- Delivery worker (Phase 1): the SINGLE component that pushes processed jobs to the
    # bot. Global kill switch (per-source delivery is gated by the *_DELIVER flags, applied
    # at ingest via the pipeline's `deliverable`). Default OFF. ---
    DELIVERY_ENABLED = os.getenv("DELIVERY_ENABLED", "0") == "1"
    # RSS discovery (Google-Alerts -> pending -> enrichment). Default ON; set RSS_ENABLED=0 to run
    # the STRUCTURED sources only (e.g. an ATS-only run) -- the 6 adapters cover the platforms.
    RSS_ENABLED = os.getenv("RSS_ENABLED", "1") == "1"
    DELIVERY_MAX_PER_RUN = _int_env("DELIVERY_MAX_PER_RUN", 200)
    DELIVERY_PACE_SECONDS = _float_env("DELIVERY_PACE_SECONDS", 0.2)
    # Scheduled runs fetch SHALLOW (newest pages only) so hourly cycles catch new
    # jobs cheaply; set FRESH_MODE=0 for a deep one-off backfill. JobSpy asks its
    # boards only for jobs newer than JOBSPY_HOURS_OLD (its native recency filter).
    FRESH_MODE = os.getenv("FRESH_MODE", "1") == "1"
    JOBSPY_HOURS_OLD = _int_env("JOBSPY_HOURS_OLD", 48)
    # Optional Groq LLM fallback for categorizing titles the rules can't place (novel
    # roles). OFF by default (spares Groq quota shared with the RSS extractor); cached.
    CATEGORY_LLM = os.getenv("CATEGORY_LLM", "0") == "1"

    # --- Wellfound browser fetcher (startup jobs; HEADED + DataDome; needs xvfb). OFF. ---
    WELLFOUND_ENABLED = os.getenv("WELLFOUND_ENABLED", "0") == "1"
    WELLFOUND_DELIVER = os.getenv("WELLFOUND_DELIVER", "0") == "1"

    # --- Workday ingester (MNC/GCC careers via wday/cxs JSON API). Default OFF. ---
    WORKDAY_ENABLED = os.getenv("WORKDAY_ENABLED", "0") == "1"
    WORKDAY_DELIVER = os.getenv("WORKDAY_DELIVER", "0") == "1"
    WORKDAY_ENUM_CAP = _int_env("WORKDAY_ENUM_CAP", 1500)

    # --- Repost / dedup ledger (seen_jobs): gap-aware repost memory that outlives the jobs TTL ---
    # A key seen again within LEDGER_GAP_DAYS = a continuous repost -> dropped (already delivered).
    # Seen again after a longer gap = a new hiring cycle -> re-delivered as fresh (not demoted).
    LEDGER_GAP_DAYS = _int_env("LEDGER_GAP_DAYS", 21)
    SEEN_TTL_DAYS = _int_env("SEEN_TTL_DAYS", 60)   # forget a key not seen for this long

    # --- Scheduler misfire tolerance for the per-source interval jobs ---
    # APScheduler's default misfire_grace_time is 1 SECOND: a run that can't start within a second
    # of its slot (the blocking pool is capped at 3 workers and shared with ats/workday/delivery/
    # embed) is SKIPPED outright, not deferred. That is harmless for the registry-backed sources --
    # their tick is only a "who is due?" pump and `next_poll_at` in SQLite is the durable schedule,
    # so due boards simply get picked up by the next tick. It is NOT harmless for the sources with
    # no per-item poll state (niche/jobspy/naukri/wellfound), where the tick IS the fetch and a
    # skipped tick silently loses that whole window with no catch-up. Expressed as a multiple of
    # the source's own cadence, so "we may start up to one full cycle late, but we do not skip".
    # coalesce=True (APScheduler's default, set explicitly) collapses a backlog into ONE run.
    SOURCE_MISFIRE_GRACE_CYCLES = _float_env("SOURCE_MISFIRE_GRACE_CYCLES", 1.0)

    # --- Phase 3: source circuit breaker (auto-disable a source that keeps failing) ---
    CIRCUIT_FAIL_THRESHOLD = _int_env("CIRCUIT_FAIL_THRESHOLD", 3)    # consecutive failing runs -> open
    CIRCUIT_COOLDOWN_MINUTES = _int_env("CIRCUIT_COOLDOWN_MINUTES", 60)  # how long the breaker stays open
    METRICS_PORT = _int_env("METRICS_PORT", 9109)                    # Prometheus /metrics port (Alloy scrapes it)

    # --- Board registry (local SQLite polling engine; Mongo is the durable catalog) ---
    # The SQLite file holds the board catalog + live polling state (next_poll_at/tier/…).
    # It's the hot read+write path for backoff polling, kept OFF the shared Atlas cluster.
    # MUST live on a Docker volume in prod, else a redeploy wipes it (it re-bootstraps from
    # the Mongo catalog when empty, so that's recoverable — but re-warms the schedule).
    REGISTRY_DB_PATH = os.getenv("REGISTRY_DB_PATH", "data/registry.db")
    # --- Board tick pacing ---
    # These four values used to be 30 min / 800 boards / 32 threads, and that combination is
    # what put the periodic CPU spikes on the server. The board registry already spreads WHICH
    # board is due (next_poll_at + jitter), but a 30-minute tick collects everything that came
    # due in that whole window and fires it at once, which throws the spreading away.
    #
    # It was also permanently saturated. bootstrap_from_mongo inserts boards on the `new` tier
    # (POLL_NEW_H = 3h), so 37,863 boards ask for ~12,600 fetches/hour while the old tick could
    # do 1,600. get_due_boards therefore never returned a partial batch -- every tick took the
    # full 800. It did not occasionally spike; it spiked at maximum, twice an hour, by design.
    #
    # 80 per 2 minutes is the SAME throughput as 800 per 30 minutes, just spread out:
    #   80 x 720 ticks/day = 57,600 board-fetches/day vs 37,863 boards -> 1.5x headroom on the
    #   24h floor (the old 38,400/day left 1.4%, so the floor would have broken silently as the
    #   registry grew). Raise the BATCH if the catalog grows; raising the tick brings the burst
    #   back.
    ATS_TICK_MINUTES = _float_env("ATS_TICK_MINUTES", 2.0)
    ATS_MAX_BOARDS_PER_RUN = _int_env("ATS_MAX_BOARDS_PER_RUN", 80)
    # Workday is 76 boards, not 37k. A longer tick is fine BECAUSE the batch is small -- the
    # burst is batch x concurrency, not the interval.
    WORKDAY_TICK_MINUTES = _float_env("WORKDAY_TICK_MINUTES", 10.0)
    WORKDAY_MAX_BOARDS_PER_RUN = _int_env("WORKDAY_MAX_BOARDS_PER_RUN", 8)
    # Concurrency for the per-board fetch (I/O-bound). Lowered with the batch: peak concurrent
    # requests across both sources drops from 56 to about 12, which is what the server feels.
    ATS_FETCH_WORKERS = _int_env("ATS_FETCH_WORKERS", 8)
    WORKDAY_FETCH_WORKERS = _int_env("WORKDAY_FETCH_WORKERS", 4)
    # Not yet queue-backed. Keeps a whole-run cadence until it is hardened and its queries
    # become queue targets (one target per term x location).
    JOBSPY_TICK_MINUTES = _float_env("JOBSPY_TICK_MINUTES", 60.0)
    # Per-board posting pagination. Several ATS APIs cap a single response (SmartRecruiters
    # 100/page, Zappyhire 50/page); without an offset loop a big board is silently truncated.
    # These bound the loop so one huge board can't dominate a run.
    ATS_MAX_PAGES_PER_BOARD = _int_env("ATS_MAX_PAGES_PER_BOARD", 30)
    # SmartRecruiters server-side India scope. "in" makes the API return only India postings,
    # so we page ~670 instead of ~5,700 on a big board. "" = fetch unscoped and let the
    # adapter's is_india() filter it (complete, but far more requests).
    ATS_SR_COUNTRY = os.getenv("ATS_SR_COUNTRY", "in")
    # Cap the SmartRecruiters per-posting JD detail GET (the N+1). Pagination raised the
    # India yield per board from ~3 to ~170, and each detail GET sleeps 0.2-0.6s serially.
    # Postings past the budget keep their structured experienceLevel, just no JD fallback.
    ATS_SR_MAX_DETAIL_FETCHES = _int_env("ATS_SR_MAX_DETAIL_FETCHES", 40)
    # Hybrid scheduler 4-pace intervals (hours).
    POLL_FAST_H = _float_env("POLL_FAST_H", 3)       # HPS 4-5: fast-moving boards
    POLL_MEDIUM_H = _float_env("POLL_MEDIUM_H", 6)    # HPS 3: moderate hiring signal
    POLL_SLOW_H = _float_env("POLL_SLOW_H", 12)       # HPS 2: stale but not dead
    POLL_FLOOR_H = _float_env("POLL_FLOOR_H", 24)     # HPS 1: floor cadence
    POLL_NEW_H = _float_env("POLL_NEW_H", 3)           # probation boards
    POLL_DORMANT_H = _float_env("POLL_DORMANT_H", 168)  # 7d: alive but dead-for-India -> re-check rarely
    POLL_PROBATION_CHECKS = _int_env("POLL_PROBATION_CHECKS", 3)  # empty-India checks before dormant
    POLL_MAX_BOARD_FAILURES = _int_env("POLL_MAX_BOARD_FAILURES", 8)  # consecutive errors -> deactivate

    # --- Registry reconcile: auto-sync the SQLite polling engine from the Mongo catalog
    # (BigQuery updates Mongo from your laptop; the server picks it up with NO manual step).
    # Fingerprint-gated -> the heavy full diff runs only when the catalog actually changed.
    # New boards are seeded as probation, their first poll spread over the seed window so a
    # big BigQuery batch doesn't all come due at once; boards dropped from Mongo are retired.
    REGISTRY_RECONCILE_H = _float_env("REGISTRY_RECONCILE_H", 6)
    REGISTRY_SEED_SPREAD_H = _float_env("REGISTRY_SEED_SPREAD_H", 48)

    # --- Atlas M0 capacity watch (admin-only alert; see src/notifier/admin_alerts.py) ---
    # Every job written carries a 10-day TTL, so the DB does NOT grow without bound: steady
    # state is `retention_days x daily_ingest`. The binding limit is therefore the INGEST RATE,
    # not today's disk number -- hence the alert fires on a projection.
    #
    # Measured 2026-07-30 on the real collection AFTER purging pre-TTL docs:
    #   avgObjSize 2,331 B, of which the 384-dim float32 `embedding` is 1,538 B -- 66% of the
    #   document. Embeddings are effectively random bytes, so unlike the text fields they do NOT
    #   compress; budget ~2.6 KB/job on disk including index.
    #     512 MB / 2.6 KB ~= 197k jobs -> ~19.7k jobs/day at 10-day retention.
    # An earlier estimate of 1.12 KB/job (=> ~40k/day) was WRONG: it averaged in 22,643 legacy
    # docs that predate embeddings. 15k/day leaves ~25% headroom below the real ceiling.
    CAPACITY_ALERT_ENABLED = os.getenv("CAPACITY_ALERT_ENABLED", "1") == "1"
    CAPACITY_LIMIT_MB = _float_env("CAPACITY_LIMIT_MB", 512)         # Atlas M0 free tier
    CAPACITY_ALERT_JOBS_PER_DAY = _int_env("CAPACITY_ALERT_JOBS_PER_DAY", 15000)
    CAPACITY_ALERT_PROJECTED_PCT = _float_env("CAPACITY_ALERT_PROJECTED_PCT", 75)
    CAPACITY_CHECK_H = _float_env("CAPACITY_CHECK_H", 24)            # once a day is plenty

    TEMP_DIR = "temp_files"
    LOG_LEVEL = logging.DEBUG if os.getenv("LOG_LEVEL") == "DEBUG" else logging.INFO

    # --- GEMINI KEY METHODS ---
    @staticmethod
    def get_current_api_key():
        """Returns the current GEMINI API key from the list."""
        if not Config.GEMINI_API_KEYS:
            logger.error("GEMINI API keys not configured", extra={
                "config_key": "GEMINI_API_KEYS",
                "event_category": "configuration",
                "status": "failed"
            })
            return None
        
        with key_lock:
            key_index = Config._current_api_key_index % len(Config.GEMINI_API_KEYS)
            selected_key = Config.GEMINI_API_KEYS[key_index]
            # logger.debug(f"Using GEMINI API Key at index {key_index}.") # Optional debug
            return selected_key

    @staticmethod
    def switch_to_next_api_key():
        """Rotates to the next GEMINI API key."""
        with key_lock:
            if not Config.GEMINI_API_KEYS or len(Config.GEMINI_API_KEYS) <= 1:
                logger.warning("Unable to switch GEMINI API key", extra={
                    "reason": "insufficient_keys",
                    "event_category": "configuration"
                })
                return False

            Config._current_api_key_index = (Config._current_api_key_index + 1) % len(Config.GEMINI_API_KEYS)
            logger.info("Switched GEMINI API key", extra={
                "key_index": Config._current_api_key_index,
                "total_keys": len(Config.GEMINI_API_KEYS),
                "event_category": "configuration",
                "status": "success"
            })
            return True

    # --- NEW: GROQ KEY METHODS ---
    @staticmethod
    def get_current_groq_key():
        """Returns the current GROQ API key from the list."""
        if not Config.GROQ_API_KEYS:
            logger.error("GROQ API keys not configured", extra={
                "config_key": "GROQ_API_KEYS",
                "event_category": "configuration",
                "status": "failed"
            })
            return None
        
        with key_lock:
            key_index = Config._current_groq_key_index % len(Config.GROQ_API_KEYS)
            selected_key = Config.GROQ_API_KEYS[key_index]
            return selected_key

    @staticmethod
    def switch_to_next_groq_key():
        """Rotates to the next GROQ API key."""
        with key_lock:
            if not Config.GROQ_API_KEYS or len(Config.GROQ_API_KEYS) <= 1:
                logger.warning("Unable to switch GROQ API key", extra={
                    "reason": "insufficient_keys",
                    "event_category": "configuration"
                })
                return False

            Config._current_groq_key_index = (Config._current_groq_key_index + 1) % len(Config.GROQ_API_KEYS)
            logger.info("Switched GROQ API key", extra={
                "key_index": Config._current_groq_key_index,
                "total_keys": len(Config.GROQ_API_KEYS),
                "event_category": "configuration",
                "status": "success"
            })
            return True

    @staticmethod
    def validate():
        # jobs-only: news (insta / Gemini) requirements were removed with the news split.
        if not all(
            [
                Config.GROQ_API_KEYS,
                Config.MONGO_URI,
                Config.TELEGRAM_CHAT_ID,
                Config.TELEGRAM_BOT_TOKEN,
            ]
        ):
            raise ValueError(
                "Missing required env vars in .env (check GROQ_API_KEYS and MONGO_URI)"
            )

# --- RUN CORRELATION (Phase 3 observability) ---
# run_id ties a whole scheduled run (orchestrator -> pipeline -> delivery, or one
# enrichment/embed/discovery cycle) into a single filterable unit; job_kind names it.
# A Filter injects them onto every record, so no call-site changes are needed.
#
# Thread-boundary note (important): contextvars propagate across `await`, and
# `asyncio.to_thread` copies the context into its worker. But a RAW ThreadPoolExecutor
# (`ex.submit`/`ex.map`, `loop.run_in_executor(None, ...)`) does NOT copy contextvars to
# its workers. We stay correct two ways: (1) we enter `run_context(...)` INSIDE each
# scheduled job function (which itself runs on the apscheduler pool thread), so the var
# is set on the same thread that reads it; (2) for logging-relevant work dispatched to a
# raw executor, wrap the callable with `in_current_context()` below.
import contextvars
import uuid as _uuid
from contextlib import contextmanager

run_id_var = contextvars.ContextVar("run_id", default="-")
job_kind_var = contextvars.ContextVar("job_kind", default="-")


def in_current_context(fn):
    """Wrap `fn` so that when it runs in another (raw ThreadPoolExecutor) thread it
    re-applies a snapshot of the CURRENT run_id/job_kind before calling. Parallel-safe
    (each worker sets its own thread-local vars), unlike sharing one copy_context()."""
    snap_run_id = run_id_var.get()
    snap_kind = job_kind_var.get()

    def _wrapped(*args, **kwargs):
        t1 = run_id_var.set(snap_run_id)
        t2 = job_kind_var.set(snap_kind)
        try:
            return fn(*args, **kwargs)
        finally:
            run_id_var.reset(t1)
            job_kind_var.reset(t2)
    return _wrapped


class _ContextFilter(logging.Filter):
    def filter(self, record):
        record.run_id = run_id_var.get()
        record.job_kind = job_kind_var.get()
        return True


def new_run_id() -> str:
    return _uuid.uuid4().hex[:12]


@contextmanager
def run_context(job_kind: str, run_id: str = None):
    """Bind a run_id + job_kind for the duration of a scheduled job. Every log emitted
    inside (across await / thread-pool tasks) carries them."""
    rid = run_id or new_run_id()
    t_rid = run_id_var.set(rid)
    t_kind = job_kind_var.set(job_kind)
    try:
        yield rid
    finally:
        run_id_var.reset(t_rid)
        job_kind_var.reset(t_kind)


# --- LOGGING CONFIGURATION (JSON for Grafana) ---

# 1. Get the Root Logger (this affects ALL modules)
root_logger = logging.getLogger()

# 2. Clear any existing handlers to prevent double logging
if root_logger.handlers:
    root_logger.handlers = []

# 3. Create a StreamHandler (prints to Docker stdout)
log_handler = logging.StreamHandler(sys.stdout)

# 4. Define the JSON format. run_id + job_kind come from the context Filter; `event`
# (the canonical operation discriminator) + counts come from each call's extra={}.
formatter = jsonlogger.JsonFormatter(
    '%(asctime)s %(levelname)s %(message)s %(name)s %(filename)s %(lineno)d %(run_id)s %(job_kind)s',
    rename_fields={'asctime': 'timestamp', 'levelname': 'level'}
)

log_handler.setFormatter(formatter)
log_handler.addFilter(_ContextFilter())

# 5. Add handler and set level
root_logger.addHandler(log_handler)
root_logger.setLevel(Config.LOG_LEVEL)

# 6. Expose a logger for this file specifically
logger = logging.getLogger(__name__)

os.makedirs(Config.TEMP_DIR, exist_ok=True)