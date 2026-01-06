import os
import asyncio
import random
import time
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Set
from twscrape import API, gather, Tweet

from src.database.db import Database
from src.database.schemas import ContentItemSchema, ChannelSchema, KeywordSchema
from src.config import logger

SESSION_FILE = os.path.join("temp_files", "accounts.db")

# ------------------- CONFIGURABLE CATEGORIES & KEYWORDS ------------------- #

# Refined keywords for higher precision and impact.
CATEGORY_KEYWORDS = {
    "jobs": [
        "hiring",
        "job alert",
        "career opportunity",
        "internship",
        "recruiting",
        "job opening",
        "apply now",
        "full-time role",
        "tech jobs",
    ],
    "news": [
        "announcement",
        "important update",
        "breaking news",
        "product release",
        "launch event",
        "now available",
        "new feature",
    ],
    "education": [
        "tutorial",
        "ultimate guide",
        "free resource",
        "in-depth thread",
        "dev tips",
        "deep dive",
        "how it works",
        "explained",
        "coding roadmap",
        "cheatsheet",
        "case study",
        "project breakdown",
    ],
}

# Consolidated and strengthened relevant keywords. Removed redundancies.
RELEVANT_KEYWORDS = list({kw for kws in CATEGORY_KEYWORDS.values() for kw in kws}) + [
    "ai",
    "artificial intelligence",
    "machine learning",
    "deep learning",
    "llm",
    "openai",
    "gpt",
    "python programming",
    "javascript tutorial",
    "reactjs",
    "devops",
    "cloud computing",
    "rest api",
    "github repo",
    "learn to code",
    "computer science",
    "cybersecurity",
    "backend development",
    "frontend development",
    "web development",
    "data engineering",
    "product update",
]

# Added more specific negative keywords to filter out noise.
NEGATIVE_KEYWORDS = [
    "giveaway",
    "comment to win",
    "tag a friend",
    "follow me for",
    "crypto",
    "nft",
    "web3",
    "merch",
    "collaboration",
    "sponsored post",
    "personal news",
    "dm me for",
    "link in bio",
    "coupon code",
    "discount",
    "flash sale",
    "join my newsletter",
    "subscribe to my channel",
    "my new video",
]


# ------------------- TEXT & CONTENT HELPERS ------------------- #


def is_content_relevant(text: str) -> bool:
    """Check if the tweet text contains any relevant keyword."""
    search_text = (text or "").lower()
    if any(nkw in search_text for nkw in NEGATIVE_KEYWORDS):
        return False
    return any(kw in search_text for kw in RELEVANT_KEYWORDS)


def get_content_category(text: str) -> str:
    """Classify tweet into jobs, news, education, or general."""
    text = (text or "").lower()
    for category, kws in CATEGORY_KEYWORDS.items():
        if any(kw in text for kw in kws):
            return category
    return "general"


def extract_media_urls(tweet: Tweet) -> List[str]:
    """Extract media URLs from tweet (photos/videos)."""
    urls = []
    if getattr(tweet, "media", None):
        for photo in getattr(tweet.media, "photos", []):
            if hasattr(photo, "url"):
                urls.append(photo.url)
        for video in getattr(tweet.media, "videos", []):
            variants = getattr(video, "variants", [])
            best_variant = max(
                variants,
                key=lambda v: getattr(v, "bitrate", 0)
                if hasattr(v, "bitrate")
                else v.get("bitrate", 0),
                default=None,
            )
            if best_variant:
                url = (
                    getattr(best_variant, "url", None)
                    if hasattr(best_variant, "url")
                    else best_variant.get("url")
                )
                if url:
                    urls.append(url)
    return urls


# ------------------- PRIORITY SCORING ------------------- #


