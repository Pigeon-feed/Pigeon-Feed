import os
import asyncio
import random
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Set
from twscrape import API, gather, Tweet

from src.database.db import Database
from src.database.schemas import ContentItemSchema, ChannelSchema, KeywordSchema
from src.config import logger

SESSION_FILE = os.path.join("temp_files", "accounts.db")

# ------------------- CONFIGURABLE CATEGORIES & KEYWORDS ------------------- #

CATEGORY_KEYWORDS = {
    "jobs": ["hiring", "job", "career", "internship", "recruiting", "vacancy", "opening"],
    "news": ["announcement", "update", "breaking", "launch", "release", "event"],
    "education": ["tutorial", "guide", "resource", "thread", "roadmap", "cheatsheet", "tips"],
}

RELEVANT_KEYWORDS = list({kw for kws in CATEGORY_KEYWORDS.values() for kw in kws}) + [
    "ai", "artificial intelligence", "machine learning", "deep learning", "llm",
    "openai", "gpt", "python", "javascript", "react", "devops", "cloud", "api",
    "github", "learn to code", "deep dive", "cheatsheet", "resource", "computer science",
    "cybersecurity", "backend", "frontend", "web development", "data engineering",
    "project breakdown", "case study"
]


# ------------------- TEXT & CONTENT HELPERS ------------------- #

def is_content_relevant(text: str) -> bool:
    """Check if the tweet text contains any relevant keyword."""
    search_text = (text or "").lower()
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
                if hasattr(v, "bitrate") else v.get("bitrate", 0),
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

def score_tweet(item: ContentItemSchema, tweet: Tweet, base_priority: int, discovery_source: str) -> int:
    """
    Combined smart priority system:
    Considers content category, engagement ratio, account popularity, and freshness.
    """
    score = base_priority
    text = (item.text_content or "").lower()

    # ---- CATEGORY BOOST ----
    category = get_content_category(text)
    if category == "jobs":
        score += 3
    elif category == "news":
        score += 3
    elif category == "education":
        score += 1

    # ---- ACCOUNT POPULARITY ----
    followers = getattr(tweet.user, "followersCount", 0) or 0
    verified = getattr(tweet.user, "verified", False)
    if followers > 100_000:
        score += 3
    elif followers > 10_000:
        score += 2
    elif followers > 1_000:
        score += 1
    if verified:
        score += 1

    # Trust boost if this account is already a known channel
    if discovery_source.startswith("channel:"):
        score += 2

    # ---- ENGAGEMENT METRICS ----
    likes = item.likes or 0
    retweets = item.retweet_count or 0
    replies = item.reply_count or 0
    quotes = item.quote_count or 0
    views = item.view_count or 1
    engagement_ratio = (likes + retweets + replies + quotes) / views

    if engagement_ratio > 0.03:
        score += 3
    elif engagement_ratio > 0.01:
        score += 2
    elif engagement_ratio > 0.003:
        score += 1

    # Absolute engagement thresholds
    if likes > 5000:
        score += 1
    if retweets > 1000:
        score += 1

    # ---- FRESHNESS BOOST ----
    if item.upload_date:
        time_diff = datetime.now(timezone.utc) - item.upload_date
        if time_diff < timedelta(hours=6):
            score += 2
        elif time_diff < timedelta(hours=24):
            score += 1
        elif time_diff > timedelta(days=2):
            score -= 1

    # Clamp to 1–10 range
    return max(1, min(score, 10))


# ------------------- OBJECT CONVERSION ------------------- #

def create_content_item(tweet: Tweet, base_priority: int, discovery_source: str) -> Optional[ContentItemSchema]:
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
            priority=base_priority,
            discovery_source=discovery_source,
            upload_date=getattr(tweet, "date", None),
            text_content=(getattr(tweet, "rawContent", "") or "").strip(),
            likes=getattr(tweet, "likeCount", None),
            hashtags=getattr(tweet, "hashtags", []),
            retweet_count=getattr(tweet, "retweetCount", None),
            reply_count=getattr(tweet, "replyCount", None),
            quote_count=getattr(tweet, "quoteCount", None),
            view_count=getattr(tweet, "viewCount", None),
            post_type=post_type,
            media_urls=extract_media_urls(tweet),
        )
    except Exception as e:
        logger.warning(f"Skipping tweet {getattr(tweet, 'id', 'unknown')} due to error: {e}")
        return None


# ------------------- MAIN DISCOVERER SERVICE ------------------- #

