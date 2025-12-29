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
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for insta_discoverer logs
logger = get_category_logger("insta_discoverer")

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
                logger.warning(
                    f"Session is stale or invalid during call to '{func.__name__}'. "
                    f"Error: {e}. Attempting to re-login..."
                )
                try:
                    api_client = BotApiClient()
                    if api_client.send_session_stale_alert(): # Method call looks the same!
                        logger.info("✅ Telegram alert request sent successfully.")
                    else:
                        logger.error("❌ Failed to send Telegram alert request.")
                except Exception as alert_e:
                    logger.error(
                        f"❌ Failed to send Telegram 'stale session' alert: {alert_e}"
                    )
                if os.path.exists(SESSION_FILE):
                    logger.info(f"Deleting stale session file: {SESSION_FILE}")
                    os.remove(SESSION_FILE)
                self._relogin()
                if not self.client:
                    logger.error(
                        "Re-login failed. Could not continue with the operation."
                    )
                    return None
                logger.info("Re-login successful. Retrying the original operation...")
                try:
                    return func(self, *args, **kwargs)
                except Exception as e2:
                    logger.error(
                        f"Operation '{func.__name__}' failed even after a successful re-login. Error: {e2}"
                    )
                    return None
            else:
                raise
        except Exception as e:
            logger.error(
                f"An unexpected error occurred in '{func.__name__}': {e}", exc_info=True
            )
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
        logger.info(f"Attempting to load high-trust session from '{SESSION_FILE}'...")
        L.load_session_from_file(username_for_load, SESSION_FILE)

        logger.info("Validating loaded session...")
        test_url = "https://www.instagram.com/accounts/edit/"
        resp = L.context._session.get(test_url)
        logger.info(f"Direct GET to {test_url}: status {resp.status_code}")
        if resp.status_code == 200 and "profilePage" in resp.text:
            logger.info(
                f"✅ Session is valid for user '{L.context.username}'. Ready to go!"
            )
            return L
        else:
            raise ConnectionException(
                "Session validation failed: likely redirected to login or error page."
            )

    except (FileNotFoundError, ConnectionException) as e:
        if isinstance(e, FileNotFoundError):
            logger.warning("No session file found. Proceeding to password login.")
        else:
            logger.warning(
                f"Session from '{SESSION_FILE}' is invalid or expired ({e}). Deleting it and attempting password login."
            )
            try:
                api_client = BotApiClient()
                if api_client.send_session_invalid_alert():
                    logger.info("✅ Telegram alert request sent successfully.")
                else:
                    logger.error("❌ Failed to send Telegram alert request.")
            except Exception as alert_e:
                logger.error(
                    f"❌ Failed to send Telegram 'session invalid' alert: {alert_e}"
                )
            if os.path.exists(SESSION_FILE):
                os.remove(SESSION_FILE)
    except Exception as e:
        logger.error(
            f"An unexpected error occurred loading the session: {e}. Proceeding to password login."
        )
        if os.path.exists(SESSION_FILE):
            os.remove(SESSION_FILE)

    logger.info("--- Attempting fallback login with credentials ---")
    accounts_to_try = random.sample(Config.INSTA_ACCOUNTS, len(Config.INSTA_ACCOUNTS))

    for attempt, (username, password) in enumerate(accounts_to_try):
        sleep_duration = random.uniform(15, 30)
        logger.info(f"Waiting for {sleep_duration:.1f} seconds before login attempt...")
        time.sleep(sleep_duration)

        logger.info(
            f"Login attempt #{attempt + 1}/{len(accounts_to_try)} with username: '{username}'"
        )
        try:
            L.login(username, password)
            logger.info(f"✅ Login successful for '{username}'.")
            L.save_session_to_file(SESSION_FILE)
            logger.info(
                f"✅ Saved new, valid session to '{SESSION_FILE}' for future runs."
            )
            return L
        except (BadCredentialsException, TwoFactorAuthRequiredException) as e:
            logger.error(
                f"❌ Login for '{username}' failed: {e}. This account needs manual intervention. Trying next account."
            )
            continue
        except ConnectionException as e:
            logger.error(f"❌ A connection error occurred with '{username}': {e}")
            continue
        except Exception as e:
            logger.error(
                f"❌ An unexpected error occurred while logging in with '{username}': {e}"
            )

    logger.error("❌ All session and password login attempts have failed.")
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
            "Session expired or invalid. Attempting to establish a new session."
        )
        self.client = login_to_instagram()

    @handle_login_required
    def _get_user_info(self, username: str) -> Optional[Profile]:
        try:
            profile = instaloader.Profile.from_username(self.client.context, username)
            return profile
        except PrivateProfileNotFollowedException:
            logger.warning(f"⚠ Profile @{username} is private and not followed.")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch user info for @{username}. Error: {e}")
            raise

    @handle_login_required
    def _fetch_posts(self, profile: Profile, amount: int) -> List[Post]:
        logger.info(f"Fetching {amount} posts for user {profile.username}.")
        try:
            posts = list(itertools.islice(profile.get_posts(), amount))
            logger.info(f"Successfully fetched {len(posts)} posts.")
            return posts
        except Exception as e:
            logger.error(f"Failed to fetch posts for {profile.username}. Error: {e}")
            raise

    def run_bootstrap_for_channel(self, channel: ChannelSchema):
        logger.info(f"🚀 BOOTSTRAPPING new channel: @{channel.id}")
        user_info = self._get_user_info(channel.id)
        if not user_info:
            logger.error(f"Could not fetch info for @{channel.id}. Skipping bootstrap.")
            self.db.mark_channel_checked(channel.id)
            return
        smart_data = analyze_channel_info(user_info)
        posts_to_fetch = smart_data.get(
            "posts_to_fetch", getattr(channel, "max_posts_to_fetch", 10)
        )
        self.db.update_channel_info(channel.id, smart_data)
        logger.info(f"Updated @{channel.id} with new channel info.")
        if isinstance(channel, dict):
            channel = ChannelSchema(**channel)
        channel = channel.model_copy(update=smart_data)
        if not channel.is_active:
            logger.warning(f"Channel @{channel.id} is private. Deactivating.")
            self.db.mark_channel_bootstrapped(channel.id, None)
            return
        logger.info(
            f"Fetching posts for @{channel.id} with posts_to_fetch={posts_to_fetch}"
        )
        posts = self._fetch_posts(user_info, posts_to_fetch)
        if not posts:
            logger.info(f"No posts found for @{channel.id}. Marking as bootstrapped.")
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
            logger.info(
                f"✅ Bootstrap complete for @{channel.id}. Added {added_count} posts."
            )
        else:
            logger.warning(
                f"Could not process any posts for @{channel.id} after fetching. Will retry bootstrap later."
            )
            self.db.mark_channel_checked(channel.id)

    def run_scheduled_check(self, channel: ChannelSchema):
        logger.info(f"📸 REGULAR CHECK for @{channel.id}")
        user_info = self._get_user_info(channel.id)
        if not user_info:
            self.db.mark_channel_checked(channel.id)
            return
        posts_to_fetch = channel.posts_to_fetch + 3
        logger.info(
            f"Fetching latest {posts_to_fetch} posts for @{channel.id} to check for new content."
        )
        posts = self._fetch_posts(user_info, posts_to_fetch)
        if not posts:
            logger.info(f"No posts found for @{channel.id} in scheduled check.")
            self.db.mark_channel_checked(channel.id)
            return
        all_fetched_ids = [post.shortcode for post in posts]
        existing_ids = self.db.filter_existing_ids(all_fetched_ids)
        logger.info(
            f"Found {len(existing_ids)} posts that are already in the DB."
        )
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
            logger.info(
                f"✅ Found and added {added_count} new posts for @{channel.id}."
            )
        else:
            logger.info(f"✅ No new posts found for @{channel.id}.")
            self.db.mark_channel_checked(channel.id)

    def run_once(self):
        """
        Main entry point for the service. Now sends specific Telegram alerts on failure.
        """
        logger.info("🚀 Starting discoverer service run...")
        if not self.client:
            logger.critical(
                "Instagram client not initialized. All login methods failed."
            )
            logger.info("Sending Telegram alert about total login failure...")
            try:
                api_client = BotApiClient()
                if api_client.send_total_login_failure_alert(): # Method call looks the same!
                    logger.info("✅ Telegram alert request sent successfully.")
                else:
                    logger.error("❌ Failed to send Telegram alert request.")
            except Exception as e:
                logger.error(f"❌ Failed to send Telegram alert: {e}")
            logger.critical(
                "Aborting service run. Please manually create a new session file."
            )
            return

        try:
            if Config.FORCE_CHECK_ALL == 1:
                channels_to_check = self.db.get_all_channels()
            else:
                channels_to_check = self.db.get_due_channels()
        except Exception as e:
            logger.error(f"❌ Failed to get channels from DB: {e}")
            return

        if not channels_to_check:
            logger.info("✅ No channels are due for checking. Service run complete.")
            return

        logger.info(f"📂 Found {len(channels_to_check)} channels to process...")

        for channel in channels_to_check:
            try:
                if isinstance(channel, dict):
                    channel = ChannelSchema(**channel)
                if not getattr(channel, "is_bootstrapped", False):
                    self.run_bootstrap_for_channel(channel)
                else:
                    self.run_scheduled_check(channel)
                logger.info(f"--- Completed processing for @{channel.id} ---")
                pause_duration = random.uniform(180, 480)
                logger.info(
                    f"Pausing for {pause_duration:.0f} seconds to look human..."
                )
                time.sleep(pause_duration)
            except Exception as e:
                channel_id = getattr(channel, "id", "N/A")
                logger.error(
                    f"CRITICAL ERROR processing channel '{channel_id}'. Error: {e}",
                    exc_info=True,
                )
                if channel_id != "N/A":
                    self.db.mark_channel_checked(channel_id)
                continue
        logger.info("\n🎉 Discoverer service run complete.")