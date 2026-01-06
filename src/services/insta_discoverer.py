import os
import time
import random
from functools import wraps
import itertools
import instaloader
from instaloader import Profile, Post
from instaloader.exceptions import (
    BadCredentialsException,
    TwoFactorAuthRequiredException,
    PrivateProfileNotFollowedException,
    ConnectionException,
    LoginRequiredException,
)
from typing import List, Optional, Dict, Any
from pydantic import ValidationError

from src.database.db import Database
from src.database.schemas import ContentItemSchema, ChannelSchema
from src.config import Config, logger

# Import the Telegram Service to send alerts
from src.notifier.bot_api_client import BotApiClient

# The single, high-trust session file created by your manual script
SESSION_FILE = "temp_files/session.json"
MAX_LOGIN_ATTEMPTS = 3

# Use a consistent User-Agent to prevent mismatch errors
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"


def handle_login_required(func):
    """
    A robust decorator that handles login-related exceptions, including
    stale sessions that cause '401 Unauthorized' errors.
    """

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except (LoginRequiredException, ConnectionException) as e:
            error_str = str(e).lower()
            if "login required" in error_str or "401 unauthorized" in error_str:
                logger.warning("Session stale or invalid, attempting re-login", extra={
                    "service": "InstaDiscoverer",
                    "method": func.__name__,
                    "event_category": "authentication",
                    "status": "stale_session"
                })
                try:
                    api_client = BotApiClient()
                    if api_client.send_session_stale_alert():
                        logger.info("Session stale alert sent successfully", extra={
                            "service": "InstaDiscoverer",
                            "event_category": "notification"
                        })
                    else:
                        logger.error("Failed to send session stale alert", extra={
                            "service": "InstaDiscoverer",
                            "event_category": "notification",
                            "status": "failed"
                        })
                except Exception as alert_e:
                    logger.error("Failed to send stale session alert", extra={
                        "service": "InstaDiscoverer",
                        "error": str(alert_e),
                        "event_category": "notification"
                    })
                if os.path.exists(SESSION_FILE):
                    logger.info("Deleting stale session file", extra={
                        "service": "InstaDiscoverer",
                        "file_path": SESSION_FILE,
                        "event_category": "cleanup"
                    })
                    os.remove(SESSION_FILE)
                self._relogin()
                if not self.client:
                    logger.error("Re-login failed, cannot continue", extra={
                        "service": "InstaDiscoverer",
                        "event_category": "authentication",
                        "status": "failed"
                    })
                    return None
                logger.info("Re-login successful, retrying operation", extra={
                    "service": "InstaDiscoverer",
                    "method": func.__name__,
                    "event_category": "authentication"
                })
                try:
                    return func(self, *args, **kwargs)
                except Exception as e2:
                    logger.error("Operation failed after successful re-login", extra={
                        "service": "InstaDiscoverer",
                        "method": func.__name__,
                        "error": str(e2),
                        "event_category": "authentication",
                        "status": "failed"
                    })
                    return None
            else:
                raise
        except Exception as e:
            logger.error("Exception in decorated method", extra={
                "service": "InstaDiscoverer",
                "method": func.__name__,
                "error": str(e),
                "event_category": "operation"
            })
            raise

    return wrapper