class TwitterDiscovererService:
    def __init__(self):
        self.db = Database()
        self.api: Optional[API] = None

    async def _initialize_api(self):
        """Initialize twscrape API."""
        if not os.path.exists(SESSION_FILE):
            logger.critical(f"Session file not found: {SESSION_FILE}")
            return

        try:
            self.api = API(SESSION_FILE)
            accounts = await self.api.pool.get_all()
            active_accounts = [a for a in accounts if a.active]
            if not active_accounts:
                logger.critical("No active Twitter accounts. Please re-authenticate.")
                self.api = None
                return
            logger.info(f"✅ API initialized with {len(active_accounts)} active accounts.")
        except Exception as e:
            logger.critical(f"Failed to initialize Twitter API: {e}")
            self.api = None

    # ------------------- FETCH METHODS ------------------- #

    def _build_keyword_query(self, keyword: str) -> str:
        """Builds advanced keyword search query (fetches popular + recent)."""
        since_date = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
        return f'"{keyword}" lang:en -is:retweet since:{since_date} sort:popular'

    async def _fetch_user_tweets(self, username: str, limit: int) -> List[Tweet]:
        try:
            logger.info(f"Fetching {limit} tweets for user @{username}")
            return await gather(self.api.user_tweets(username, limit=limit))
        except Exception as e:
            logger.error(f"Error fetching tweets for @{username}: {e}")
            return []

    async def _search_tweets_by_keyword(self, keyword: str, limit: int) -> List[Tweet]:
        try:
            query = self._build_keyword_query(keyword)
            logger.info(f"Searching for {limit} tweets with keyword query: {query}")
            return await gather(self.api.search(query, limit=limit))
        except Exception as e:
            logger.error(f"Error searching for keyword '{keyword}': {e}")
            return []

    # ------------------- PROCESSING ------------------- #

    async def _process_raw_tweets(self, tweets: List[Tweet], base_priority: int, discovery_source: str) -> List[ContentItemSchema]:
        if not tweets:
            return []

        tweet_ids = [str(t.id) for t in tweets]
        existing_ids = self.db.filter_existing_ids(tweet_ids)
        new_tweets = [t for t in tweets if str(t.id) not in existing_ids]

        logger.info(f"Filtered out {len(existing_ids)} existing tweets.")

        items_to_add = []
        skipped_irrelevant = 0

        for tweet in new_tweets:
            text = getattr(tweet, "rawContent", "")
            relevant = is_content_relevant(text)
            popular_account = getattr(tweet.user, "followersCount", 0) > 10_000

            if not relevant and not popular_account:
                skipped_irrelevant += 1
                continue

            item = create_content_item(tweet, base_priority, discovery_source)
            if not item:
                continue

            item.priority = score_tweet(item, tweet, base_priority, discovery_source)
            items_to_add.append(item)

        logger.info(f"Skipped {skipped_irrelevant} irrelevant tweets.")
        logger.info(f"✅ Found {len(items_to_add)} new relevant tweets.")
        return items_to_add

    # ------------------- RUNNERS ------------------- #

    async def run_channel_check(self, channel: ChannelSchema):
        logger.info(f"🐦 Checking Channel @{channel.id}")
        tweets = [
            t for t in await self._fetch_user_tweets(channel.id, channel.posts_to_fetch)
            if getattr(t, "retweetedTweet", None) is None
        ]

        new_items = await self._process_raw_tweets(tweets, channel.priority, f"channel:{channel.id}")
        if new_items:
            self.db.add_content_items(new_items)
            self.db.update_channel_after_fetch(channel.id, new_items[0].id)
        else:
            self.db.mark_channel_checked(channel.id)

    async def run_keyword_check(self, keyword: KeywordSchema):
        logger.info(f"🔍 Checking Keyword '{keyword.id}'")
        tweets = await self._search_tweets_by_keyword(keyword.id, keyword.posts_to_fetch)
        new_items = await self._process_raw_tweets(tweets, keyword.priority, f"keyword:{keyword.id}")
        if new_items:
            self.db.add_content_items(new_items)
        self.db.mark_keyword_checked(keyword.id)

    # ------------------- ORCHESTRATOR ------------------- #

    async def run_once(self):
        logger.info("🚀 Starting Twitter discoverer service...")
        await self._initialize_api()
        if not self.api:
            return

        # Channels
        channels = self.db.get_due_channels(platform="twitter")
        if channels:
            logger.info(f"📂 Processing {len(channels)} channels...")
            for c in channels:
                if isinstance(c, dict):
                    c = ChannelSchema(**c)
                await self.run_channel_check(c)
                await asyncio.sleep(random.uniform(5, 10))
        else:
            logger.info("✅ No Twitter channels due for checking.")

        # Keywords
        keywords = self.db.get_due_keywords()
        if keywords:
            logger.info(f"📂 Processing {len(keywords)} keywords...")
            for k in keywords:
                if isinstance(k, dict):
                    k = KeywordSchema(**k)
                await self.run_keyword_check(k)
                await asyncio.sleep(random.uniform(5, 10))
        else:
            logger.info("✅ No keywords due for checking.")

        logger.info("\n🎉 Twitter discoverer run complete.")


# ------------------- TEST ENTRY ------------------- #

if __name__ == "__main__":

    async def main():
        db = Database()
        db.channels.update_one(
            {"_id": "OpenAI"},
            {"$set": ChannelSchema(_id="OpenAI", platform="twitter", priority=8).model_dump(by_alias=True)},
            upsert=True,
        )
        db.keywords.update_one(
            {"_id": "AI research"},
            {"$set": KeywordSchema(_id="AI research", priority=7).model_dump(by_alias=True)},
            upsert=True,
        )

        service = TwitterDiscovererService()
        await service.run_once()

    asyncio.run(main())
