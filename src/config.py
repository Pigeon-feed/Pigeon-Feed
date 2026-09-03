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


def _secret(prod_name, dev_name):
    """Pick the dev or prod variant of a credential."""
    return os.getenv(dev_name) if _DEV else os.getenv(prod_name)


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
    TELEGRAM_BOT_TOKEN = _secret("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_DEV")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

    # The bot service this worker delivers to. Must match the bot's own WORKER_API_KEY.
    BOT_SERVICE_URL = _secret("BOT_SERVICE_URL", "BOT_SERVICE_URL_DEV")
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
    METRICS_PORT = _int_env("METRICS_PORT", 9109)          # Prometheus port Alloy scrapes
    LOG_LEVEL = logging.DEBUG if os.getenv("LOG_LEVEL") == "DEBUG" else logging.INFO

    # =========================================================================
    # 3. SOURCE SWITCHES                                            (environment)
    # *_ENABLED runs a source at all, *_DELIVER marks its jobs pushable. Both default OFF.
    # These stay in the environment because they are how a second server runs only the
    # browser sources. See docs/source-pacing-and-server-split.md.
    # =========================================================================
    ATS_INGESTER_ENABLED = _flag("ATS_INGESTER_ENABLED")
    ATS_DELIVER = _flag("ATS_DELIVER")

    WORKDAY_ENABLED = _flag("WORKDAY_ENABLED")
    WORKDAY_DELIVER = _flag("WORKDAY_DELIVER")

    ORACLE_ENABLED = _flag("ORACLE_ENABLED")
    ORACLE_DELIVER = _flag("ORACLE_DELIVER")

    NICHE_ENABLED = _flag("NICHE_ENABLED")
    NICHE_DELIVER = _flag("NICHE_DELIVER")

    JOBSPY_ENABLED = _flag("JOBSPY_ENABLED")
    JOBSPY_DELIVER = _flag("JOBSPY_DELIVER")

    # NAUKRI_ENABLED / NAUKRI_DELIVER / NAUKRI_HEADLESS were removed 2026-08-08. Naukri is no
    # longer its own headed-browser source -- it runs inside the JobSpy tier and is gated by
    # JOBSPY_ENABLED / JOBSPY_DELIVER with the other two boards. See src/sources/naukri.py.

    WELLFOUND_ENABLED = _flag("WELLFOUND_ENABLED")
    WELLFOUND_DELIVER = _flag("WELLFOUND_DELIVER")

    # RSS discovery (Google Alerts -> pending -> enrichment). The one source ON by default.
    RSS_ENABLED = _flag("RSS_ENABLED", "1")

    # Global kill switch for the delivery worker, the single component that pushes to the bot.
    DELIVERY_ENABLED = _flag("DELIVERY_ENABLED")

    # Groq fallback for titles the category rules cannot place. OFF to spare shared quota.
    CATEGORY_LLM = _flag("CATEGORY_LLM")

    # When a job's TITLE says nothing technical, require its job-description PROSE to NAME a
    # technology before the job is kept. OFF by default and shadow-counted first: `extra` is
    # only the first 400 chars of the description, so the honest drop rate has to be observed
    # in `pipeline_ingest_complete` (`prose_only_keeps` vs `prose_only_no_tech_name`) before
    # this is flipped. Applies to prose sources only (Indeed / LinkedIn / Naukri).
    CATEGORY_PROSE_STRICT = _flag("CATEGORY_PROSE_STRICT")

    # Atlas storage projection alert (admin-only).
    CAPACITY_ALERT_ENABLED = _flag("CAPACITY_ALERT_ENABLED", "1")

    # Scheduled runs fetch shallow. Set 0 for a one-off deep backfill.
    FRESH_MODE = _flag("FRESH_MODE", "1")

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
    # Every source is a small tick draining a bounded batch; throughput is tick x batch.
    # Raise the BATCH as a catalog grows, never the tick: a long tick collects a whole
    # window of due work and fires it at once, which is what caused the CPU spikes.
    # =========================================================================
    # ats: 80 x 720 ticks = 57,600 board-fetches/day against ~37,900 boards, so the
    # 24h floor has ~1.5x headroom. The old 38,400/day left 1.4% and would have broken
    # silently as the catalog grew.
    ATS_TICK_MINUTES = 2.0
    ATS_MAX_BOARDS_PER_RUN = 80
    ATS_FETCH_WORKERS = 8

    # workday is ~76 boards, not ~37,900. A longer tick is fine because the batch is small.
    WORKDAY_TICK_MINUTES = 10.0
    WORKDAY_MAX_BOARDS_PER_RUN = 8
    WORKDAY_FETCH_WORKERS = 4

    # Oracle Recruiting Cloud. Sized like Workday, not like ATS: the same small population of
    # large enterprises, and the same "small tick, bounded batch" rule. 200 rows/request means
    # one board is usually one request, so the batch can stay small without truncating anyone.
    ORACLE_TICK_MINUTES = 10.0
    ORACLE_MAX_BOARDS_PER_RUN = 8
    ORACLE_FETCH_WORKERS = 4

    # niche: ~370 listing pages tiered between 1h and 24h works out to ~4,000 requests/day.
    NICHE_TICK_MINUTES = 2.0
    NICHE_MAX_TARGETS_PER_TICK = 8
    # Cutshort's date lives on each job's own page, so it costs one GET per job.
    NICHE_CUTSHORT_DETAIL_PER_TICK = 3

    # jobspy: one target per (term x location x site), with SEPARATE budgets because the two
    # halves consume different resources. Indeed costs only time; LinkedIn and Naukri share one
    # phone, serially.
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
    # terms are shared by design and depth on Indeed is free, so the headroom is bought rather
    # than the coverage cut: 20 calls is 32s of a 120s tick.
    JOBSPY_MAX_TARGETS_PER_TICK = 20         # non-proxied (indeed)
    # A CEILING for the throttle to discover, not a target. Measured capacity through one phone
    # was ~2 calls/min serial, so this is well above what a single device sustains -- deliberately,
    # because the ceiling has to be high enough to be worth discovering once the second phone is
    # back and concurrency is in play. The throttle holds the real rate; `proxied_deferred` says
    # whether this number is what is actually limiting us.
    #
    # NB since LinkedIn moved to its own client this number is usually NOT the binding
    # constraint -- the tick's wall-clock guard is. A LinkedIn target costs 2 search requests
    # plus one detail request per row whose title left the experience unknown (~3 at steady
    # state), and through a phone at the last measured 3.9s median that is ~9 targets in the 90s
    # guard, not 16. The two are deliberately reported apart: `proxied_deferred` counts work the
    # BUDGET refused, `jobspy_tick_timeboxed` counts work the CLOCK refused. If the logs show the
    # clock binding while the throttle sits at 1.0, the lever is proxy latency or concurrency --
    # raising this number would change nothing.
    # A CEILING for the throttle to discover, not a rate. Sized so extra phones actually pay:
    # the pace is per phone, so N devices are N x 37.5 requests/minute, and at 5 requests per
    # target three phones can serve ~34 targets in the 90s wall-clock guard. A ceiling below
    # that would silently cap the benefit of adding a device.
    #
    #   phones   req/min   targets/tick   LinkedIn sweep   worst posted->delivered
    #     1         38         11.2           2.70h              3.29h   MISSES
    #     2         75         20.0           1.52h              2.10h   ok
    #     3        112         33.6           0.90h              1.48h   ok
    #
    # The guard, not this number, is what actually stops a tick overrunning.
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
    # Deliberately shorter than the 10-day job retention. Re-processing a still-listed job is
    # a no-op upsert, and it stops the cache drifting out of step with the collection.
    LISTING_SEEN_TTL_DAYS = 7
    # Failed second-step fetches before a row is retired. Without a cap, an unresolvable row
    # is retried forever and crowds every new job out of the per-tick detail budget.
    LISTING_MAX_RESOLVE_ATTEMPTS = 3
    # Consecutive ticks that read listings but find nothing new before warning. The seen-cache
    # can only fail invisibly, so it needs its own signal. ~4h at the 2-minute tick.
    NICHE_ZERO_NEW_ALERT_TICKS = 120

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
    POLL_DORMANT_H = 168.0     # 7d: alive but never yields India jobs
    POLL_PROBATION_CHECKS = 3    # empty-India checks before a board goes dormant
    POLL_MAX_BOARD_FAILURES = 8  # consecutive errors before a board is deactivated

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
    # Caps the SmartRecruiters per-posting JD fetch (an N+1, each sleeping 0.2-0.6s).
    # Postings past the budget keep their structured experienceLevel, just no JD fallback.
    ATS_SR_MAX_DETAIL_FETCHES = 40
    # iCIMS and SuccessFactors both keep the POSTING DATE on the job page, not on the listing,
    # so their detail GET is not an experience nicety like SmartRecruiters' -- it is the only
    # thing standing between a row and `published=None` (stored, never delivered). Sized larger
    # than the SR budget for that reason, and the fetchers log `budget_exhausted` when it bites,
    # so raising it is a decision made against evidence rather than a guess.
    ATS_ICIMS_MAX_DETAIL_FETCHES = 40
    # iCIMS server-side location scope. Its boards are overwhelmingly US, so unscoped a big
    # board burns its page budget on rows the India gate rejects, and India roles past the cap
    # are never seen. "" fetches unscoped and filters client-side.
    ATS_ICIMS_LOCATION = "India"
    # Trakstar renders 25 openings and shows NO pagination control, so a single GET looks
    # complete while silently dropping the rest -- one live tenant carried 43. The undocumented
    # `limit`/`p` params both work; ask for a big page and let the walk page on from there.
    ATS_TRAKSTAR_PAGE_SIZE = 100
    # Taleo pages 25 at a time and reports a totalCount, so the walk stops on the count rather
    # than the cap in the normal case; 8 pages is 200 postings of headroom per tick.
    ATS_TALEO_MAX_PAGES = 8
    ATS_SF_MAX_DETAIL_FETCHES = 60
    # SuccessFactors listing depth. Deliberately NOT ATS_MAX_PAGES_PER_BOARD: this listing is
    # recency-ordered, so depth is backfill rather than freshness, and every row costs a paced
    # detail GET. 6 pages is 150 rows on a 25/page tenant, 60 on a 10/page one.
    ATS_SF_MAX_PAGES = 6
    # SuccessFactors server-side location facet. Verified to be a real facet, not a substring
    # match ("Indiana" returns 0 rows on a site whose "India" feed is full), so this is safe.
    # "" fetches the site unscoped and lets is_india() filter it.
    ATS_SF_LOCATION = "India"
    # Oracle: pages of 200 per board per tick. 3 covers 600 postings, which is well past the
    # India-scoped total of every tenant measured so far (the largest was 181).
    ORACLE_PAGES_PER_BOARD = 3
    # WHICH location to ask each ORC tenant to scope to -- a NAME, resolved per tenant against
    # that tenant's own facet tree, because Oracle's geography ids are per-tenant. This was
    # briefly a hardcoded id (300000000106947, Oracle's own): measured across 8 live tenants
    # it returned zero rows on 7 of them, and a zero-row board looks healthy-but-empty, so the
    # platform would have gone dormant in silence. "" disables scoping and filters client-side.
    ORACLE_SCOPE_LOCATION = "India"
    # Caps the per-requisition detail GET that buys EXPERIENCE (the date already comes on the
    # listing row, so this is a quality budget, not a deliverability one).
    ORACLE_MAX_DETAIL_FETCHES = 40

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
    JOBSPY_ALLOW_DIRECT = False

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

    # --- Embedding (src/pipeline/embed.py) ---
    # THE SINGLE SOURCE OF TRUTH FOR THE MODEL, and it is deliberately here rather than in the
    # module that uses it.
    #
    # Job vectors are written by the feed; the user's `interest_vector` is written by the BOT.
    # They are compared by cosine similarity, so they must come from the SAME model -- two
    # models means two different vector spaces and a similarity number that looks perfectly
    # valid while meaning nothing. That is not hypothetical: the feed moved to bge-small on
    # 2026-08-09 while the bot was still on MiniLM, and semantic matching (40% of the score)
    # was silently comparing across spaces until it was caught.
    #
    # The bot mirrors these three values in its own config, and a re-embedding tool reads them
    # from here rather than carrying its own copy. Change the model in ONE place, in BOTH repos,
    # and re-run the tool -- never inline a model name at a call site.
    EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
    EMBEDDING_DIM = 384
    # BGE is ASYMMETRIC. A job posting is a PASSAGE and is embedded bare. The thing doing the
    # searching -- a user's profile, a typed query -- carries this prefix. Getting it wrong does
    # not raise; it returns a valid-looking vector that simply matches worse.
    EMBEDDING_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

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
    DELIVER_DETAIL_GRACE_MINUTES = 20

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

    # --- Adaptive throttle: finds what the phones actually tolerate ---
    # Starts at half the configured proxied budget and ramps up while nothing blocks. Starting
    # low is deliberate: overshooting flags a personal phone's IP for an hour, undershooting
    # only means a slower sweep. `proxy_throttle_up/down` in the logs is the answer to "how much
    # can the phones take?", which nothing measures today.
    PROXY_THROTTLE_START = 0.5
    PROXY_THROTTLE_FLOOR = 0.15      # never drop below ~1 proxied call per tick
    PROXY_THROTTLE_RAMP_TICKS = 5    # clean ticks in a row before nudging the rate up
    # Share of a tick's proxied calls that may fail before the throttle halves. Measured
    # 2026-08-05: a healthy phone loses ~1 call in 20, a degraded one loses 5 in 12 and then 12
    # in 12, so a third is comfortably above normal noise and well below a real outage.
    PROXY_ERROR_BACKOFF_RATE = 0.34
    # Proxied requests in flight at once, scaled down by the throttle. Measured on one phone:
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
    # 9. DEDUP LEDGER                                                 (constants)
    # seen_jobs: repost memory that outlives the jobs TTL.
    # =========================================================================
    # A key seen again within this gap is a continuous repost and is dropped. Seen again
    # after a longer gap, it is a new hiring cycle and is delivered as fresh.
    LEDGER_GAP_DAYS = 21
    SEEN_TTL_DAYS = 60       # forget a key not seen for this long

    # =========================================================================
    # 10. RELIABILITY AND CAPACITY                                    (constants)
    # =========================================================================
    CIRCUIT_FAIL_THRESHOLD = 3       # consecutive failing runs before a source is paused
    CIRCUIT_COOLDOWN_MINUTES = 60    # how long the breaker stays open

    # Alerts on a PROJECTION, not today's disk: jobs carry a 10-day TTL, so steady state is
    # retention x daily ingest. At ~2.6 KB/job that is ~19.7k/day; 15k leaves ~25% headroom.
    CAPACITY_LIMIT_MB = 512.0
    CAPACITY_ALERT_JOBS_PER_DAY = 15000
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