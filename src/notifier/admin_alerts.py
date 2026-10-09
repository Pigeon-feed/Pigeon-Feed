import requests
from src.config import Config, logger

class BotApiClient:
    def __init__(self):
        self.base_url = Config.BOT_SERVICE_URL
        self.api_key = Config.WORKER_API_KEY
        
        if not self.base_url or not self.api_key:
            # We log a warning instead of crashing, allowing the app to run without alerts if needed
            logger.warning("BOT_SERVICE_URL or WORKER_API_KEY not set. Alerts will fail.")
            
        self.headers = {"Authorization": f"Bearer {self.api_key}"}

    def _send_request(self, endpoint: str, payload: dict) -> bool:
        """Internal helper to handle the request logic."""
        if not self.base_url or not self.api_key:
            return False

        url = f"{self.base_url}/api/v1/{endpoint}"
        try:
            response = requests.post(url, json=payload, headers=self.headers, timeout=(5, 30))
            if response.status_code == 200:
                logger.info(f"Successfully sent {endpoint} to Bot Service.")
                return True
            else:
                logger.error(f"Failed to send {endpoint}: {response.status_code} - {response.text}")
                return False
        except requests.RequestException as e:
            logger.error(f"Error connecting to Bot Service API ({endpoint}): {e}")
            return False

    def send_broadcast(self, message: str, parse_mode: str = "HTML") -> bool:
        """Triggers a generic broadcast on the Bot Service."""
        return self._send_request("broadcast", {"message_text": message, "parse_mode": parse_mode})
        
    def send_processed_job_alert(self, job_data: dict, job_id: str) -> bool:
        """Sends a structured, processed job alert to the Bot Service."""
        # Using a dedicated try/except here because the endpoint expects raw job_data, not a wrapped payload
        url = f"{self.base_url}/api/v1/job-alert"
        logger.info(f"Sending processed job alert", extra={"job_id": job_id, "event_category": "job_alert", "status": "sending"})
        try:
            response = requests.post(url, json=job_data, job_id=job_id, headers=self.headers, timeout=15)
            if response.status_code == 200:
                logger.info("Successfully sent job alert.")
                return True
            else:
                logger.error(f"Failed job alert", extra={
                    "job_id": job_id,
                    "event_category": "job_alert",
                    "status_code": response.status_code,
                    "response_text": response.text,
                })
                return False
        except requests.RequestException as e:
            logger.error(f"Connection error for job alert: {e}")
            return False

    def send_admin_alert(self, message: str, parse_mode: str = "HTML") -> bool:
        """Sends an admin-only alert via the Bot Service."""
        return self._send_request("admin-alert", {"message_text": message, "parse_mode": parse_mode})

    # --- SPECIFIC ALERTS ---

    def send_api_critical_alert(self, title: str, error_details: str, action_required: str) -> bool:
        """
        Sends a dynamic critical alert for API/AI failures.
        """
        message = (
            f"<b>🚨 CRITICAL: {title} 🚨</b>\n\n"
            f"<b>Error Details:</b>\n{error_details}\n\n"
            f"<b>ACTION REQUIRED:</b>\n{action_required}"
        )
        return self.send_admin_alert(message)

    def send_source_down_alert(self, source: str, failures: int, cooldown_until,
                               last_error: str = "") -> bool:
        """Circuit breaker opened for a source (Phase 3): it failed N runs in a row and is
        auto-paused for a cooldown. Fired once, when the breaker trips."""
        until = cooldown_until.strftime("%H:%M UTC") if cooldown_until else "?"
        message = (
            f"<b>🔴 SOURCE PAUSED: {source} 🔴</b>\n\n"
            f"Failed <b>{failures}</b> runs in a row — circuit breaker OPEN.\n"
            f"Auto-paused until <b>{until}</b> (will retry after).\n\n"
            f"<b>Last error:</b>\n<code>{(last_error or 'n/a')[:300]}</code>"
        )
        return self.send_admin_alert(message)


    def send_site_blocked_alert(self, site: str, runs: int, reason: str, proxies=None) -> bool:
        """A job board is refusing us (429 / 406 recaptcha / 403), not erroring.

        Worth its own alert because the action is physical: the proxies are mobile phones and
        rotation is manual, so the fix is usually "toggle airplane mode". Fired once per block
        episode, not once per tick -- rotation interrupts the founder's own hotspot, so this must
        not cry wolf.
        """
        health = ""
        for p in (proxies or []):
            health += (f"\n  {p.get('proxy')}: "
                       f"{'ok' if p.get('healthy') else 'benched'} "
                       f"({p.get('blocks', 0)} blocks, {p.get('errors', 0)} errors)")
        message = (
            f"<b>🟡 BOARD BLOCKING US: {site} 🟡</b>\n\n"
            f"Refused on <b>{runs}</b> consecutive runs.\n"
            f"<b>Reason:</b> <code>{(reason or 'n/a')[:200]}</code>\n"
            f"<b>Proxies:</b><code>{health or ' none configured'}</code>\n\n"
            f"<b>ACTION:</b> toggle airplane mode on the phone above to get a new IP.\n"
            f"This board does NOT recover on its own -- measured, a burned IP was still "
            f"refused 3 hours later. Other boards keep using this phone normally."
        )
        return self.send_admin_alert(message)

    def send_phone_pool_outage_alert(self, minutes: int, proxies=None) -> bool:
        """Every configured phone has lacked a confirmed healthy circuit for a sustained time."""
        states = "".join(
            f"\n  {row.get('proxy')}: {row.get('state', 'unknown')}"
            for row in (proxies or [])
        )
        message = (
            "<b>🔴 ALL PHONE PROXIES UNAVAILABLE 🔴</b>\n\n"
            f"No configured phone has been confirmed healthy for <b>{int(minutes)} minutes</b>."
            f"\n<b>State:</b><code>{states or ' none configured'}</code>\n\n"
            "LinkedIn and Naukri cannot run until one phone answers a recovery request. "
            "Check the phone connections and Proxidize."
        )
        return self.send_admin_alert(message)

    def send_phone_pool_recovered_alert(self, proxy: str) -> bool:
        message = (
            "<b>🟢 PHONE PROXY RECOVERED</b>\n\n"
            f"<code>{proxy}</code> answered successfully. LinkedIn and Naukri phone work can "
            "run again."
        )
        return self.send_admin_alert(message)

    def send_scraper_broken_alert(self, site: str, reason: str) -> bool:
        """The scraper failed in a way that is NOT a refusal — a schema change, a bad site name,
        or the library breaking against a site redesign. Rotating an IP will not fix this."""
        message = (
            f"<b>🔴 SCRAPER BROKEN: {site} 🔴</b>\n\n"
            f"Failed in a way that is not a block, so a new IP will not help.\n"
            f"<b>Detail:</b> <code>{(reason or 'n/a')[:250]}</code>\n\n"
            f"<b>CHECK:</b> whether the site changed shape, and whether python-jobspy has an "
            f"upstream fix. This is the case the per-site seam exists for."
        )
        return self.send_admin_alert(message)

    def send_listing_starvation_alert(self, ticks: int, rows_seen: int, hours: float) -> bool:
        """The listing tier is READING pages but never finding anything new.

        This needs its own alert because it is the one failure that looks completely healthy
        from every other angle: the seen-URL cache wrongly answers "already processed", so
        every fetch still returns 200, no exception is raised, no circuit breaker trips, and
        `source_zero_fetch` stays quiet because rows genuinely ARE being fetched. The only
        visible symptom is that the feed silently stops producing jobs.

        Fired once per episode, when no new row has been found for NICHE_ZERO_NEW_ALERT_HOURS of
        reading -- not on every page after.
        """
        message = (
            f"<b>🟠 LISTING TIER PRODUCING NOTHING 🟠</b>\n\n"
            f"No new listing for <b>{hours:.1f}h</b> while pages kept being read "
            f"(<b>{ticks}</b> pages in a row with <b>0</b> new jobs).\n"
            f"The last page still read <b>{rows_seen}</b> rows, so fetching is fine.\n\n"
            f"<b>Likely cause:</b> the seen-URL cache is wrongly reporting everything as "
            f"already processed.\n"
            f"<b>CHECK:</b> <code>seen_listings</code> in the registry DB, and the "
            f"<code>feed_listing_rows_new_total</code> metric per source."
        )
        return self.send_admin_alert(message)

    def send_capacity_alert(self, reason: str, ingest_24h: int, used_mb: float,
                            pct: float, projected_mb: float, retention_days: int) -> bool:
        """Atlas M0 capacity warning. Admin-only (same `admin-alert` endpoint as every other
        alert here) -- capacity is an operator concern, never a user-facing broadcast.

        Fired on a *projection*, not on current usage: jobs carry a TTL, so the steady state is
        `retention_days x daily_ingest`. Waiting for the disk to actually fill would mean
        alerting after writes have already started failing.
        """
        message = (
            f"<b>⚠️ STORAGE: {reason} ⚠️</b>\n\n"
            f"Ingest (24h): <b>{ingest_24h:,}</b> jobs\n"
            f"Now: <b>{used_mb:.0f} MB</b> ({pct:.0f}% of 512 MB)\n"
            f"Projected steady state: <b>{projected_mb:.0f} MB</b> "
            f"at {retention_days}d retention\n\n"
            f"<b>ACTION:</b> lower retention (RETENTION_DAYS), prune untracked docs, "
            f"or move off M0."
        )
        return self.send_admin_alert(message)


def try_admin_alert(send) -> bool:
    """Best-effort wrapper: build a BotApiClient + call `send(client)`; never raises
    (an alert failure must not break the pipeline run that triggered it)."""
    try:
        return bool(send(BotApiClient()))
    except Exception:
        logger.exception("Admin alert failed to send", extra={"event": "admin_alert_failed"})
        return False