def login_to_instagram() -> Optional[instaloader.Instaloader]:
    """
    Handles Instagram login with a robust, multi-stage process. This version
    is "hardened" with longer delays to avoid triggering security blocks.
    """
    L = instaloader.Instaloader(
        user_agent=USER_AGENT, request_timeout=30.0, fatal_status_codes=[400, 403, 429]
    )
    L.compress_json = False

    try:
        if not os.path.exists(SESSION_FILE):
            raise FileNotFoundError

        username_for_load = Config.INSTA_ACCOUNTS[0][0]
        logger.info(
            "Attempting to load high-trust session",
            extra={
                "service": "InstaDiscoverer",
                "event_category": "authentication",
                "file_path": SESSION_FILE,
                "username": username_for_load,
            },
        )
        L.load_session_from_file(username_for_load, SESSION_FILE)

        logger.info("Validating loaded session", extra={"service": "InstaDiscoverer", "event_category": "authentication"})
        test_url = "https://www.instagram.com/accounts/edit/"
        resp = L.context._session.get(test_url)
        logger.info(
            "Session validation HTTP response",
            extra={
                "service": "InstaDiscoverer",
                "event_category": "authentication",
                "test_url": test_url,
                "status_code": resp.status_code,
            },
        )
        if resp.status_code == 200 and "profilePage" in resp.text:
            logger.info(
                "Session is valid",
                extra={
                    "service": "InstaDiscoverer",
                    "event_category": "authentication",
                    "username": getattr(L.context, "username", None),
                },
            )
            return L
        else:
            raise ConnectionException(
                "Session validation failed: likely redirected to login or error page."
            )

    except (FileNotFoundError, ConnectionException) as e:
        if isinstance(e, FileNotFoundError):
            logger.warning("No session file found. Proceeding to password login.", extra={"service": "InstaDiscoverer", "event_category": "authentication"})
        else:
            logger.warning(
                "Loaded session invalid or expired",
                extra={
                    "service": "InstaDiscoverer",
                    "event_category": "authentication",
                    "file_path": SESSION_FILE,
                    "error_details": str(e),
                },
            )
            try:
                api_client = BotApiClient()
                if api_client.send_session_invalid_alert():
                    logger.info("Telegram session invalid alert requested", extra={"service": "InstaDiscoverer", "event_category": "notification", "status": "sent"})
                else:
                    logger.error("Telegram session invalid alert failed", extra={"service": "InstaDiscoverer", "event_category": "notification", "status": "failed"})
            except Exception as alert_e:
                logger.exception("Failed to send Telegram 'session invalid' alert", extra={"service": "InstaDiscoverer", "event_category": "notification", "error_type": type(alert_e).__name__, "error_details": str(alert_e)})
            if os.path.exists(SESSION_FILE):
                os.remove(SESSION_FILE)
                logger.info("Removed stale session file", extra={"service": "InstaDiscoverer", "file_path": SESSION_FILE, "event_category": "cleanup"})
    except Exception as e:
        logger.exception("Unexpected error loading session; falling back to credential login", extra={"service": "InstaDiscoverer", "event_category": "authentication", "error_type": type(e).__name__, "error_details": str(e)})
        if os.path.exists(SESSION_FILE):
            os.remove(SESSION_FILE)

    logger.info("Fallback login with credentials starting", extra={"service": "InstaDiscoverer", "event_category": "authentication"})
    accounts_to_try = random.sample(Config.INSTA_ACCOUNTS, len(Config.INSTA_ACCOUNTS))

    for attempt, (username, password) in enumerate(accounts_to_try):
        sleep_duration = random.uniform(15, 30)
        logger.info("Pausing before next login attempt", extra={"service": "InstaDiscoverer", "event_category": "authentication", "pause_seconds": round(sleep_duration, 1)})
        time.sleep(sleep_duration)

        logger.info(
            "Login attempt",
            extra={
                "service": "InstaDiscoverer",
                "event_category": "authentication",
                "attempt": attempt + 1,
                "attempts_total": len(accounts_to_try),
                "username": username,
            },
        )
        try:
            L.login(username, password)
            logger.info("Login successful", extra={"service": "InstaDiscoverer", "event_category": "authentication", "username": username, "status": "success"})
            L.save_session_to_file(SESSION_FILE)
            logger.info("Saved new session file", extra={"service": "InstaDiscoverer", "event_category": "authentication", "file_path": SESSION_FILE, "username": username, "status": "saved"})
            return L
        except (BadCredentialsException, TwoFactorAuthRequiredException) as e:
            logger.error(
                "Login failed for account",
                extra={
                    "service": "InstaDiscoverer",
                    "event_category": "authentication",
                    "username": username,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                    "requires_manual_intervention": True,
                },
            )
            continue
        except ConnectionException as e:
            logger.error("Connection error during login attempt", extra={"service": "InstaDiscoverer", "event_category": "authentication", "username": username, "error_details": str(e)})
            continue
        except Exception as e:
            logger.exception("Unexpected error during login attempt", extra={"service": "InstaDiscoverer", "event_category": "authentication", "username": username, "error_type": type(e).__name__, "error_details": str(e)})

    logger.error("All session and password login attempts have failed", extra={"service": "InstaDiscoverer", "event_category": "authentication", "status": "failed"})
    return None