def score_tweet(item: ContentItemSchema, tweet: Tweet) -> int:
    """
    Combined smart priority system for a POST:
    Considers content category, engagement ratio, account popularity, and freshness.
    This score is independent of the channel's base priority.
    """
    score = 5  # Start with a neutral base score of 5 for every post.
    text = (item.text_content or "").lower()

    # ---- CATEGORY BOOST ----
    category = get_content_category(text)
    if category == "jobs":
        score += 2
    elif category == "news":
        score += 2
    elif category == "education":
        score += 1

    # ---- ACCOUNT POPULARITY & VERIFICATION (of the post author) ----
    followers = getattr(tweet.user, "followersCount", 0) or 0
    if getattr(tweet.user, "verified", False):
        score += 1  # Verified accounts often have higher signal content
    if followers > 500_000:
        score += 2
    elif followers > 50_000:
        score += 1

    # ---- ENGAGEMENT METRICS ----
    likes = item.likes or 0
    retweets = getattr(tweet, "retweetCount", 0) or 0
    replies = getattr(tweet, "replyCount", 0) or 0
    quotes = getattr(tweet, "quoteCount", 0) or 0
    views = item.view_count or 1
    engagement_ratio = (likes + retweets + replies + quotes) / views

    if engagement_ratio > 0.006:
        score += 3
    elif engagement_ratio > 0.002:
        score += 2
    elif engagement_ratio > 0.0005:
        score += 1

    # Absolute engagement thresholds for viral tweets
    if likes > 10000:
        score += 1
    if retweets > 2000:
        score += 1

    # ---- FRESHNESS BOOST ----
    if item.upload_date:
        time_diff = datetime.now(timezone.utc) - item.upload_date
        if time_diff < timedelta(hours=4):
            score += 2
        elif time_diff < timedelta(hours=18):
            score += 1
        elif time_diff > timedelta(days=3):
            score -= 2  # Penalize older content more heavily

    # Clamp to 1–10 range
    return max(1, min(score, 10))


# ------------------- OBJECT CONVERSION ------------------- #


def create_content_item(
    tweet: Tweet, discovery_source: str
) -> Optional[ContentItemSchema]:
    """Convert tweet → ContentItemSchema safely."""
    try:
        post_type = "tweet"
        if getattr(tweet, "quotedTweet", None) is not None:
            post_type = "quote"
        elif getattr(tweet, "retweetedTweet", None) is not None:
            post_type = "retweet"

        return ContentItemSchema(
            id=str(tweet.id),
            source_url=getattr(tweet, "url", ""),
            platform="twitter",
            channel_username=getattr(tweet.user, "username", ""),
            status="pending",
            priority=5,
            discovery_source=discovery_source,
            upload_date=getattr(tweet, "date", None),
            text_content=(getattr(tweet, "rawContent", "") or "").strip(),
            likes=getattr(tweet, "likeCount", None),
            hashtags=[],
            # retweet_count=getattr(tweet, "retweetCount", None),
            # reply_count=getattr(tweet, "replyCount", None),
            # quote_count=getattr(tweet, "quoteCount", None),
            view_count=getattr(tweet, "viewCount", None),
            post_type=post_type,
            media_urls=extract_media_urls(tweet),
        )
    except Exception as e:
        logger.warning("Failed to convert tweet to content item", extra={
            "tweet_id": getattr(tweet, "id", "unknown"),
            "platform": "twitter",
            "event_category": "discovery",
            "status": "failed"
        })
        return None


# ------------------- MAIN DISCOVERER SERVICE ------------------- #


def analyze_twitter_channel_info(user_obj) -> dict:
    """Analyze Twitter user info and return smart channel config."""
    follower_count = getattr(user_obj, "followersCount", 0) or 0
    tweet_count = getattr(user_obj, "statusesCount", 0) or 0
    verified = getattr(user_obj, "verified", False)
    username = getattr(user_obj, "username", "")
    bio = getattr(user_obj, "rawDescription", "") or ""
    media_count = getattr(user_obj, "mediaCount", 0) or 0
    smart_data = {
        "follower_count": follower_count,
        "tweet_count": tweet_count,
        "biography": bio,
        "media_count": media_count,
        "is_active": True,
    }

    base_priority = 3
    category = "General"
    search_text = (bio + " " + username).lower()

    tech_keywords = [
        "tech",
        "software engineer",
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
        "founder",
        "cto",
    ]
    job_keywords = [
        "jobs",
        "hiring",
        "career",
        "internship",
        "recruiting",
        "job board",
        "tech careers",
        "opportunities",
    ]
    news_keywords = ["news", "updates", "daily digest", "breaking tech"]

    if any(kw in search_text for kw in job_keywords):
        base_priority = 7
        category = "Jobs"
    elif any(kw in search_text for kw in tech_keywords):
        base_priority = 6
        category = "Tech"

    if any(kw in search_text for kw in news_keywords):
        base_priority += 1
    if verified:
        base_priority += 1

    if follower_count > 1_000_000:
        base_priority += 2
    elif follower_count > 200_000:
        base_priority += 1

    if tweet_count < 100:
        base_priority = max(1, base_priority - 3)
        smart_data["is_active"] = False

    final_priority = min(max(base_priority, 1), 10)
    smart_data["priority"] = final_priority
    smart_data["category"] = category

    if final_priority >= 8:
        smart_data["fetch_frequency_hours"] = 6
        smart_data["posts_to_fetch"] = 15
    elif final_priority >= 6:
        smart_data["fetch_frequency_hours"] = 8
        smart_data["posts_to_fetch"] = 10
    else:
        smart_data["fetch_frequency_hours"] = 24
        smart_data["posts_to_fetch"] = 7

    smart_data["max_posts_to_fetch"] = 20

    return smart_data


