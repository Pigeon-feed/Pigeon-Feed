import os
import time
import random
from datetime import datetime
from instagrapi import Client
from instagrapi.types import User
from typing import List, Optional, Dict, Any
from pydantic import ValidationError

from src.database.db import Database
from src.database.schemas import ContentItemSchema, ChannelSchema
from src.config import Config, logger
from instagrapi.exceptions import ChallengeRequired, LoginRequired

# --- CONFIGURATION ---
SESSION_FILE = "temp_files/session.json"
USERNAME = Config.INSTA_USERNAME
PASSWORD = Config.INSTA_PASSWORD


def login_to_instagram() -> Optional[Client]:
    cl = Client()
    cl.delay_range = [1, 3]
    if os.path.exists(SESSION_FILE):
        try:
            logger.info(f"Attempting to load session from '{SESSION_FILE}'...")
            cl.load_settings(SESSION_FILE)
            cl.get_timeline_feed()
            logger.info("✅ Reused saved Instagram session!")
            return cl
        except (LoginRequired, ChallengeRequired) as e:
            logger.warning(
                f"⚠️ Session is invalid ({e}). Deleting session file and attempting a fresh login."
            )
            os.remove(SESSION_FILE)
        except Exception as e:
            logger.warning(
                f"⚠️ Could not load session due to an unexpected error: {e}. Deleting session file."
            )
            os.remove(SESSION_FILE)
    else:
        logger.info("No session file found. Attempting a fresh login.")
    try:
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        cl.login(USERNAME, PASSWORD)
        cl.dump_settings(SESSION_FILE)
        logger.info("✅ Logged in successfully and saved new session!")
        return cl
    except ChallengeRequired:
        logger.error(
            "❌ Login failed: Challenge Required. Please run `create_session.py` manually."
        )
        return None
    except Exception as e:
        logger.error(f"❌ Failed to login to Instagram with a new session: {e}")
        return None


def fetch_user_id(cl: Client, username: str) -> Optional[str]:
    try:
        user = cl.user_info_by_username_v1(username)
        return user.pk
    except Exception as e:
        logger.error(f"⚠ Failed to fetch user_id for '{username}': {e}")
        return None


def _create_content_item_from_raw_post(
    post_dict: Dict[str, Any], channel_id: str, channel_priority: int
) -> Optional[ContentItemSchema]:
    """
    Creates a ContentItemSchema from a raw post dictionary returned by the V1 API.
    This bypasses the broken instagrapi Media model.
    """
    try:
        media_type = post_dict.get("media_type")
        post_type = "unknown"
        prefix = "p"
        if media_type == 1:
            post_type = "post"
        elif media_type == 8:
            post_type = "album"
        elif media_type == 2:
            post_type = "video"
            if post_dict.get("product_type") == "clips":
                post_type = "reel"
                prefix = "reel"

        # Safely extract hashtags
        hashtags = []
        if (
            "caption" in post_dict
            and post_dict["caption"]
            and "hashtags" in post_dict["caption"]
        ):
            hashtags = [ht.get("name") for ht in post_dict["caption"]["hashtags"]]

        return ContentItemSchema(
            id=post_dict.get("code"),
            source_url=f"https://www.instagram.com/{prefix}/{post_dict.get('code')}/",
            channel_username=channel_id,
            priority=channel_priority,
            status="pending",
            upload_date=datetime.fromtimestamp(post_dict.get("taken_at")),
            caption=post_dict.get("caption", {}).get("text")
            if post_dict.get("caption")
            else "",
            likes=post_dict.get("like_count", 0),
            video_duration=post_dict.get("video_duration"),
            hashtags=hashtags,
            post_type=post_type,
        )
    except (ValidationError, KeyError, TypeError) as e:
        logger.warning(
            f"Skipping post due to parsing error on raw data for code {post_dict.get('code')}. Error: {e}"
        )
        return None