def _extract_media_urls_from_post(post: Post) -> List[str]:
    """Extracts media URLs from an Instaloader Post object."""
    urls = []
    if post.is_video:
        if post.video_url:
            urls.append(post.video_url)
    elif post.mediacount > 1:  # Album
        for node in post.get_sidecar_nodes():
            if node.is_video:
                if node.video_url:
                    urls.append(node.video_url)
            else:
                if node.display_url:
                    urls.append(node.display_url)
    else:  # Single image
        if post.url:
            urls.append(post.url)
    return urls


# --- ALL OTHER FUNCTIONS (No changes needed) ---
def _create_content_item_from_post(
    post: Post, channel_id: str, channel_priority: int
) -> Optional[ContentItemSchema]:
    try:
        post_type = "unknown"
        prefix = "p"
        if post.is_video:
            post_type = "video"
            if post.video_duration < 90:
                post_type = "reel"
                prefix = "reel"
        elif post.mediacount > 1:
            post_type = "album"
        else:
            post_type = "post"

        return ContentItemSchema(
            id=post.shortcode,
            platform="instagram",
            source_url=f"https://www.instagram.com/{prefix}/{post.shortcode}/",
            channel_username=channel_id,
            priority=channel_priority,
            status="pending",
            discovery_source=f"channel:{channel_id}",
            upload_date=post.date,
            text_content=post.caption if post.caption else "",
            reply_count=post.comments,
            likes=post.likes,
            media_urls=_extract_media_urls_from_post(post),
            view_count=post.video_view_count if post.is_video else None,
            post_type=post_type,
        )
    except (ValidationError, KeyError, TypeError) as e:
        logger.warning(
            f"Skipping post due to parsing error for shortcode {post.shortcode}. Error: {e}"
        )
        return None


def analyze_channel_info(user_info: Profile) -> Dict[str, Any]:
    if not user_info:
        logger.error("Received None for user_info in analyze_channel_info.")
        return {}
    smart_data = {
        "follower_count": user_info.followers,
        "media_count": user_info.mediacount,
        "biography": user_info.biography,
        "is_active": not user_info.is_private,
    }
    base_priority = 1
    category = "General"
    search_text = (
        (user_info.biography if user_info.biography else "")
        + " "
        + (user_info.username if user_info.username else "")
    ).lower()
    tech_keywords = [
        "tech",
        "software",
        "developer",
        "coding",
        "python",
        "react",
        "javascript",
        "data science",
        "ai",
        "ml",
        "artificial intelligence",
        "machine learning",
        "cybersecurity",
        "devops",
        "cloud",
        "programming",
    ]
    job_keywords = [
        "jobs",
        "hiring",
        "career",
        "internship",
        "recruiting",
        "job alert",
        "opportunity",
        "opportunities",
    ]
    study_keywords = [
        "studygram",
        "learn",
        "education",
        "tutorial",
        "student",
        "university",
        "notes",
    ]
    news_keywords = ["news", "updates", "daily", "breaking"]
    if any(kw in search_text for kw in tech_keywords):
        base_priority = 5
        category = "Tech"
    elif any(kw in search_text for kw in job_keywords):
        base_priority = 6
        category = "Jobs"
    elif any(kw in search_text for kw in study_keywords):
        base_priority = 4
        category = "Study"
    if any(kw in search_text for kw in news_keywords):
        base_priority += 2
    if user_info.is_verified:
        base_priority = int(base_priority * 1.5)
    if smart_data["follower_count"] > 500_000:
        base_priority += 2
    elif smart_data["follower_count"] > 100_000:
        base_priority += 1
    if smart_data["media_count"] < 50:
        base_priority = 1
    final_priority = min(max(base_priority, 1), 10)
    smart_data["priority"] = final_priority
    smart_data["category"] = category
    if final_priority >= 8:
        smart_data["fetch_frequency_hours"] = 8
        smart_data["max_posts_to_fetch"] = 10
        smart_data["posts_to_fetch"] = 9
    elif final_priority >= 5:
        smart_data["fetch_frequency_hours"] = 12
        smart_data["max_posts_to_fetch"] = 20
        smart_data["posts_to_fetch"] = 7
    else:
        smart_data["fetch_frequency_hours"] = 24
        smart_data["max_posts_to_fetch"] = 30
        smart_data["posts_to_fetch"] = 5
    return smart_data