class TwitterDiscovererService:
    def __init__(self):
        self.db = Database()
        self.api: Optional[API] = None

    async def _initialize_api(self):
        """Initialize twscrape API."""
        if not os.path.exists(SESSION_FILE):
            logger.critical("Session file not found", extra={"service": "TwitterDiscovererService", "event_category": "initialization", "file_path": SESSION_FILE})
            return

        try:
            self.api = API(SESSION_FILE)
            accounts = await self.api.pool.get_all()
            active_accounts = [a for a in accounts if a.active]
            if not active_accounts:
                logger.critical(
                    "No active Twitter accounts. Please re-authenticate",
                    extra={
                        "service": "TwitterDiscovererService",
                        "event_category": "initialization",
                        "status": "no_active_accounts",
                    },
                )
                self.api = None
                return
            logger.info("API initialized", extra={"service": "TwitterDiscovererService", "event_category": "initialization", "active_accounts": len(active_accounts)})
        except Exception as e:
            logger.exception("Failed to initialize Twitter API", extra={"service": "TwitterDiscovererService", "event_category": "initialization", "error_type": type(e).__name__, "error_details": str(e)})
            self.api = None

    # ------------------- FETCH METHODS ------------------- #

    def _build_keyword_query(self, keyword: str) -> str:
        """Builds advanced keyword search query (fetches popular + recent)."""
        since_date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime(
            "%Y-%m-%d"
        )
        return f'"{keyword}" lang:en -is:retweet since:{since_date} min_faves:50'

    async def _fetch_user_tweets(self, username: str, limit: int) -> List[Tweet]:
        try:
            if not username.isdigit():
                try:
                    user_obj = await self.api.user_by_login(username)
                    if not user_obj or not getattr(user_obj, "id", None):
                        logger.error(
                            "Could not resolve username to user ID",
                            extra={"service": "TwitterDiscovererService", "event_category": "discovery", "username": username},
                        )
                        return []
                    user_id = str(user_obj.id)
                except Exception as e:
                    logger.exception(
                        "Error resolving username to user ID",
                        extra={"service": "TwitterDiscovererService", "event_category": "discovery", "username": username, "error_type": type(e).__name__, "error_details": str(e)},
                    )
                    return []
            else:
                user_id = username

            logger.info("Fetching tweets for user", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "username": username, "user_id": user_id, "limit": limit})
            return await gather(self.api.user_tweets(user_id, limit=limit))
        except Exception as e:
            logger.exception("Error fetching tweets for user", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "username": username, "error_type": type(e).__name__, "error_details": str(e)})
            return []

    async def _search_tweets_by_keyword(self, keyword: str, limit: int) -> List[Tweet]:
        try:
            query = self._build_keyword_query(keyword)
            logger.info("Searching tweets by keyword", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "keyword": keyword, "limit": limit})
            return await gather(self.api.search(query, limit=limit))
        except Exception as e:
            logger.exception("Error searching for keyword", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "keyword": keyword, "error_type": type(e).__name__, "error_details": str(e)})
            return []

    # ------------------- PROCESSING ------------------- #

    async def _process_raw_tweets(
        self, tweets: List[Tweet], discovery_source: str
    ) -> List[ContentItemSchema]:
        if not tweets:
            return []

        tweet_ids = [str(t.id) for t in tweets]
        existing_ids = self.db.filter_existing_ids(tweet_ids)
        new_tweets = [t for t in tweets if str(t.id) not in existing_ids]

        logger.info("Filtered existing tweets", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "filtered_count": len(existing_ids)})

        items_to_add = []
        skipped_irrelevant = 0

        for tweet in new_tweets:
            text = getattr(tweet, "rawContent", "")
            relevant = is_content_relevant(text)
            popular_account = getattr(tweet.user, "followersCount", 0) > 10_000

            # For channel checks, we are more lenient if the account is popular.
            is_keyword_source = discovery_source.startswith("keyword:")
            if is_keyword_source and not relevant:
                skipped_irrelevant += 1
                continue

            # Skip irrelevant content from non-popular accounts
            if not relevant and not popular_account:
                skipped_irrelevant += 1
                continue

            item = create_content_item(tweet, discovery_source)
            if not item:
                continue

            item.priority = score_tweet(item, tweet)
            items_to_add.append(item)

        logger.info("Skipped irrelevant tweets", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "skipped_irrelevant": skipped_irrelevant})
        logger.info("New relevant tweets found", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "new_items_count": len(items_to_add)})
        return items_to_add

    # ------------------- RUNNERS ------------------- #

    async def run_channel_check(self, channel: ChannelSchema):
        logger.info("Checking Twitter channel", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "channel_id": channel.id})

        orig_id = channel.id
        if not str(channel.id).isdigit():
            try:
                user_obj = await self.api.user_by_login(channel.id)
                if user_obj and getattr(user_obj, "id", None):
                    numeric_id = str(user_obj.id)
                    # Use the database helper for _id replacement
                    if self.db.replace_channel_id(orig_id, numeric_id):
                        logger.info("Channel _id replaced", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "old_id": orig_id, "new_id": numeric_id})
                    channel.id = numeric_id
                else:
                    logger.error("Could not resolve username to user ID", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "channel_id": channel.id})
                    self.db.mark_channel_checked(channel.id)
                    return
            except Exception as e:
                logger.exception("Error resolving username to user ID", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "channel_id": channel.id, "error_type": type(e).__name__, "error_details": str(e)})
                self.db.mark_channel_checked(channel.id)
                return

        tweets = [
            t
            for t in await self._fetch_user_tweets(channel.id, channel.posts_to_fetch)
            if getattr(t, "retweetedTweet", None) is None
        ]

        new_items = await self._process_raw_tweets(tweets, f"channel:{channel.id}")
        if new_items:
            self.db.add_content_items(new_items)
            self.db.update_channel_after_fetch(channel.id, new_items[0].id)
        else:
            self.db.mark_channel_checked(channel.id)

    async def run_keyword_check(self, keyword: KeywordSchema):
        logger.info("Checking keyword", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "keyword": keyword.id})
        tweets = await self._search_tweets_by_keyword(
            keyword.id, keyword.posts_to_fetch
        )
        # The keyword's priority is NOT passed to the processing function.
        new_items = await self._process_raw_tweets(tweets, f"keyword:{keyword.id}")
        if new_items:
            self.db.add_content_items(new_items)
        self.db.mark_keyword_checked(keyword.id)

    async def run_bootstrap_for_channel(self, channel: ChannelSchema):
        logger.info("Bootstrap starting for Twitter channel", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id})

        orig_id = channel.id
        user_obj = None
        if not str(channel.id).isdigit():
            try:
                user_obj = await self.api.user_by_login(channel.id)
                if user_obj and getattr(user_obj, "id", None):
                    numeric_id = str(user_obj.id)
                    # Use the database helper for _id replacement
                    if self.db.replace_channel_id(orig_id, numeric_id):
                        logger.info("Channel _id changed", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "old_id": orig_id, "new_id": numeric_id, "status": "replaced"})
                    channel.id = numeric_id
                else:
                    logger.error("Could not resolve username to user ID", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "channel_id": channel.id})
                    self.db.mark_channel_checked(channel.id)
                    return
            except Exception as e:
                logger.exception("Error resolving username to user ID", extra={"service": "TwitterDiscovererService", "event_category": "discovery", "channel_id": channel.id, "error_type": type(e).__name__, "error_details": str(e)})
                self.db.mark_channel_checked(channel.id)
                return
        else:
            try:
                user_obj = await self.api.user_by_id(channel.id)
            except Exception as e:
                logger.exception("Could not fetch user info by id", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "error_type": type(e).__name__, "error_details": str(e)})
                self.db.mark_channel_checked(channel.id)
                return

        if not user_obj:
            logger.error("User info not found; skipping bootstrap", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "status": "missing_user"})
            self.db.mark_channel_checked(channel.id)
            return

        smart_data = analyze_twitter_channel_info(user_obj)
        logger.debug("Bootstrap smart_data prepared", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "smart_data_keys": list(smart_data.keys())})
        self.db.update_channel_info(channel.id, smart_data)
        logger.info("Channel smart data updated", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "priority": smart_data.get("priority"), "category": smart_data.get("category")})

        if isinstance(channel, dict):
            channel = ChannelSchema(**channel)
        channel = channel.model_copy(update=smart_data)

        if not smart_data.get("is_active", True):
            logger.warning("Channel marked inactive; deactivating", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "status": "deactivated"})
            self.db.mark_channel_bootstrapped(channel.id, None)
            return

        posts_to_fetch = smart_data.get("posts_to_fetch", 5)
        logger.info("Fetching recent tweets for bootstrap", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "posts_to_fetch": posts_to_fetch})

        tweets = [
            t
            for t in await self._fetch_user_tweets(channel.id, posts_to_fetch)
            if getattr(t, "retweetedTweet", None) is None
        ]

        if not tweets:
            logger.info("No tweets found during bootstrap", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id})
            self.db.mark_channel_bootstrapped(channel.id, None)
            return

        items_to_add = await self._process_raw_tweets(tweets, f"channel:{channel.id}")

        if items_to_add:
            added_count = self.db.add_content_items(items_to_add)
            latest_tweet = max(items_to_add, key=lambda item: item.upload_date)
            self.db.mark_channel_bootstrapped(channel.id, latest_tweet.id)
            logger.info("Bootstrap completed for Twitter channel", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id, "added_count": added_count, "status": "success"})
        else:
            logger.warning("No relevant tweets found during bootstrap", extra={"service": "TwitterDiscovererService", "event_category": "bootstrap", "channel_id": channel.id})
            self.db.mark_channel_bootstrapped(channel.id, None)

    # ------------------- ORCHESTRATOR ------------------- #

    async def run_once(self):
        start_time = time.time()
        logger.info("Twitter discoverer service started", extra={
            "service": "TwitterDiscovererService",
            "event_category": "discovery",
            "pipeline_stage": "discovery"
        })
        await self._initialize_api()
        if not self.api:
            return

        # Channels
        channels = self.db.get_due_channels(platform="twitter")
        if channels:
            logger.info("Processing due Twitter channels", extra={
                "service": "TwitterDiscovererService",
                "channel_count": len(channels),
                "event_category": "discovery"
            })
            for c in channels:
                if isinstance(c, dict):
                    c = ChannelSchema(**c)
                if not getattr(c, "is_bootstrapped", False):
                    await self.run_bootstrap_for_channel(c)
                else:
                    await self.run_channel_check(c)

                pause_duration = random.uniform(30, 90)
                logger.debug("Rate limiting pause", extra={
                    "pause_seconds": round(pause_duration, 1),
                    "event_category": "discovery"
                })
                await asyncio.sleep(pause_duration)  # Use asyncio.sleep
        else:
            logger.info("No Twitter channels due for checking", extra={
                "service": "TwitterDiscovererService",
                "event_category": "discovery"
            })

        # Keywords
        keywords = self.db.get_due_keywords()
        if keywords:
            logger.info("Processing due Twitter keywords", extra={
                "service": "TwitterDiscovererService",
                "keyword_count": len(keywords),
                "event_category": "discovery"
            })
            for k in keywords:
                if isinstance(k, dict):
                    k = KeywordSchema(**k)
                await self.run_keyword_check(k)
                pause_duration = random.uniform(30, 90)
                logger.debug("Rate limiting pause", extra={
                    "pause_seconds": round(pause_duration, 1),
                    "event_category": "discovery"
                })
                await asyncio.sleep(pause_duration)  # Use asyncio.sleep
        else:
            logger.info("No keywords due for checking", extra={
                "service": "TwitterDiscovererService",
                "event_category": "discovery"
            })

        duration_ms = (time.time() - start_time) * 1000
        logger.info("Twitter discoverer run completed", extra={
            "service": "TwitterDiscovererService",
            "event_category": "discovery",
            "duration_ms": duration_ms,
            "status": "success"
        })


# ------------------- TEST ENTRY ------------------- #

if __name__ == "__main__":

    async def main():
        db = Database()
        # Set is_bootstrapped to False to test the bootstrap logic
        db.channels.update_one(
            {"_id": "OpenAI"},
            {"$set": {"platform": "twitter", "is_bootstrapped": False}},
            upsert=True,
        )
        db.keywords.update_one(
            {"_id": "AI research"},
            {
                "$set": KeywordSchema(
                    _id="AI research", priority=7, posts_to_fetch=15
                ).model_dump(by_alias=True)
            },
            upsert=True,
        )

        service = TwitterDiscovererService()
        await service.run_once()

    asyncio.run(main())