# --- Keep your analysis functions as they are ---
def analyze_channel_info(user_info: User) -> Dict[str, Any]:
    """
    Analyzes a user_info object to create a dict of "smart" fields
    to update in our database, focusing on tech, study, and job news.
    """
    # Ensure user_info is not None and has expected attributes
    if not user_info:
        logger.error("Received None for user_info in analyze_channel_info.")
        return {}

    smart_data = {
        "follower_count": getattr(user_info, "follower_count", 0),
        "media_count": getattr(user_info, "media_count", 0),
        "biography": getattr(user_info, "biography", ""),
        "is_active": not getattr(
            user_info, "is_private", True
        ),  # Default to inactive if private is missing
    }

    # --- 1. Topic & Category Analysis ---
    base_priority = 1  # Default priority for non-relevant accounts
    category = "General"

    # Combine bio and username for a better search, handle None gracefully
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
    job_keywords = ["jobs", "hiring", "career", "internship", "recruiting", "job alert"]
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
        base_priority = 6
        category = "Tech"
    elif any(kw in search_text for kw in job_keywords):
        base_priority = 5
        category = "Jobs"
    elif any(kw in search_text for kw in study_keywords):
        base_priority = 4
        category = "Study"

    if any(kw in search_text for kw in news_keywords):
        base_priority += 2

    # --- 2. Authority & Activity Modifiers ---
    if getattr(user_info, "is_verified", False):  # Safely access is_verified
        base_priority = int(base_priority * 1.5)

    if smart_data["follower_count"] > 500_000:
        base_priority += 2
    elif smart_data["follower_count"] > 100_000:
        base_priority += 1

    if smart_data["media_count"] < 50:  # Use media_count from smart_data
        base_priority = 1

    # --- 3. Finalize Smart Settings ---
    final_priority = min(max(base_priority, 1), 10)
    smart_data["priority"] = final_priority
    smart_data["category"] = category

    # Set fetch frequency based on final priority
    if final_priority >= 8:
        smart_data["fetch_frequency_hours"] = 2
        smart_data["max_posts_to_fetch"] = 20  
    elif final_priority >= 5:
        smart_data["fetch_frequency_hours"] = 6
        smart_data["max_posts_to_fetch"] = 10
    else:
        smart_data["fetch_frequency_hours"] = 12
        smart_data["max_posts_to_fetch"] = 10

    return smart_data


def analyze_post_priority(post_item: ContentItemSchema) -> int:
    """
    Analyzes a newly created ContentItemSchema to adjust its priority
    based on signals for "important" content.
    """
    new_priority = post_item.priority

    search_text = (
        (post_item.caption or "") + " " + " ".join(post_item.hashtags or [])
    ).lower()

    urgent_keywords = [
        "breaking",
        "announcement",
        "now hiring",
        "urgent",
        "alert",
        "job alert",
        "new post",
        "important update",
    ]
    value_keywords = [
        "tutorial",
        "guide",
        "roadmap",
        "free resource",
        "deep dive",
        "cheatsheet",
        "interview tips",
    ]

    if any(kw in search_text for kw in urgent_keywords):
        new_priority += 3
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

    return min(max(new_priority, 1), 10)