def analyze_post_priority(post_item: ContentItemSchema) -> int:
    search_text = (post_item.text_content or "").lower()
    urgent_keywords = [
        "breaking",
        "announcement",
        "now hiring",
        "urgent",
        "alert",
        "job opening",
        "important update",
        "opportunity",
        "apply now",
        "deadline",
        "full-time",
        "internship",
        "job alert",
    ]
    value_keywords = [
        "tutorial",
        "guide",
        "roadmap",
        "free resource",
        "deep dive",
        "cheatsheet",
        "interview tips",
        "how to",
        "explained",
        "case study",
        "common mistakes",
        "vs",
        "best practices",
    ]
    NEGATIVE_KEYWORDS = [
        "giveaway",
        "comment to win",
        "tag a friend",
        "personal update",
        "merch",
        "collab",
        "sponsored",
        "DM me",
        "comment",
        "holiday",
        "personal update",
        "discount",
        "sale",
        "coupon",
        "link in bio",
    ]
    new_priority = post_item.priority
    if any(kw in search_text for kw in urgent_keywords):
        new_priority += 3
    elif any(kw in search_text for kw in NEGATIVE_KEYWORDS):
        new_priority -= 3
    elif any(kw in search_text for kw in value_keywords):
        new_priority += 2
    if post_item.likes and post_item.likes > 20000:
        new_priority += 2
    elif post_item.likes and post_item.likes > 5000:
        new_priority += 1
    if post_item.post_type == "album":
        new_priority += 1
    elif post_item.post_type == "reel":
        new_priority -= 1
    else:
        new_priority -= 2
    return min(max(new_priority, 1), 10)


