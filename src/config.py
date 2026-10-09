"""Application configuration.

Two kinds of setting live here, and the split is deliberate:

  ENVIRONMENT  Secrets, per-host addresses, and the ON/OFF switches. These are the only
               things that legitimately differ between one deployment and the next -- most
               importantly the source switches, which are how one server runs the browser
               sources while another runs everything else.

  CONSTANT     Everything else: batch sizes, intervals, caps, thresholds. These describe how
               the code behaves, not where it runs. Keeping them in code means the value you
               read in git is the value that is running, and changing one goes through review
               like any other logic change.

Anything tunable used to be an env var too, and that caused a real bug: `.env` and the OCI
Vault bundle pinned the old board pacing, so editing the defaults in this file changed
nothing in production. A constant cannot be silently overridden.
"""
import os
import json
import base64
import logging
import random
import threading
import sys

from dotenv import load_dotenv
from pythonjsonlogger import jsonlogger

load_dotenv()

# NAMES ONLY (never values) of the keys the Vault bundle injected on this boot. This is what
# lets the config report say WHERE a switch got its value, which is the actual question after a
# Vault edit: "did the new value reach the process?" A name can only land here if
# load_oci_secrets() really read it out of the bundle, so `vault` cannot be guessed or faked.
VAULT_KEYS = set()


def load_oci_secrets():
    """Fetch the JSON/KEY=VALUE secret bundle from OCI Vault and inject it into os.environ."""
    if os.getenv("DEVELOPMENT_MODE") == "1":
        print("Development mode detected; skipping OCI secrets load.")
        return

    secret_id = os.getenv("OCI_SECRET_ID")
    if not secret_id or secret_id.strip() == "":
        print("No OCI_SECRET_ID found; skipping OCI secrets load.")
        return

    try:
        import oci
        # Instance Principal auth, so no key material has to sit on disk.
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        client = oci.secrets.SecretsClient({}, signer=signer)

        response = client.get_secret_bundle(secret_id)
        base64_payload = response.data.secret_bundle_content.content
        secret_str = base64.b64decode(base64_payload).decode("utf-8")

        try:
            secrets_dict = json.loads(secret_str)
            print("OCI Secret format detected: JSON")
        except json.JSONDecodeError:
            # Not JSON, so assume .env-style KEY=VALUE lines.
            print("OCI Secret format detected: KEY=VALUE (parsing as .env)")
            secrets_dict = {}
            for line in secret_str.splitlines():
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    secrets_dict[key.strip()] = value.strip().strip("'").strip('"')

        for key, value in secrets_dict.items():
            os.environ[key] = str(value)
        VAULT_KEYS.update(secrets_dict.keys())
        print(f"Successfully loaded {len(secrets_dict)} secrets from OCI Vault.")
    except Exception as e:
        print(f"Failed to load OCI secrets: {e}. Falling back to local env.")


load_oci_secrets()

# Resolved once, after the Vault load, because every credential below picks a dev/prod variant.
_DEV = os.getenv("DEVELOPMENT_MODE") == "1"

key_lock = threading.Lock()   # serializes API-key rotation across threads


def _flag(name, default="0"):
    """An ON/OFF switch. Anything other than "1" is off."""
    return os.getenv(name, default) == "1"


def _float_env(name, default):
    """Like _int_env: empty or unparseable means the default."""
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else float(default)
    except (TypeError, ValueError):
        return float(default)


def _secret(prod_name, dev_name):
    """Pick the dev or prod variant of a credential."""
    return os.getenv(dev_name) if _DEV else os.getenv(prod_name)


def _base_url(value):
    """A service address without a trailing slash (or None).

    Every caller appends "/api/v1/...". With "https://bot.example/" stored, the path began with
    "//" and the bot answered 405 to every push: no job was delivered (2026-10-08, when the bot
    moved to a new address).
    """
    return (value or "").strip().rstrip("/") or None


def _int_env(name, default):
    """int(os.getenv(...)) crashes on a SET-BUT-EMPTY var, which a blank line in Vault
    produces. Treat empty or unparseable as the default."""
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else int(default)
    except (TypeError, ValueError):
        return int(default)


def _csv_keys(raw):
    """Split a comma-separated key list, dropping blanks. A trailing comma used to yield an
    empty key that the round-robin handed out, and every LLM call site is fail-open, so those
    calls 401'd silently."""
    return [k.strip() for k in (raw or "").split(",") if k.strip()]