class DiscovererService:
    def __init__(self):
        self.db = Database()
        self.client = login_to_instagram()

    # --- NEW: ROBUST MEDIA FETCHER ---
    def _fetch_raw_posts_from_v1_api(
        self, user_id: str, amount: int
    ) -> List[Dict[str, Any]]:
        """
        Fetches raw post data using the private V1 API, bypassing instagrapi models.
        This is the most stable method for fetching user media.
        """
        logger.info(
            f"Fetching {amount} posts for user {user_id} using direct V1 API call."
        )
        try:
            result = self.client.private_request(
                f"feed/user/{user_id}/", params={"count": amount}
            )
            logger.debug(f"Raw V1 API response for user {user_id}: {result}")
            posts = result.get("items", [])
            logger.info(f"Successfully fetched {len(posts)} raw posts from V1 API.")
            return posts
        except Exception as e:
            logger.error(f"Failed to fetch posts via direct V1 API call. Error: {e}")
            return []

    def run_bootstrap_for_channel(self, channel: ChannelSchema):
        logger.info(f"🚀 BOOTSTRAPPING new channel: @{channel.id}")
        try:
            user_info = self.client.user_info_by_username_v1(channel.id)
            smart_data = analyze_channel_info(user_info)
            posts_to_fetch = smart_data.get(
                "posts_to_fetch", getattr(channel, "max_posts_to_fetch", 10)
            )
            self.db.update_channel_info(channel.id, smart_data)
            logger.info(f"Updated @{channel.id} with new channel info.")
            # Ensure channel is a ChannelSchema object
            if isinstance(channel, dict):
                channel = ChannelSchema(**channel)
            channel = channel.model_copy(update=smart_data)
            if not channel.is_active:
                logger.warning(f"Channel @{channel.id} is private. Deactivating.")
                self.db.mark_channel_bootstrapped(channel.id, None)
                return
        except Exception as e:
            logger.error(
                f"Failed to fetch user info for @{channel.id}. Skipping. Error: {e}"
            )
            self.db.mark_channel_checked(channel.id)
            return

        user_id = fetch_user_id(self.client, channel.id)
        if not user_id:
            self.db.mark_channel_checked(channel.id)
            return

        logger.info(
            f"Fetching posts for @{channel.id} (user_id={user_id}) with posts_to_fetch={posts_to_fetch}"
        )
        raw_posts = self._fetch_raw_posts_from_v1_api(user_id, posts_to_fetch)
        logger.debug(f"Raw posts fetched for @{channel.id}: {raw_posts}")

        if not raw_posts:
            logger.info(f"No posts found for @{channel.id}. Marking as bootstrapped.")
            self.db.mark_channel_bootstrapped(channel.id, None)
            return

        items_to_add: List[ContentItemSchema] = []
        for post_dict in raw_posts:
            item = _create_content_item_from_raw_post(
                post_dict, channel.id, channel.priority
            )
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
            self.db.mark_channel_checked(
                channel.id
            )  # Mark as checked so it doesn't run immediately again

    def run_scheduled_check(self, channel: ChannelSchema):
        logger.info(f"📸 REGULAR CHECK for @{channel.id}")
        user_id = fetch_user_id(self.client, channel.id)
        if not user_id:
            self.db.mark_channel_checked(channel.id)
            return

        logger.info(
            f"Fetching scheduled posts for @{channel.id} (user_id={user_id}) with posts_to_fetch={channel.posts_to_fetch}"
        )
        raw_posts = self._fetch_raw_posts_from_v1_api(user_id, channel.posts_to_fetch)
        logger.debug(
            f"Raw posts fetched for scheduled check @{channel.id}: {raw_posts}"
        )

        if not raw_posts:
            logger.info(f"No posts found for @{channel.id} in scheduled check.")
            self.db.mark_channel_checked(channel.id)
            return

        new_items_to_add: List[ContentItemSchema] = []
        for post_dict in raw_posts:
            # Stop if we find the last post we already saved
            if post_dict.get("code") == channel.last_fetched_shortcode:
                logger.info(
                    f"Found last fetched post ({channel.last_fetched_shortcode}). Stopping scrape."
                )
                break
            item = _create_content_item_from_raw_post(
                post_dict, channel.id, channel.priority
            )
            if item:
                item.priority = analyze_post_priority(item)
                new_items_to_add.append(item)

        if new_items_to_add:
            added_count = self.db.add_content_items(new_items_to_add)
            latest_shortcode = new_items_to_add[0].id
            self.db.update_channel_after_fetch(channel.id, latest_shortcode)
            logger.info(f"Added {added_count} new posts for @{channel.id}.")
        else:
            logger.info(f"No new posts found for @{channel.id}.")
            self.db.mark_channel_checked(channel.id)

    def run_once(self):
        logger.info("🚀 Starting discoverer service run...")
        if not self.client:
            logger.error("Stopping run: Instagram login failed.")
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
                # Ensure channel is always a ChannelSchema object
                if isinstance(channel, dict):
                    channel = ChannelSchema(**channel)
                if not getattr(channel, "is_bootstrapped", False):
                    self.run_bootstrap_for_channel(channel)
                else:
                    self.run_scheduled_check(channel)
                logger.info(f"--- Completed processing for @{channel.id} ---")
                time.sleep(random.uniform(5, 15))
            except Exception as e:
                channel_id = getattr(channel, "id", "N/A")
                logger.error(
                    f"CRITICAL ERROR processing channel '{channel_id}'. Error: {e}",
                    exc_info=True,
                )
                self.db.mark_channel_checked(channel_id)
                continue
        logger.info("\n🎉 Discoverer service run complete.")