class InstaDiscovererService:
    def __init__(self):
        self.db = Database()
        self.client = login_to_instagram()

    def _relogin(self):
        """A dedicated method to handle re-authentication."""
        logger.info(
            "Attempting re-login",
            extra={
                "service": "InstaDiscoverer",
                "event_category": "authentication",
                "pipeline_stage": "relogin",
            },
        )
        self.client = login_to_instagram()

    @handle_login_required
    def _get_user_info(self, username: str) -> Optional[Profile]:
        try:
            profile = instaloader.Profile.from_username(self.client.context, username)
            return profile
        except PrivateProfileNotFollowedException:
            logger.warning("Profile is private and not followed", extra={"service": "InstaDiscoverer", "event_category": "discovery", "username": username, "status": "private"})
            return None
        except Exception as e:
            logger.exception("Failed to fetch user info", extra={"service": "InstaDiscoverer", "event_category": "discovery", "username": username, "error_type": type(e).__name__, "error_details": str(e)})
            raise

    @handle_login_required
    def _fetch_posts(self, profile: Profile, amount: int) -> List[Post]:
        logger.info("Fetching posts for user", extra={"service": "InstaDiscoverer", "event_category": "discovery", "username": getattr(profile, "username", None), "amount": amount})
        try:
            posts = list(itertools.islice(profile.get_posts(), amount))
            logger.info("Fetched posts successfully", extra={"service": "InstaDiscoverer", "event_category": "discovery", "fetched_count": len(posts)})
            return posts
        except Exception as e:
            logger.exception("Failed to fetch posts", extra={"service": "InstaDiscoverer", "event_category": "discovery", "username": getattr(profile, "username", None), "error_type": type(e).__name__, "error_details": str(e)})
            raise

    def run_bootstrap_for_channel(self, channel: ChannelSchema):
        logger.info("Bootstrap starting for channel", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id})
        user_info = self._get_user_info(channel.id)
        if not user_info:
            logger.error("Could not fetch channel info; skipping bootstrap", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id, "status": "missing_user_info"})
            self.db.mark_channel_checked(channel.id)
            return
        smart_data = analyze_channel_info(user_info)
        posts_to_fetch = smart_data.get(
            "posts_to_fetch", getattr(channel, "max_posts_to_fetch", 10)
        )
        self.db.update_channel_info(channel.id, smart_data)
        logger.info("Channel info updated", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id})
        if isinstance(channel, dict):
            channel = ChannelSchema(**channel)
        channel = channel.model_copy(update=smart_data)
        if not channel.is_active:
            logger.warning("Channel is private; deactivating", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id, "status": "deactivated"})
            self.db.mark_channel_bootstrapped(channel.id, None)
            return
        logger.info("Fetching posts for channel", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id, "posts_to_fetch": posts_to_fetch})
        posts = self._fetch_posts(user_info, posts_to_fetch)
        if not posts:
            logger.info("No posts found during bootstrap", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id})
            self.db.mark_channel_bootstrapped(channel.id, None)
            return
        items_to_add: List[ContentItemSchema] = []
        for post in posts:
            item = _create_content_item_from_post(post, channel.id, channel.priority)
            if item:
                item.priority = analyze_post_priority(item)
                items_to_add.append(item)
        if items_to_add:
            added_count = self.db.add_content_items(items_to_add)
            latest_shortcode = items_to_add[0].id
            self.db.mark_channel_bootstrapped(channel.id, latest_shortcode)
            logger.info("Bootstrap completed for channel", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id, "added_count": added_count, "status": "success"})
        else:
            logger.warning("Could not process any posts after fetching; will retry later", extra={"service": "InstaDiscoverer", "event_category": "bootstrap", "channel_id": channel.id})
            self.db.mark_channel_checked(channel.id)

    def run_scheduled_check(self, channel: ChannelSchema):
        logger.info("Scheduled regular check for channel", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id})
        user_info = self._get_user_info(channel.id)
        if not user_info:
            self.db.mark_channel_checked(channel.id)
            return
        posts_to_fetch = channel.posts_to_fetch + 3
        logger.info("Fetching latest posts for scheduled check", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id, "posts_to_fetch": posts_to_fetch})
        posts = self._fetch_posts(user_info, posts_to_fetch)
        if not posts:
            logger.info("No posts found in scheduled check", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id, "status": "no_posts"})
            self.db.mark_channel_checked(channel.id)
            return
        all_fetched_ids = [post.shortcode for post in posts]
        existing_ids = self.db.filter_existing_ids(all_fetched_ids)
        logger.info("Existing posts filtered", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id, "existing_count": len(existing_ids)})
        new_items_to_add: List[ContentItemSchema] = []
        for post in posts:
            if post.shortcode not in existing_ids:
                item = _create_content_item_from_post(
                    post, channel.id, channel.priority
                )
                if item:
                    item.priority = analyze_post_priority(item)
                    new_items_to_add.append(item)
        if new_items_to_add:
            added_count = self.db.add_content_items(new_items_to_add)
            latest_shortcode = new_items_to_add[0].id
            self.db.update_channel_after_fetch(channel.id, latest_shortcode)
            logger.info("New posts added for channel", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id, "added_count": added_count, "status": "success"})
        else:
            logger.info("No new posts found for channel", extra={"service": "InstaDiscoverer", "event_category": "discovery", "channel_id": channel.id, "status": "no_new_posts"})
            self.db.mark_channel_checked(channel.id)

    def run_once(self):
        """
        Main entry point for the service. Now sends specific Telegram alerts on failure.
        """
        start_time = time.time()
        logger.info("Discoverer service run started", extra={
            "service": "InstaDiscoverer",
            "event_category": "job_lifecycle",
            "pipeline_stage": "discovery"
        })
        
        if not self.client:
            logger.critical("Instagram client not initialized", extra={
                "service": "InstaDiscoverer",
                "event_category": "initialization",
                "status": "failed"
            })
            logger.info("Sending total login failure alert", extra={
                "service": "InstaDiscoverer",
                "event_category": "notification"
            })
            try:
                api_client = BotApiClient()
                if api_client.send_total_login_failure_alert():
                    logger.info("Total login failure alert sent successfully", extra={
                        "service": "InstaDiscoverer",
                        "event_category": "notification",
                        "status": "success"
                    })
                else:
                    logger.error("Failed to send total login failure alert", extra={
                        "service": "InstaDiscoverer",
                        "event_category": "notification",
                        "status": "failed"
                    })
            except Exception as e:
                logger.error("Failed to send login failure alert", extra={
                    "service": "InstaDiscoverer",
                    "error": str(e),
                    "event_category": "notification"
                })
            logger.critical("Aborting service run, manual session creation required", extra={
                "service": "InstaDiscoverer",
                "event_category": "job_lifecycle",
                "status": "aborted"
            })
            return

        try:
            if Config.FORCE_CHECK_ALL == 1:
                channels_to_check = self.db.get_all_channels()
            else:
                channels_to_check = self.db.get_due_channels()
        except Exception as e:
            logger.error("Failed to get channels from database", extra={
                "service": "InstaDiscoverer",
                "error": str(e),
                "event_category": "storage",
                "status": "failed"
            })
            return

        if not channels_to_check:
            duration_ms = (time.time() - start_time) * 1000
            logger.info("Discoverer service completed, no channels due", extra={
                "service": "InstaDiscoverer",
                "event_category": "job_lifecycle",
                "pipeline_stage": "discovery",
                "duration_ms": duration_ms,
                "status": "no_content"
            })
            return

        logger.info("Channels to process retrieved", extra={
            "service": "InstaDiscoverer",
            "channel_count": len(channels_to_check),
            "event_category": "discovery",
            "pipeline_stage": "discovery"
        })

        for channel in channels_to_check:
            try:
                if isinstance(channel, dict):
                    channel = ChannelSchema(**channel)
                if not getattr(channel, "is_bootstrapped", False):
                    self.run_bootstrap_for_channel(channel)
                else:
                    self.run_scheduled_check(channel)
                logger.info("Channel processing completed", extra={
                    "service": "InstaDiscoverer",
                    "channel_id": channel.id,
                    "event_category": "discovery",
                    "pipeline_stage": "discovery"
                })
                pause_duration = random.uniform(180, 480)
                logger.info("Pausing between requests", extra={
                    "service": "InstaDiscoverer",
                    "pause_seconds": round(pause_duration, 1),
                    "event_category": "discovery"
                })
                time.sleep(pause_duration)
            except Exception as e:
                channel_id = getattr(channel, "id", "N/A")
                logger.exception("Critical error processing channel", extra={
                    "service": "InstaDiscoverer",
                    "channel_id": channel_id,
                    "event_category": "discovery",
                    "pipeline_stage": "discovery",
                    "status": "failed"
                })
                if channel_id != "N/A":
                    self.db.mark_channel_checked(channel_id)
                continue
        
        duration_ms = (time.time() - start_time) * 1000
        logger.info("Discoverer service run completed", extra={
            "service": "InstaDiscoverer",
            "channels_processed": len(channels_to_check),
            "event_category": "job_lifecycle",
            "pipeline_stage": "discovery",
            "duration_ms": duration_ms,
            "status": "success"
        })