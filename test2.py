# src/fetchers/twitter_fetch.py
import os
import asyncio
from typing import List
from twscrape import API, gather, Tweet
from src.database.schemas import ContentItemSchema
from src.config import logger

# Path to your saved session file
SESSION_FILE = os.path.join("temp_files", "accounts.db")

async def get_user_id(username: str) -> str:
    """
    Fetch the numeric Twitter user ID from a given username.
    Requires an authenticated 'api' session object.
    """
    try:
        user = await api.user_by_login(username)
        if not user:
            raise ValueError(f"❌ Could not find user: {username}")
        return str(user.id)
    except Exception as e:
        print(f"⚠️ Error fetching user ID for '{username}': {e}")
        return None


async def initialize_twitter_api() -> API:
    """
    Loads the saved Twitter session file and ensures at least one active account exists.
    """
    if not os.path.exists(SESSION_FILE):
        raise FileNotFoundError(f"Session file not found at {SESSION_FILE}. Please run prime_session_cookie.py first.")

    api = API(SESSION_FILE)
    accounts = await api.pool.get_all()
    active_accounts = [a for a in accounts if a.active]

    if not active_accounts:
        raise RuntimeError("No active Twitter accounts found. Please verify your cookie/session file.")
    logger.info(f"✅ Loaded session with {len(active_accounts)} active account(s).")
    return api


async def fetch_tweets(source: str, fetch_type: str = "account", limit: int = 50) -> List[str]:
    """
    Fetch tweets either by username or keyword, using an already authenticated API session.
    """
    try:
        api = await initialize_twitter_api()
    except Exception as e:
        logger.error(f"Failed to initialize Twitter API: {e}")
        return []

    tweets: List[Tweet] = []
    try:
        logger.info(f"Fetching tweets for {fetch_type}: {source}, limit={limit}")
        if fetch_type == "account":
            tweets = await gather(api.user_tweets(source, limit=limit))
        elif fetch_type == "keyword":
            tweets = await gather(api.search(source, limit=limit))
        else:
            logger.warning(f"Unknown fetch type '{fetch_type}'. Expected 'account' or 'keyword'.")
            return []
    except Exception as e:
        logger.error(f"Error fetching tweets for {source}: {e}")
        return []

    if not tweets:
        logger.warning(f"No tweets found for {fetch_type}: {source}")
        return []

    logger.info(f"Fetched {len(tweets)} tweets from {fetch_type}: {source}")

    items: List[ContentItemSchema] = []
    for t in tweets:
        try:
            url = f"https://twitter.com/{t.user.username}/status/{t.id}"
            snippet = (t.rawContent or "").strip().replace("\n", " ")[:150]
            items.append(
                ContentItemSchema(
                    _id=str(t.id),
                    source_url=url,
                    platform="twitter",
                    channel_username=t.user.username,
                    text_snippet=snippet,
                )
            )
        except Exception as parse_err:
            logger.warning(f"Failed to parse tweet {getattr(t, 'id', '?')}: {parse_err}")

    # Log a preview of fetched content
    logger.info(f"✅ Prepared {len(items)} content items.")
    for i, item in enumerate(items[:3]): 
        print(item, "\n\n")
        # logger.debug(f"[{i+1}] {item.channel_username}: {item.rawContent[:100]}...")
    # Return list of URLs for external usage
    return [item.source_url for item in items]


# Example standalone usage
if __name__ == "__main__":
    async def main():
        account_username = "trewknowledge"
        user_id = await get_user_id(account_username)

        logger.info(f"Resolved @{account_username} → User ID: {user_id}")
        urls_by_account = await fetch_tweets(user_id, "account", 5)
        # urls_by_keyword = await fetch_tweets("AI breakthroughs", "keyword", 5)

        print("\n--- Sample Output ---")
        print("Account tweets:", urls_by_account)
        # print("Keyword tweets:", urls_by_keyword)

    asyncio.run(main())