class Config:
    # =========================================================================
    # 1. SECRETS AND CREDENTIALS                                    (environment)
    # =========================================================================
    GROQ_API_KEYS = _csv_keys(os.getenv("GROQ_API_KEY_DEV" if _DEV else "GROQ_API_KEYS"))
    _current_groq_key_index = 0

    GEMINI_API_KEY_DIGEST = _secret("GEMINI_API_KEY_DIGEST", "GEMINI_API_KEY_DEV")
    GEMINI_API_KEY_FINAL_SUMMARIZER = _secret("GEMINI_API_KEY_FINAL_SUMMARIZER",
                                              "GEMINI_API_KEY_DEV")
    GEMINI_API_KEYS = _csv_keys(os.getenv("GEMINI_API_KEY_DEV" if _DEV else "GEMINI_API_KEYS"))
    _current_api_key_index = 0

    MONGO_URI = _secret("MONGO_URI", "MONGO_URI_DEV")
    # A connected socket that stops making progress must not hold the dispatcher's single
    # ingest writer forever.  This is deliberately a code-owned runtime contract, not a
    # production-only environment tuning knob.
    MONGO_SOCKET_TIMEOUT_MS = 20_000
    TELEGRAM_BOT_TOKEN = _secret("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_DEV")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

    # The bot service this worker delivers to. Must match the bot's own WORKER_API_KEY.
    BOT_SERVICE_URL = _base_url(_secret("BOT_SERVICE_URL", "BOT_SERVICE_URL_DEV"))
    WORKER_API_KEY = _secret("WORKER_API_KEY", "WORKER_API_KEY_DEV")

    QDRANT_URL = os.getenv("QDRANT_URL", "https://YOUR-CLUSTER.cloud.qdrant.io")
    QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

    PIGEON_CLAW_API_URL = _secret("PIGEON_CLAW_API_URL", "PIGEON_CLAW_API_URL_DEV")
    PIGEON_CLAW_API_KEY = _secret("PIGEON_CLAW_API_KEY", "PIGEON_CLAW_API_KEY_DEV")

    # Proxidize mobile endpoints (personal phones). PROXY_URL_1..N, discovered by scanning, so
    # adding a device is an env change and nothing else.
    #
    # These are NO LONGER a priority list. Strict priority was removed 2026-08-07: it pinned every
    # request to phone 1 even when phone 1 was the slow one, and the sweep is what the freshness
    # promise rests on. proxy_pool now spreads work across every healthy phone WEIGHTED BY
    # LATENCY, so a fast device does proportionally more.
    #
    # Never pass this whole list to jobspy: it round-robins with cycle(), which ignores health
    # and speed entirely. src/sources/proxy_pool.py picks one per request.
    _proxy_urls = [os.getenv(f"PROXY_URL_{i}") for i in range(1, 9)]
    if not any(_proxy_urls):
        _proxy_urls = (os.getenv("JOBSPY_PROXIES") or "").split(",")
    PROXY_URLS = [p.strip() for p in _proxy_urls if p and p.strip()]
    JOBSPY_PROXIES = PROXY_URLS or None       # legacy name, still read by the old adapter path

    # =========================================================================
    # 2. DEPLOYMENT                                                 (environment)
    # Per-host paths and ports. These genuinely differ between machines.
    # =========================================================================
    # Local SQLite: the board catalog plus live polling state, and the listing queue.
    # MUST sit on a Docker volume in prod, or a redeploy wipes the schedule.
    REGISTRY_DB_PATH = os.getenv("REGISTRY_DB_PATH", "data/registry.db")
    # Per-listing memory (novelty, revisions, episodes, repost clock), moved out of Atlas
    # 2026-09-30. Same persistent volume as the registry: losing it re-fetches descriptions for
    # every open listing. Backed up to Object Storage when LISTING_BACKUP_ENABLED.
    LISTING_DB_PATH = os.getenv("LISTING_DB_PATH", "data/listings.db")
    # Listing archive spool: hourly .jsonl.gz files wait here until they are uploaded. On the
    # persistent volume so a restart does not lose an hour that was not uploaded yet.
    ARCHIVE_DIR = os.getenv("ARCHIVE_DIR", "data/archive")
    # Permanent occupation-card memory has a separate connection/lock and must live on the
    # persistent OCI volume in production (set this to /app/data/occupation_cards.db there).
    OCCUPATION_CARD_LIBRARY_PATH = os.getenv(
        "OCCUPATION_CARD_LIBRARY_PATH", "data/occupation_cards.db"
    )
    OCCUPATION_CARD_LIBRARY_BACKUP_PATH = os.getenv(
        "OCCUPATION_CARD_LIBRARY_BACKUP_PATH", "data/backups/occupation_cards.db"
    )
    OCCUPATION_CARD_LIBRARY_MIN_FREE_MB = _int_env(
        "OCCUPATION_CARD_LIBRARY_MIN_FREE_MB", 2048
    )
    # A production-empty registry is exceptional and must be explicitly authorized once.
    # Development/test databases are intentionally disposable, so they opt in by default.
    REGISTRY_ALLOW_COLD_RECOVERY = _flag(
        "REGISTRY_ALLOW_COLD_RECOVERY", "1" if _DEV else "0"
    )
    METRICS_PORT = _int_env("METRICS_PORT", 9109)          # Prometheus port Alloy scrapes
    LOG_LEVEL = logging.DEBUG if os.getenv("LOG_LEVEL") == "DEBUG" else logging.INFO

    # =========================================================================
    # 3. SOURCE SWITCHES                                            (environment)
    # *_ENABLED runs a source at all, *_DELIVER marks its jobs pushable. Both default OFF.
    # These stay in the environment because they are how a second server runs only the
    # browser sources. See docs/archive/source-pacing-and-server-split.md.
    # =========================================================================
    ATS_INGESTER_ENABLED = _flag("ATS_INGESTER_ENABLED")
    ATS_DELIVER = _flag("ATS_DELIVER")

    WORKDAY_ENABLED = _flag("WORKDAY_ENABLED")
    WORKDAY_DELIVER = _flag("WORKDAY_DELIVER")

    NICHE_ENABLED = _flag("NICHE_ENABLED")
    NICHE_DELIVER = _flag("NICHE_DELIVER")

    JOBSPY_ENABLED = _flag("JOBSPY_ENABLED")
    JOBSPY_DELIVER = _flag("JOBSPY_DELIVER")

    # NAUKRI_ENABLED / NAUKRI_DELIVER / NAUKRI_HEADLESS were removed 2026-08-08. Naukri is no
    # longer its own headed-browser source -- it runs inside the JobSpy tier and is gated by
    # JOBSPY_ENABLED / JOBSPY_DELIVER with the other two boards. See src/sources/naukri.py.

    WELLFOUND_ENABLED = _flag("WELLFOUND_ENABLED")
    # Independent shadow switch: fetch and validate the source contract without writing jobs.
    WELLFOUND_FETCH_ONLY = _flag("WELLFOUND_FETCH_ONLY")
    WELLFOUND_DELIVER = _flag("WELLFOUND_DELIVER")
    # Where Wellfound requests leave from (2026-09-28).
    #   "direct" (default): the server IP, one start per WELLFOUND_START_GAP_S, as before.
    #   "phone": a healthy phone from the proxy pool, charged ONLY to that phone's "wellfound"
    #       budget in PHONE_BOARD_HOURLY_BUDGET (never to LinkedIn or Naukri), and paced per
    #       phone at WELLFOUND_START_GAP_S.  With no healthy phone the work waits and a
    #       no_attempt is recorded; it never falls back to the server IP.
    WELLFOUND_ROUTE = (os.getenv("WELLFOUND_ROUTE") or "direct").strip().lower()

    # RSS discovery (Google Alerts -> pending -> enrichment). The one source ON by default.
    RSS_ENABLED = _flag("RSS_ENABLED", "1")

    # Global kill switch for the delivery worker, the single component that pushes to the bot.
    DELIVERY_ENABLED = _flag("DELIVERY_ENABLED")
    # Jobs per POST to the bot. The bot accepts a batch job by job; a 900-job POST took 85 s at
    # 30 ms Mongo latency (Section F replay, 2026-09-28), past post_job_alerts' 60 s timeout, so
    # the feed marked an accepted batch as failed and re-sent it. 100 jobs is ~10 s.
    DELIVERY_POST_BATCH_SIZE = max(1, _int_env("DELIVERY_POST_BATCH_SIZE", 100))

    # When a job's TITLE says nothing technical, require its job-description PROSE to NAME a
    # technology before the job is kept. OFF by default and shadow-counted first: `extra` is
    # only the first 400 chars of the description, so the honest drop rate has to be observed
    # in `pipeline_ingest_complete` (`prose_only_keeps` vs `prose_only_no_tech_name`) before
    # this is flipped. Applies to prose sources only (Indeed / LinkedIn / Naukri).

    # Atlas storage projection alert (admin-only).
    CAPACITY_ALERT_ENABLED = _flag("CAPACITY_ALERT_ENABLED", "1")

    # Scheduled runs fetch shallow. Set 0 for a one-off deep backfill.
    FRESH_MODE = _flag("FRESH_MODE", "1")

    # Keep every fetched listing (India, foreign, stale, rejected) as hourly .jsonl.gz files in
    # OCI Object Storage. Needs OCI_BUCKET_NAME and an instance-principal policy on the bucket.
    ARCHIVE_ENABLED = _flag("ARCHIVE_ENABLED", "1")
    # Daily consistent copy of the listing-memory SQLite file to the same bucket. ON by default
    # (founder, 2026-09-30): the file is the only copy of the feed's listing memory. Skipped in
    # development mode, where Object Storage is never used.
    LISTING_BACKUP_ENABLED = _flag("LISTING_BACKUP_ENABLED", "1")

    # =========================================================================
    # 4. DELIVERY AND FRESHNESS                                       (constants)
    # =========================================================================
    # Only jobs posted within this window are ever pushed. Older jobs are still stored for
    # dedup and corpus, so a deep backfill of months-old jobs cannot spam users.
    MAX_DELIVER_AGE_HOURS = 24
    # How often the delivery RETRY sweep runs. Delivery itself is a push from `pipeline.ingest`
    # since 2026-08-11, so this only picks up what the push could not deliver: a bot restart, a
    # failed POST, a full hand-off queue, rows written before the change.
    DELIVERY_RETRY_MINUTES = 15
    # Caps the RETRY sweep only. The push sends whatever the tick produced -- a cap there would
    # reintroduce the "one source fills every batch" problem (Internshala, Unstop and
    # SmartRecruiters have delivered zero jobs ever). On the sweep a cap is genuinely wanted:
    # it drains a backlog gently rather than firing thousands of rows at the bot at once.
    DELIVERY_MAX_PER_RUN = 200
    DELIVERY_PACE_SECONDS = 0.2      # sleep between posts, to pace the bot

    # =========================================================================
    # 5. SOURCE PACING                                                (constants)
    # Structured sources normally run through one continuous dispatcher.  The old tick/batch
    # constants below remain for the manual harness and the explicit DISPATCHER_ENABLED=0
    # rollback path; they are not production throughput controls while the dispatcher is on.
    # =========================================================================
    # One long-lived dispatcher owns every structured-source request.  These are hard safety
    # envelopes from the A22 replay, not throughput targets and not delivery-volume limits.
    DISPATCHER_ENABLED = True
    DISPATCH_MAX_REQUESTS = 32
    DISPATCH_GLOBAL_START_GAP_S = 0.05
    DISPATCH_DIRECT_REQUESTS_PER_SECOND = 5.95
    DISPATCH_RESULT_HANDOFF = 2
    DISPATCH_ATS_HOST_INFLIGHT = 4
    DISPATCH_LEVER_HOST_INFLIGHT = 2
    DISPATCH_AGGREGATOR_HOST_INFLIGHT = 2
    WELLFOUND_START_GAP_S = 30.0
    DISPATCH_HOST_START_GAP_S = 0.25
    DISPATCH_WORKDAY_TENANT_INFLIGHT = 1
    # Share of LinkedIn's per-phone budget always kept for search pages, even when detail pages
    # have a large backlog (search produces the detail work; without it LinkedIn stalls).
    DISPATCH_LINKEDIN_SEARCH_FLOOR_SHARE = 0.05
    DISPATCH_PHONE_ALLOCATION_REFRESH_S = 10.0
    # Hourly starts ONE phone may spend on ONE board (2026-09-28).  Each site blocks on its own
    # rule, so each budget is independent; one board's traffic never takes another board's
    # budget.  The only per-phone rules shared by all boards are physical: one request in
    # flight and the JOBSPY_PROXY_PACE_SECONDS start gap.  These are safety ceilings; the
    # adaptive rate below backs off under them.
    #   linkedin  404: LinkedIn refuses BURSTS (the start gap handles that); no per-IP hourly
    #                  wall has been measured.  404 is what LinkedIn got before (475 minus
    #                  Naukri's share), kept until LinkedIn's own limit is measured.  Split into
    #                  search and detail by observed detail debt, with the search floor above.
    #   naukri     71: Naukri refuses CUMULATIVE volume per IP (trouble above ~1,200/h on one
    #                  IP).  Production needs ~41/h per phone; 71 is that plus headroom.  The
    #                  PROXY_SITE_HOURLY_CAP 300/h rolling cap still holds as a hard backstop.
    #   wellfound 120: one start per WELLFOUND_START_GAP_S (30 s), the server IP's pace today.
    #                  Used only when WELLFOUND_ROUTE=phone.
    # A board with no entry (or 0) gets no phone starts.  A plain constant on purpose (like
    # PROXY_SITE_HOURLY_CAP): a safety ceiling changes through review, not Vault.
    PHONE_BOARD_HOURLY_BUDGET = {"linkedin": 404.0, "naukri": 71.0, "wellfound": 120.0}
    # A (phone, board) bucket holds at most this many seconds of its hourly rate, so a phone
    # that was idle cannot fire a whole hour of requests at once.  300 s = 5 minutes.
    PHONE_BUDGET_BURST_S = 300.0
    # Adaptive rate inside each (phone, board) budget (AIMD): the rate starts at the budget; a
    # block cuts it hard, a transport error cuts it a little, and a quiet healthy period grows
    # it back slowly.  It NEVER goes above the budget: the budget is the ceiling from the site's
    # limits; the controller only backs off below it.  State is in memory (like the proxy
    # pool's health); a restart starts every rate at its budget.
    # A block / 429 / captcha multiplies the rate by this (halve).
    PHONE_RATE_BLOCK_FACTOR = 0.5
    # A transport error or timeout multiplies the rate by this.  Milder than a block: a dropped
    # mobile link says little about the site's opinion of the IP.
    PHONE_RATE_ERROR_FACTOR = 0.7
    # The rate never falls below this share of the budget, so a phone keeps probing and can
    # recover.  (Long rests after a block are the proxy pool's per-board cooldown, not this.)
    PHONE_RATE_FLOOR_SHARE = 0.10
    # Growth: after this many seconds with no cut, each successful request with a healthy
    # latency adds PHONE_RATE_GROW_STEP_SHARE x budget, then waits the interval again.
    # 10% per 10 minutes: from the floor back to the full budget takes about 90 minutes.
    PHONE_RATE_GROW_INTERVAL_S = 600.0
    PHONE_RATE_GROW_STEP_SHARE = 0.10
    # "Healthy latency": the phone's latency average (EWMA) is at or below this.  Mobile links
    # measured 1.2-4 s per request; above 5 s the link is struggling, so the rate does not grow.
    PHONE_RATE_HEALTHY_LATENCY_S = 5.0
    # Weight of the newest sample in the per-phone latency average.  0.3 = the same average the
    # proxy pool uses for phone selection.
    PHONE_LATENCY_EWMA_ALPHA = 0.3
    # The phone start gap becomes max(JOBSPY_PROXY_PACE_SECONDS, latency average), capped here,
    # so a slow link is not pushed at the fast-link pace.
    PHONE_GAP_LATENCY_MAX_S = 30.0
    # Loop sleep when nothing is waiting on a timer.  It used to be 0.01 but was clamped to
    # 0.05 in code; the per-lane idle backoff below is what really stops idle polling.
    DISPATCH_IDLE_SLEEP_S = 0.05
    # A lane whose claim came back empty is not claimed again for this long.  Without it the
    # broker ran ~233 SQLite claim transactions per second while idle (load lab).  New work on
    # an idle lane starts at most this much later.  Kill switch: 0 = claim on every pass.
    DISPATCH_IDLE_LANE_BACKOFF_S = _float_env("DISPATCH_IDLE_LANE_BACKOFF_S", 1.0)
    # Selections per broker pass.  One start per pass let a refused lane head (route full, start
    # gap not due) end the pass while other lanes could start (load lab cold start: 10.4k ->
    # 16-17k units/h).  0 = automatic (2 x number of lanes); 1 = the old single start.
    DISPATCH_MULTI_START_ATTEMPTS = _int_env("DISPATCH_MULTI_START_ATTEMPTS", 0)
    # Lever boards page through a durable board-scan generation (one page per unit, streamed
    # India filter), like SmartRecruiters.  The code compared against "le" while Lever's code is
    # "lv", so Lever always took the one-unit path that holds every page in memory.  Kill
    # switch: 0 restores that path exactly.
    DISPATCH_LEVER_PAGED = _flag("DISPATCH_LEVER_PAGED", "1")
    # Lane selection.  "wfq": weighted fair queueing on each lane's virtual finish (one unit =
    # cost 1, so shares follow lane weights).  "deadline": the old rule, earliest deadline first,
    # which let every overdue board/detail unit beat every scan unit (scan units carry a future
    # expiry) and pinned scan lanes at their service-gap floors.  Kill switch: "deadline".
    DISPATCH_SELECTOR = (os.getenv("DISPATCH_SELECTOR") or "wfq").strip().lower()
    # Scan/board-page work expiring within this many seconds may jump the WFQ order, at most on
    # every other pick.  0 = off (default): never exercised by the load lab, and after a cold
    # start many generations expire together.
    DISPATCH_URGENT_EXPIRY_S = _float_env("DISPATCH_URGENT_EXPIRY_S", 0.0)
    # How often the dispatcher samples host CPU (busy, steal) from /proc/stat.
    DISPATCH_HOST_CPU_SAMPLE_S = 15.0
    DISPATCH_DECODED_BYTES = 32 * 1024 * 1024
    # One streamed Ashby board visit.  It used to reserve all 32 MiB, so it could only start
    # when nothing else held bytes and one waiting Ashby board stalled every ATS vendor.  The
    # stream charges its working buffer plus retained India rows against this cap.
    DISPATCH_ASHBY_DECODED_BYTES = 8 * 1024 * 1024
    # Units that could not get bytes wait here, outside their lane, so the lane keeps claiming
    # other work.  After the hold delay the oldest waiter gets the next free bytes, so a large
    # unit cannot starve behind a stream of small ones.
    DISPATCH_LANE_BYTE_WAITERS = 2
    DISPATCH_BYTE_HOLD_AFTER_S = 2.0
    # Board claims hold a 300 s lease that nothing renews.  A unit still waiting for bytes after
    # this long gives its claim back (the board stays due and is claimed again), so its lease
    # can never expire while it waits and cause a second, duplicate fetch of the same board.
    DISPATCH_BYTE_WAITER_MAX_S = 240.0
    # Writer CPU duty (2026-09-27 load lab + review).  The duty used to be measured with
    # time.process_time(), i.e. the whole process: fetch threads, broker and pusher CPU made the
    # writer sleep too, capping the feed at ~4.5k units/h.  "thread" measures the writer's own
    # CPU.  0.15 is deliberately below the lab's 0.25: most of the gain is the clock, and the OCI
    # host is burstable (steal).  Kill switches: CLOCK=process and DUTY=0.10 restore the old rule.
    DISPATCH_PROCESSOR_CPU_CLOCK = (os.getenv("DISPATCH_PROCESSOR_CPU_CLOCK") or "thread").strip()
    DISPATCH_PROCESSOR_CPU_DUTY = _float_env("DISPATCH_PROCESSOR_CPU_DUTY", 0.15)
    # Whole-process backstop: the writer slows down while the feed process as a whole used more
    # than this many CPU-seconds per second over the last minute.  0 = off.
    DISPATCH_PROCESS_CPU_CEILING = _float_env("DISPATCH_PROCESS_CPU_CEILING", 0.5)
    DISPATCH_PROCESS_CPU_WINDOW_S = 60.0
    # Source health (the Mongo `source_health` doc) is written at most this often per source
    # while nothing changes.  A failure, or any change of (ok, outcome), is written at once, so the
    # breaker streak is unchanged.  Saves one Mongo upsert per unit.  0 = write every unit.
    DISPATCH_HEALTH_COALESCE_S = _float_env("DISPATCH_HEALTH_COALESCE_S", 30.0)
    # How long the broker may block handing a finished fetch to a busy writer.  It blocked
    # 0.1 s per finished unit, which stalled every start 13-50% of the time in the load lab.
    # 0 = never block (retry on the next pass).  Kill switch: 0.1.
    DISPATCH_HANDOFF_PUT_TIMEOUT_S = _float_env("DISPATCH_HANDOFF_PUT_TIMEOUT_S", 0.0)
    # A fetch that raises (a parser bug, an unexpected payload) used to release its unit with
    # no backoff, so the same unit was claimed and failed again at the route limit (load lab:
    # one page 336 times in 8.5 minutes).  With this ON the unit alone backs off and counts an
    # attempt; the provider breaker is not charged for our own exception.  Kill switch: 0.
    DISPATCH_FETCH_ERROR_BACKOFF = _flag("DISPATCH_FETCH_ERROR_BACKOFF", "1")
    DISPATCH_FETCH_ERROR_BOARD_BASE_S = 60
    DISPATCH_FETCH_ERROR_BOARD_MAX_S = 3600
    DISPATCH_FETCH_ERROR_ALERT_ATTEMPTS = 8
    PROVIDER_BREAKER_EVIDENCE_WINDOW_S = 300
    JOBSPY_CATCHUP_MAX_HOURS = 14 * 24

    # ats: 80 x 720 ticks = 57,600 board-fetches/day against ~37,900 boards, so the
    # 24h floor has ~1.5x headroom. The old 38,400/day left 1.4% and would have broken
    # silently as the catalog grew.
    ATS_TICK_MINUTES = 2.0
    ATS_MAX_BOARDS_PER_RUN = 80
    ATS_FETCH_WORKERS = 8
    ATS_DETAIL_UNITS_PER_TICK = 80

    # workday is ~76 boards, not ~37,900. A longer tick is fine because the batch is small.
    WORKDAY_TICK_MINUTES = 10.0
    WORKDAY_MAX_BOARDS_PER_RUN = 8
    WORKDAY_FETCH_WORKERS = 4
    WORKDAY_DETAIL_UNITS_PER_TICK = 80
    # Completeness rail, not a target depth. Workday pagination stops at the reported total or
    # an empty/short page; this only protects against a broken tenant that paginates forever.
    WORKDAY_MAX_PAGES_PER_BOARD = 50

    # niche: ~370 listing pages tiered between 1h and 24h works out to ~4,000 requests/day.
    NICHE_TICK_MINUTES = 2.0
    NICHE_MAX_TARGETS_PER_TICK = 8
    # One request per tick is reserved for a candidate query so a mature queue cannot starve
    # coverage discovery. This limits source requests only; it never caps matched jobs.
    NICHE_PROBE_TARGETS_PER_TICK = 1
    # Cutshort's official listing JSON carries native identity, clocks, and duties.  Routine
    # detail calls are therefore zero; this legacy knob remains accepted but unused.
    NICHE_CUTSHORT_DETAIL_PER_TICK = 0
    NICHE_CUTSHORT_MAX_PAGES = 80
    # Live 30-vs-100 comparisons on 2026-09-22 found identical-or-better fresh-ID
    # recall at 100 with roughly two-thirds fewer requests.  This is code-owned so a
    # deployment cannot silently override the measured contract.
    NICHE_UNSTOP_PAGE_SIZE = 100

    # Legacy/manual JobSpy batch settings. Production claims Indeed independently from the two
    # phone providers and schedules each page/detail as one durable dispatcher work unit.
    #
    # The full matrix is 792 targets (264 indeed + 528 proxied) at a 2h floor. Coverage is set
    # by the product requirement, NOT by a guess about the phone -- an earlier version shrank
    # the proxied matrix to fit an assumed capacity, which also guaranteed we could never learn
    # the real one. PROXIED_PER_TICK is the ceiling; the throttle below scales it down on blocks
    # and back up on clean ticks, and logs where it settles.
    #   proxied: 528 targets @ 2h = 6,336/day; 8/tick x 720 = 5,760/day at full throttle,
    #            i.e. a ~2.5h sweep when the phones allow it.
    JOBSPY_TICK_MINUTES = 2.0
    # Indeed costs ~1.6s per call at ANY depth, so this is 29s of a 120s tick -- the limit here is
    # the queue, not the clock. Sized so the queue can sustain the FASTEST tier its targets can
    # earn, not the average one: a producing target is promoted to `hot` (1h), and 528 Indeed
    # targets all at 1h need 528 polls/hour. At 12/tick the queue was 47% oversubscribed, so the
    # promotion was a lie -- a target marked `hot` was really served every 1.5h. Sizing for the
    # best case is what makes the pace tiers mean what they say.
    # Raised 18 -> 20 on 2026-08-07: the LinkedIn harvest added five terms to the shared matrix
    # (sap abap, servicenow developer, mainframe developer, technical writer, golang developer),
    # which is 60 more Indeed targets -- 588 in all, past what 18/tick could serve at 1h. The
    # terms are shared by design and depth on Indeed is free.
    JOBSPY_MAX_TARGETS_PER_TICK = 21         # non-proxied (Indeed; 630 hot targets/hour)
    JOBSPY_PROBE_TARGETS_PER_TICK = 2
    # Manual-run ceiling only. The dispatcher uses the fixed persisted 475 requests/hour per
    # healthy phone contract above; it has no adaptive restart ramp.
    #
    # NB since LinkedIn moved to its own client this number is usually NOT the binding
    # constraint -- the tick's wall-clock guard is. A LinkedIn target costs 2 search requests
    # plus one detail request per row whose title left the experience unknown (~3 at steady
    # state), and through a phone at the last measured 3.9s median that is ~9 targets in the 90s
    # guard, not 16. The two are deliberately reported apart: `proxied_deferred` counts work the
    # BUDGET refused, `jobspy_tick_timeboxed` counts work the CLOCK refused. If the logs show the
    # clock binding while the throttle sits at 1.0, the lever is proxy latency or concurrency --
    # raising this number would change nothing.
    # Sized so the legacy/manual harness can use extra phones:
    # the pace is per phone, so N devices are N x 37.5 requests/minute, and at 5 requests per
    # target three phones can serve ~34 targets in the 90s wall-clock guard. A ceiling below
    # that would silently cap the benefit of adding a device.
    #
    #   phones   req/min   targets/tick   LinkedIn sweep   worst posted->delivered
    #     1         38         11.2           2.70h              3.29h   MISSES
    #     2         75         20.0           1.52h              2.10h   ok
    #     3        112         33.6           0.90h              1.48h   ok
    #
    # Production has no whole-source wall-clock guard; failed work returns to its durable queue.
    JOBSPY_PROXIED_PER_TICK = 34

    # How late a tick may start and still run, as a multiple of its own interval.
    # APScheduler's default is 1 second, which drops any run that cannot start instantly.
    SOURCE_MISFIRE_GRACE_CYCLES = 1.0

    # =========================================================================
    # 6. LISTING QUEUE AND SEEN-URL CACHE                             (constants)
    # Shared by any aggregator source (niche today; JobSpy and the browser
    # sources fit the same shape).
    # =========================================================================
    # Pace queues, in hours. `floor` is a hard product rule: every listing page is fetched
    # at least daily whatever its history, which is also the backstop under the cache.
    LISTING_TIER_HOT_H = 1.0
    LISTING_TIER_FAST_H = 2.0
    LISTING_TIER_MEDIUM_H = 4.0
    LISTING_TIER_SLOW_H = 8.0
    LISTING_TIER_FLOOR_H = 24.0

    # Cold-start spread, so a freshly seeded queue does not all come due at once.
    LISTING_SEED_WINDOW_S = 1800
    # Not longer than the 7-day job retention. Re-processing a still-listed job is
    # a no-op upsert, and it stops the cache drifting out of step with the collection.
    LISTING_SEEN_TTL_DAYS = 7
    # Failed second-step fetches before a row is retired. Without a cap, an unresolvable row
    # is retried forever and crowds every new job out of the per-tick detail budget.
    LISTING_MAX_RESOLVE_ATTEMPTS = 3
    # Consecutive ticks that read listings but find nothing new before warning. The seen-cache
    # can only fail invisibly, so it needs its own signal. ~4h at the 2-minute tick.
    NICHE_ZERO_NEW_ALERT_HOURS = 6   # hours of reading pages with nothing new before warning

    # =========================================================================
    # 7. BOARD REGISTRY POLLING                                       (constants)
    # SQLite holds live polling state; Mongo is the durable catalog.
    # =========================================================================
    # Hybrid Priority Scheduler pace queues, in hours.
    POLL_FAST_H = 3.0          # HPS 4-5: fast-moving boards
    POLL_MEDIUM_H = 6.0        # HPS 3: moderate hiring signal
    POLL_SLOW_H = 12.0         # HPS 2: stale but not dead
    POLL_FLOOR_H = 24.0        # HPS 1: floor cadence
    POLL_NEW_H = 3.0           # probation, before a board has been judged
    POLL_DORMANT_H = 20.0      # observation deadline: never leave a live board unseen >20h
    POLL_PROBATION_CHECKS = 3    # empty-India checks before a board goes dormant
    POLL_MAX_BOARD_FAILURES = 8  # legacy compatibility; failures no longer own membership

    # Reconcile SQLite from the Mongo catalog, so a BigQuery refresh propagates with no manual
    # step. Fingerprint-gated, so the heavy diff runs only when the catalog actually changed.
    REGISTRY_RECONCILE_H = 6.0
    REGISTRY_SEED_SPREAD_H = 48.0   # first poll of a bulk seed, spread over this window

    # =========================================================================
    # 8. ADAPTER TUNING                                               (constants)
    # =========================================================================
    # Slugs enumerated per host from Common Crawl during registry refresh.
    ATS_ENUM_CAP = 2500
    WORKDAY_ENUM_CAP = 1500
    # Per-board pagination. Several ATS APIs cap a response (SmartRecruiters 100/page,
    # Zappyhire 50/page), so without an offset loop a big board is silently truncated.
    ATS_MAX_PAGES_PER_BOARD = 30
    # SmartRecruiters server-side India scope: "in" pages ~670 instead of ~5,700 on a big
    # board. "" fetches unscoped and lets is_india() filter it (complete, far more requests).
    ATS_SR_COUNTRY = "in"
    # Oracle Recruiting Cloud server-side scope: a COUNTRY NAME for the finder's `location`.
    # It returned exactly the India rows on every tenant measured (2026-10-02). "" fetches the
    # whole board and lets the location contract filter it (same jobs, far more requests).
    ATS_OC_LOCATION = "India"
    # iCIMS server-side scope: a COUNTRY NAME for `searchLocation`. Measured 2026-10-03: it is a
    # country filter (no Indianapolis rows). "" reads the whole board.
    ATS_IC_LOCATION = "India"
    # Taleo server-side scope: the NAME of a location facet value. Its id is per zone and is
    # read from the zone's own facet list. "" reads the whole section.
    ATS_TL_LOCATION = "India"
    # Legacy compatibility only. SmartRecruiters details are now durable work units governed by
    # ATS_DETAIL_UNITS_PER_TICK and no longer truncate after the first N postings on a board.
    ATS_SR_MAX_DETAIL_FETCHES = 0

    # JobSpy's own recency filter, in hours. Sized to the pace tier with a safety factor: a small
    # window returns few rows, which means fewer pages, which is both faster to detect AND less
    # likely to trip a block.
    JOBSPY_HOURS_OLD = 6
    # Rows per query. Deliberately modest: LinkedIn's rate-limit is about paging DEEP, and a
    # 10-result query worked with no proxy at all.
    JOBSPY_RESULTS_PER_QUERY = 20
    # Seconds to wait between requests through the SAME proxy. A mobile proxy is one IP, so
    # parallel or rapid requests look like a burst from one phone.
    # Seconds between requests leaving the SAME phone -- now enforced per request, not per
    # target, because LinkedIn rate-limits an IP. 1.6s is 37.5 req/min, which is the rate the
    # 2026-08-07 harvest actually sustained: 1,700 requests over 45 minutes at 38/min, ONE 429
    # (0.06%). A duty-cycled hour at 6/min saw zero. The only pattern that reliably refuses is a
    # burst -- 10 requests with no pause at all gave 2 of 10.
    #
    # This is the number that decides both the block rate and the sweep time, so it should move
    # only with a measurement behind it.
    JOBSPY_PROXY_PACE_SECONDS = 1.6
    # NOTE: there is no request-timeout setting here on purpose. `scrape_jobs` takes no timeout
    # argument, so a JOBSPY_REQUEST_TIMEOUT constant used to sit here reading as if it were doing
    # something while nothing ever read it. jobspy uses its own 10s connect timeout with internal
    # retries, which is why ONE call to a dead phone was measured taking ~65s. That is also why
    # the tick's wall-clock guard exists, and why non-proxied work is fetched first.
    # Let LinkedIn and Naukri run on the plain outbound IP when no proxy is usable. OFF in prod:
    # the server IP is a fixed datacenter address, and getting it flagged costs us the source with
    # no way to rotate. Turned on only for measurement from a residential/mobile line, where the
    # IP is already dynamic -- which is how the dev harness tests these two boards.
    JOBSPY_ALLOW_DIRECT = _flag("JOBSPY_ALLOW_DIRECT", "0")

    # --- LinkedIn, our own client (src/sources/linkedin.py) ---
    # There is no "fall back to python-jobspy" switch, on purpose. jobspy reads the same guest
    # endpoint with the same card classes, so it fails in exactly the ways ours would -- while
    # losing the posting date on ~98% of fresh jobs. A fallback would keep returning rows and
    # reporting ok while gutting the field the product is built on. See native_fetcher_for().
    #
    # Seconds between LinkedIn requests. Measured: 10 back-to-back calls with no pause gave
    # 8x 200 and 2x 429, while 26 calls at 1.2s apart were completely clean. 1.5s keeps a margin.
    # This is a WITHIN-target pace, between pages of one query; the proxy pool paces across them.
    LINKEDIN_PACE_SECONDS = 1.5
    LINKEDIN_TIMEOUT_SECONDS = 25
    # Max detail-fragment requests per target. This is a SAFETY CAP, not a ration: the fragment
    # is only requested for rows whose TITLE revealed no experience, because an unknown
    # experience is treated as match-all by the scorer -- the job is then sent to interns and
    # seniors alike, and the reader opens something out of their league. On a board this size
    # that is the difference between a feed worth opening and one worth muting, so the requests
    # are worth paying for. Sized to cover a full page of results rather than to limit it.
    LINKEDIN_DETAIL_PER_TARGET = 20

    # --- Naukri (src/sources/naukri.py) ---
    # Seconds between Naukri requests. There IS a wall and it was found: after roughly 800
    # requests in ~40 minutes one IP started answering 406 to everything, while two other IPs
    # minting tokens from the same code in the same seconds kept returning 200. So the limit is
    # per-IP and cumulative, not a burst rate -- 40 back-to-back requests with no pacing at all
    # were completely clean, and so were 60 at 1.2s on a fresh phone.
    #
    # Pacing therefore does not prevent the block; only VOLUME does. This value exists to share
    # the phone politely with LinkedIn (which does have a burst limit), and the real control is
    # the target matrix plus the pool's existing block-backoff.
    NAUKRI_PACE_SECONDS = 1.2
    # Requests one PHONE may spend on one board per rolling hour before the pool rests it for
    # that board only. This is the real control for Naukri, because its refusal is cumulative
    # volume per IP rather than a burst rate -- pacing cannot prevent it.
    #
    # Sizing: production needs ~41 requests/hour/phone (147 targets, polled every ~1.9h, ~1
    # request each, two phones). Trouble started somewhere above ~1,200/hour on one IP. 300 is
    # ~7x production headroom and ~4x below the observed wall, so a runaway matrix or a
    # misconfigured budget still cannot reach it. No entry = uncapped, which is every other
    # board; LinkedIn's is a burst limit and the pacer handles that.
    PROXY_SITE_HOURLY_CAP = {"naukri": 300}
    # Consecutive blocked runs before the founder is paged, PER BOARD. Naukri gets 1: its block
    # is a cumulative per-IP volume limit that was measured not to clear for hours (a phone that
    # spent ~2,000 requests was still refused 3h later), and the only fix is a new IP -- which
    # means physically toggling airplane mode on that phone. Waiting five runs would cost an hour
    # of India biggest board before saying anything. Other boards keep the default 5, because a
    # LinkedIn burst-refusal clears on its own and a false page costs a real interruption.
    PROXY_BLOCK_ALERT_RUNS_PER_SITE = {"naukri": 1}
    NAUKRI_TIMEOUT_SECONDS = 30
    # There is no NAUKRI_DETAIL_* setting and there never will be: the search row already
    # carries the description, the experience range and an exact posting timestamp, so this
    # source has no second stage to budget.

    # --- Second-chance detail enrichment (src/pipeline/enrich_detail.py) ---
    # LinkedIn publishes the experience only in the job description, one extra request per job.
    # When a phone is slow or benched mid-tick those rows are written unplaced, and the scorer
    # reads an unknown experience as MATCH-ALL -- the job goes to freshers and seniors alike.
    # Measured 2026-08-07, same code, minutes apart: 85.0% banded on a healthy proxy, 65.3% when
    # it was benched. This sweep makes quality independent of whether a phone was awake.
    DETAIL_ENRICH_PER_SWEEP = 40
    DETAIL_ENRICH_MISS_LIMIT = 3       # consecutive failures before giving the phone a rest
    DETAIL_ENRICH_MINUTES = 4          # how often the sweep runs
    # How long delivery waits for that sweep before sending a job unplaced. A GRACE PERIOD, not
    # a gate: past it the job goes anyway, because being early is this source's whole value.

    # --- Proxy health (src/sources/proxy_pool.py) ---
    # Consecutive failures before a proxy is benched, and how long it sits out. A block earns a
    # much longer rest than a transport error: the IP is what got flagged, and hammering it again
    # only deepens the block.
    # Strict priority was REMOVED 2026-08-07. It pinned every request to phone 1 even when
    # phone 1 was the slow one, and the sweep is what the freshness promise rests on: a slow
    # preferred phone turned a 1.35h sweep into a 6.5h one. proxy_pool now picks whichever
    # healthy phone can serve soonest (`available_at + latency`), which spreads load across
    # every device and weights it toward the fast ones with no ratio to tune.
    #
    # A phone with no measurements yet is scored at this latency so a NEWLY ADDED device is
    # tried rather than starved by ones that already have history. Optimistic on purpose.
    PROXY_UNKNOWN_LATENCY_S = 1.0

    PROXY_MAX_FAILURES = 3
    PROXY_ERROR_COOLDOWN_S = 300          # 5 min: phone dropped signal, hotspot moved, etc.
    PROXY_BLOCKED_COOLDOWN_S = 3600       # 1 h: the IP itself was flagged
    # Consecutive blocked runs on one site before the admin is asked to toggle airplane mode.
    # Rotation is manual and disruptive during the day, so this must not fire lightly.
    PROXY_BLOCK_ALERT_RUNS = 5

    # Proxied requests are fixed-rate and one-at-a-time per healthy phone. Provider/route/device
    # failures cool only their proven scope in the durable registry; there is no shared ramp.
    # concurrency 2 roughly doubled throughput with no errors on a good link, and LinkedIn issued
    # no block at any level up to 6. The risk is the LINK, not the board, which is why the
    # throttle narrows this the moment the error rate climbs.
    JOBSPY_PROXY_CONCURRENCY = 2

    # Niche page-discovery rails. Not coverage settings -- the tier policy keeps deep pages
    # cheap; these only stop discovery growing a listing without bound.
    NICHE_UNSTOP_MAX_PAGES = 40
    NICHE_INTERNSHALA_MAX_PAGES = 100
    NICHE_INTERNSHALA_INTERNSHIP_MAX_PAGES = 20

    # =========================================================================
    # 9. LISTING MEMORY                                               (constants)
    # Per-listing history in SQLite (src/database/listing_memory.py). It replaced the Atlas
    # `source_listings` and `seen_jobs` collections on 2026-09-30.
    # =========================================================================
    # A listing seen again within this gap is the same hiring cycle (a repost is dropped, a
    # returning listing is not new). Seen again after a longer gap, it is a new cycle.
    LEDGER_GAP_DAYS = 45
    # A listing that was stored as a job is forgotten this long after it was last seen (founder,
    # 2026-09-29). Must stay above LEDGER_GAP_DAYS (45): the repost and "new episode" rules read
    # it up to that gap; the extra 15 days is headroom. It also carries the old `seen_jobs`
    # delivery clock, which had its own 60-day expiry.
    SOURCE_LISTING_TTL_DAYS = 60
    # A listing that was never stored (foreign, stale, no date, unknown location) is forgotten
    # this long after it was last seen. It is only read to catch an old listing that comes back
    # with a fresh date, and ~85% of all listings are in this group (~100,000 new a day).
    LISTING_UNPROCESSED_TTL_DAYS = 7

    # --- Listing archive (ARCHIVE_ENABLED) ---
    # A content hash (source + company + title + location + experience + description) is
    # remembered this long. While it is remembered the same content is not stored again; after
    # that it is stored again the next time it is fetched. Nothing else is tracked.
    ARCHIVE_DEDUP_DAYS = 14
    # One file per source per window of this many hours (UTC, from 00:00). 8 = three files per
    # source per day. Must cut a day into equal parts (1, 2, 3, 4, 6, 8, 12 or 24); another
    # value is treated as 8. Rows wait on the server's disk for up to one window before upload.
    ARCHIVE_FILE_HOURS = 8
    # Rows whose spool write failed (full disk, I/O error) wait in memory up to this size.
    ARCHIVE_RETRY_MAX_MB = 8
    # After this many hours of failed uploads the admins are alerted, long before the cap below.
    ARCHIVE_UPLOAD_ALERT_HOURS = 6
    # If uploads keep failing, the oldest finished local files are deleted above this size, so
    # the archive can never fill the OCI disk. (~8 GB was free on 2026-10-01.)
    ARCHIVE_MAX_LOCAL_MB = 2048
    # Object names: <prefix>/dt=YYYY-MM-DD/hour=HH/<source>.jsonl.gz (Hive-style partitions,
    # readable directly by DuckDB/Spark). v2 = one record per fetched item, as the source sent it.
    ARCHIVE_PREFIX = "archive/v2"
    LISTING_BACKUP_PREFIX = "backups/listing-memory"
    # OCI Object Storage target for the archive and the backup. Not secrets: access is granted
    # by the bucket policy on the box's instance principal, not by these names.
    OCI_BUCKET_NAME = "pigeon-feed-bucket"
    OCI_OBJECT_NAMESPACE = "axbixnx1thd9"

    # =========================================================================
    # 10. RELIABILITY AND CAPACITY                                    (constants)
    # =========================================================================
    CIRCUIT_FAIL_THRESHOLD = 3       # consecutive failing runs before a source is paused
    CIRCUIT_COOLDOWN_MINUTES = 60    # how long the breaker stays open

    # Alerts on a PROJECTION, not today's disk: jobs carry a 2-day TTL, so steady state is
    # retention x daily ingest. At ~4.7 KB/job (data + index, what M0 bills) and ~130 MB of other
    # collections, the limit is ~41k/day; 30k leaves ~25% headroom (2026-09-30: ~16-18k/day).
    CAPACITY_LIMIT_MB = 512.0
    CAPACITY_ALERT_JOBS_PER_DAY = 30000
    CAPACITY_ALERT_PROJECTED_PCT = 75.0
    CAPACITY_CHECK_H = 24.0

    # =========================================================================
    # 11. MISC                                                        (constants)
    # =========================================================================
    TEMP_DIR = "temp_files"
    FORCE_CHECK_ALL = 0

    # =========================================================================
    # KEY ROTATION AND VALIDATION
    # =========================================================================
    @staticmethod
    def get_current_api_key():
        """Return the current GEMINI API key."""
        if not Config.GEMINI_API_KEYS:
            logger.error("GEMINI API keys not configured", extra={
                "config_key": "GEMINI_API_KEYS", "event_category": "configuration",
                "status": "failed"})
            return None
        with key_lock:
            return Config.GEMINI_API_KEYS[
                Config._current_api_key_index % len(Config.GEMINI_API_KEYS)]

    @staticmethod
    def switch_to_next_api_key():
        """Rotate to the next GEMINI API key."""
        with key_lock:
            if not Config.GEMINI_API_KEYS or len(Config.GEMINI_API_KEYS) <= 1:
                logger.warning("Unable to switch GEMINI API key", extra={
                    "reason": "insufficient_keys", "event_category": "configuration"})
                return False
            Config._current_api_key_index = (
                Config._current_api_key_index + 1) % len(Config.GEMINI_API_KEYS)
            logger.info("Switched GEMINI API key", extra={
                "key_index": Config._current_api_key_index,
                "total_keys": len(Config.GEMINI_API_KEYS),
                "event_category": "configuration", "status": "success"})
            return True

    @staticmethod
    def get_current_groq_key():
        """Return the current GROQ API key."""
        if not Config.GROQ_API_KEYS:
            logger.error("GROQ API keys not configured", extra={
                "config_key": "GROQ_API_KEYS", "event_category": "configuration",
                "status": "failed"})
            return None
        with key_lock:
            return Config.GROQ_API_KEYS[
                Config._current_groq_key_index % len(Config.GROQ_API_KEYS)]

    @staticmethod
    def switch_to_next_groq_key():
        """Rotate to the next GROQ API key."""
        with key_lock:
            if not Config.GROQ_API_KEYS or len(Config.GROQ_API_KEYS) <= 1:
                logger.warning("Unable to switch GROQ API key", extra={
                    "reason": "insufficient_keys", "event_category": "configuration"})
                return False
            Config._current_groq_key_index = (
                Config._current_groq_key_index + 1) % len(Config.GROQ_API_KEYS)
            logger.info("Switched GROQ API key", extra={
                "key_index": Config._current_groq_key_index,
                "total_keys": len(Config.GROQ_API_KEYS),
                "event_category": "configuration", "status": "success"})
            return True

    @staticmethod
    def validate():
        """Fail fast if a required SECRET is missing. Only secrets can be missing now --
        everything else is a constant."""
        if not all([Config.GROQ_API_KEYS, Config.MONGO_URI,
                    Config.TELEGRAM_CHAT_ID, Config.TELEGRAM_BOT_TOKEN]):
            raise ValueError(
                "Missing required env vars in .env (check GROQ_API_KEYS and MONGO_URI)")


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
