# src/fetchers/twitter_fetch.py
import os
import asyncio
from typing import List, Optional
from twscrape import API, gather, Tweet
from src.database.schemas import ContentItemSchema
from src.config import logger

# Path to your saved session file
SESSION_FILE = os.path.join("temp_files", "accounts.db")


# ---------------- API INITIALIZATION ---------------- #
async def initialize_twitter_api() -> Optional[API]:
    """
    Loads the saved Twitter session file and ensures at least one active account exists.
    """
    if not os.path.exists(SESSION_FILE):
        logger.error(f"Session file not found at {SESSION_FILE}. Please run prime_session_cookie.py first.")
        return None

    try:
        api = API(SESSION_FILE)
        accounts = await api.pool.get_all()
        active_accounts = [a for a in accounts if a.active]

        if not active_accounts:
            logger.error("No active Twitter accounts found. Please verify your cookie/session file.")
            return None
        
        logger.info(f"✅ Loaded session with {len(active_accounts)} active account(s).")
        return api
    except Exception as e:
        logger.error(f"Failed to initialize Twitter API: {e}")
        return None


# ---------------- USER ID FETCH ---------------- #
async def get_user_id(api: API, username: str) -> Optional[str]:
    """
    Fetch the numeric Twitter user ID from a given username.
    Requires an authenticated 'api' session object.
    """
    try:
        user = await api.user_by_login(username)
        if not user:
            logger.warning(f"Could not find user: {username}")
            return None
        return str(user.id)
    except Exception as e:
        logger.error(f"⚠️ Error fetching user ID for '{username}': {e}")
        return None


# ---------------- FETCH TWEETS ---------------- #
async def fetch_tweets(api: API, source: str, fetch_type: str = "account", limit: int = 50) -> List[str]:
    """
    Fetch tweets either by username or keyword, using an already authenticated API session.
    """
    tweets: List[Tweet] = []
    try:
        logger.info(f"Fetching tweets for {fetch_type}: {source}, limit={limit}")
        if fetch_type == "account":
            # Use user_id if numeric, else username
            user_identifier = int(source) if source.isdigit() else source
            tweets = await gather(api.user_tweets(user_identifier, limit=limit))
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

    logger.info(f"✅ Prepared {len(items)} content items.")
    for i, item in enumerate(items[:3]): 
        print(item, "\n\n")

    return [item.source_url for item in items]


# ---------------- MAIN EXECUTION (TEST) ---------------- #
if __name__ == "__main__":
    async def main():
        api = await initialize_twitter_api()
        if not api:
            logger.error("Exiting due to API initialization failure.")
            return

        account_username = "trewknowledge"

        user_id = await get_user_id(api, account_username)
        if user_id:
            logger.info(f"Resolved @{account_username} → User ID: {user_id}")
            urls_by_account = await fetch_tweets(api, user_id, "account", 5)
            print("\n--- Tweets by User ID ---")
            print("Account tweets:", urls_by_account)

        # Keyword-based fetching (kept from first version)
        urls_by_keyword = await fetch_tweets(api, "AI breakthroughs", "keyword", 5)
        print("\n--- Tweets by Keyword ---")
        print("Keyword tweets:", urls_by_keyword)

    asyncio.run(main())

"""
(.venv) PS C:\Users\voutl\OneDrive\Documents\Projects\insta_summarizer> python -u "c:\Users\voutl\OneDrive\Documents\Projects\insta_summarizer\test2.py"
2025-11-01 15:10:43,111 - INFO - ✅ Loaded session with 1 active account(s).
2025-11-01 15:10:44,122 - INFO - HTTP Request: GET https://x.com/tesla "HTTP/1.1 200 OK"
2025-11-01 15:10:44,541 - INFO - HTTP Request: GET https://abs.twimg.com/responsive-web/client-web/ondemand.s.d2d4048a.js "HTTP/1.1 200 OK"
2025-11-01 15:10:45,000 - INFO - HTTP Request: GET https://x.com/i/api/graphql/1VOOyvKkiI3FMmkeDNxM9A/UserByScreenName?variables=%7B%22screen_name%22%3A%22tre
wknowledge%22%2C%22withSafetyModeUserFields%22%3Atrue%7D&features=%7B%22articles_preview_enabled%22%3Afalse%2C%22c9s_tweet_anatomy_moderator_badge_enabled%22%3Atrue%2C%22communities_web_enable_tweet_community_results_fetch%22%3Atrue%2C%22creator_subscriptions_quote_tweet_preview_enabled%22%3Afalse%2C%22creator_subscriptions_tweet_preview_api_enabled%22%3Atrue%2C%22freedom_of_speech_not_reach_fetch_enabled%22%3Atrue%2C%22graphql_is_translatable_rweb_tweet_is_translatable_enabled%22%3Atrue%2C%22longform_notetweets_consumption_enabled%22%3Atrue%2C%22longform_notetweets_inline_media_enabled%22%3Atrue%2C%22longform_notetweets_rich_text_read_enabled%22%3Atrue%2C%22responsive_web_edit_tweet_api_enabled%22%3Atrue%2C%22responsive_web_enhance_cards_enabled%22%3Afalse%2C%22responsive_web_graphql_exclude_directive_enabled%22%3Atrue%2C%22responsive_web_graphql_skip_user_profile_image_extensions_enabled%22%3Afalse%2C%22responsive_web_graphql_timeline_navigation_enabled%22%3Atrue%2C%22responsive_web_media_download_video_enabled%22%3Afalse%2C%22responsive_web_twitter_article_tweet_consumption_enabled%22%3Atrue%2C%22rweb_tipjar_consumption_enabled%22%3Atrue%2C%22rweb_video_timestamps_enabled%22%3Atrue%2C%22standardized_nudges_misinfo%22%3Atrue%2C%22tweet_awards_web_tipping_enabled%22%3Afalse%2C%22tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled%22%3Atrue%2C%22tweet_with_visibility_results_prefer_gql_media_interstitial_enabled%22%3Afalse%2C%22tweetypie_unmention_optimization_enabled%22%3Atrue%2C%22verified_phone_label_enabled%22%3Afalse%2C%22view_counts_everywhere_api_enabled%22%3Atrue%2C%22responsive_web_grok_analyze_button_fetch_trends_enabled%22%3Afalse%2C%22premium_content_api_read_enabled%22%3Afalse%2C%22profile_label_improvements_pcf_label_in_post_enabled%22%3Afalse%2C%22responsive_web_grok_share_attachment_enabled%22%3Afalse%2C%22responsive_web_grok_analyze_post_followups_enabled%22%3Afalse%2C%22responsive_web_grok_image_annotation_enabled%22%3Afalse%2C%22responsive_web_grok_analysis_button_from_backend%22%3Afalse%2C%22responsive_web_jetfuel_frame%22%3Afalse%2C%22rweb_video_screen_enabled%22%3Atrue%2C%22responsive_web_grok_show_grok_translated_post%22%3Atrue%2C%22highlights_tweets_tab_ui_enabled%22%3Atrue%2C%22hidden_profile_likes_enabled%22%3Atrue%2C%22hidden_profile_subscriptions_enabled%22%3Atrue%2C%22subscriptions_verification_info_verified_since_enabled%22%3Atrue%2C%22subscriptions_verification_info_is_identity_verified_enabled%22%3Afalse%2C%22responsive_web_twitter_article_notes_tab_enabled%22%3Afalse%2C%22subscriptions_feature_can_gift_premium%22%3Afalse%7D "HTTP/1.1 200 OK"                                              2025-11-01 15:10:45,012 - INFO - Resolved @trewknowledge → User ID: 177264534
2025-11-01 15:10:45,012 - INFO - Fetching tweets for account: 177264534, limit=5
2025-11-01 15:10:46,008 - INFO - HTTP Request: GET https://x.com/i/api/graphql/HeWHY26ItCfUmm1e6ITjeA/UserTweets?variables=%7B%22userId%22%3A%22177264534%22%2
C%22count%22%3A40%2C%22includePromotedContent%22%3Atrue%2C%22withQuickPromoteEligibilityTweetFields%22%3Atrue%2C%22withVoice%22%3Atrue%2C%22withV2Timeline%22%3Atrue%7D&features=%7B%22articles_preview_enabled%22%3Afalse%2C%22c9s_tweet_anatomy_moderator_badge_enabled%22%3Atrue%2C%22communities_web_enable_tweet_community_results_fetch%22%3Atrue%2C%22creator_subscriptions_quote_tweet_preview_enabled%22%3Afalse%2C%22creator_subscriptions_tweet_preview_api_enabled%22%3Atrue%2C%22freedom_of_speech_not_reach_fetch_enabled%22%3Atrue%2C%22graphql_is_translatable_rweb_tweet_is_translatable_enabled%22%3Atrue%2C%22longform_notetweets_consumption_enabled%22%3Atrue%2C%22longform_notetweets_inline_media_enabled%22%3Atrue%2C%22longform_notetweets_rich_text_read_enabled%22%3Atrue%2C%22responsive_web_edit_tweet_api_enabled%22%3Atrue%2C%22responsive_web_enhance_cards_enabled%22%3Afalse%2C%22responsive_web_graphql_exclude_directive_enabled%22%3Atrue%2C%22responsive_web_graphql_skip_user_profile_image_extensions_enabled%22%3Afalse%2C%22responsive_web_graphql_timeline_navigation_enabled%22%3Atrue%2C%22responsive_web_media_download_video_enabled%22%3Afalse%2C%22responsive_web_twitter_article_tweet_consumption_enabled%22%3Atrue%2C%22rweb_tipjar_consumption_enabled%22%3Atrue%2C%22rweb_video_timestamps_enabled%22%3Atrue%2C%22standardized_nudges_misinfo%22%3Atrue%2C%22tweet_awards_web_tipping_enabled%22%3Afalse%2C%22tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled%22%3Atrue%2C%22tweet_with_visibility_results_prefer_gql_media_interstitial_enabled%22%3Afalse%2C%22tweetypie_unmention_optimization_enabled%22%3Atrue%2C%22verified_phone_label_enabled%22%3Afalse%2C%22view_counts_everywhere_api_enabled%22%3Atrue%2C%22responsive_web_grok_analyze_button_fetch_trends_enabled%22%3Afalse%2C%22premium_content_api_read_enabled%22%3Afalse%2C%22profile_label_improvements_pcf_label_in_post_enabled%22%3Afalse%2C%22responsive_web_grok_share_attachment_enabled%22%3Afalse%2C%22responsive_web_grok_analyze_post_followups_enabled%22%3Afalse%2C%22responsive_web_grok_image_annotation_enabled%22%3Afalse%2C%22responsive_web_grok_analysis_button_from_backend%22%3Afalse%2C%22responsive_web_jetfuel_frame%22%3Afalse%2C%22rweb_video_screen_enabled%22%3Atrue%2C%22responsive_web_grok_show_grok_translated_post%22%3Atrue%7D "HTTP/1.1 200 OK"                              2025-11-01 15:10:46,024 - INFO - Fetched 9 tweets from account: 177264534
2025-11-01 15:10:46,025 - INFO - ✅ Prepared 9 content items.
id='1882435683614142672' source_url='https://twitter.com/trewknowledge/status/1882435683614142672' channel_username='trewknowledge' status='pending' added_at=
datetime.datetime(2025, 11, 1, 9, 40, 46, 25153, tzinfo=datetime.timezone.utc) processed_at=None priority=1 upload_date=None caption=None likes=None video_duration=None hashtags=None post_type=None final_summary_report=None structured_summary=None error_message=None processing_metadata=None                         

id='1984229180977136127' source_url='https://twitter.com/trewknowledge/status/1984229180977136127' channel_username='trewknowledge' status='pending' added_at=
datetime.datetime(2025, 11, 1, 9, 40, 46, 25153, tzinfo=datetime.timezone.utc) processed_at=None priority=1 upload_date=None caption=None likes=None video_duration=None hashtags=None post_type=None final_summary_report=None structured_summary=None error_message=None processing_metadata=None                         

id='1984229202007306741' source_url='https://twitter.com/trewknowledge/status/1984229202007306741' channel_username='trewknowledge' status='pending' added_at=
datetime.datetime(2025, 11, 1, 9, 40, 46, 25153, tzinfo=datetime.timezone.utc) processed_at=None priority=1 upload_date=None caption=None likes=None video_duration=None hashtags=None post_type=None final_summary_report=None structured_summary=None error_message=None processing_metadata=None                         


--- Tweets by User ID ---
Account tweets: ['https://twitter.com/trewknowledge/status/1882435683614142672', 'https://twitter.com/trewknowledge/status/1984229180977136127', 'https://twit
ter.com/trewknowledge/status/1984229202007306741', 'https://twitter.com/trewknowledge/status/1984229203756347537', 'https://twitter.com/trewknowledge/status/1983169835690234285', 'https://twitter.com/trewknowledge/status/1982796096884601213', 'https://twitter.com/trewknowledge/status/1981710722250985799', 'https://twitter.com/trewknowledge/status/1981710750881333592', 'https://twitter.com/trewknowledge/status/1981710752793907648']                                        2025-11-01 15:10:46,026 - INFO - Fetching tweets for keyword: AI breakthroughs, limit=5
2025-11-01 15:10:47,069 - INFO - HTTP Request: GET https://x.com/i/api/graphql/AIdc203rPpK_k_2KWSdm7g/SearchTimeline?variables=%7B%22rawQuery%22%3A%22AI+break
throughs%22%2C%22count%22%3A20%2C%22product%22%3A%22Latest%22%2C%22querySource%22%3A%22typed_query%22%7D&features=%7B%22articles_preview_enabled%22%3Afalse%2C%22c9s_tweet_anatomy_moderator_badge_enabled%22%3Atrue%2C%22communities_web_enable_tweet_community_results_fetch%22%3Atrue%2C%22creator_subscriptions_quote_tweet_preview_enabled%22%3Afalse%2C%22creator_subscriptions_tweet_preview_api_enabled%22%3Atrue%2C%22freedom_of_speech_not_reach_fetch_enabled%22%3Atrue%2C%22graphql_is_translatable_rweb_tweet_is_translatable_enabled%22%3Atrue%2C%22longform_notetweets_consumption_enabled%22%3Atrue%2C%22longform_notetweets_inline_media_enabled%22%3Atrue%2C%22longform_notetweets_rich_text_read_enabled%22%3Atrue%2C%22responsive_web_edit_tweet_api_enabled%22%3Atrue%2C%22responsive_web_enhance_cards_enabled%22%3Afalse%2C%22responsive_web_graphql_exclude_directive_enabled%22%3Atrue%2C%22responsive_web_graphql_skip_user_profile_image_extensions_enabled%22%3Afalse%2C%22responsive_web_graphql_timeline_navigation_enabled%22%3Atrue%2C%22responsive_web_media_download_video_enabled%22%3Afalse%2C%22responsive_web_twitter_article_tweet_consumption_enabled%22%3Atrue%2C%22rweb_tipjar_consumption_enabled%22%3Atrue%2C%22rweb_video_timestamps_enabled%22%3Atrue%2C%22standardized_nudges_misinfo%22%3Atrue%2C%22tweet_awards_web_tipping_enabled%22%3Afalse%2C%22tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled%22%3Atrue%2C%22tweet_with_visibility_results_prefer_gql_media_interstitial_enabled%22%3Afalse%2C%22tweetypie_unmention_optimization_enabled%22%3Atrue%2C%22verified_phone_label_enabled%22%3Afalse%2C%22view_counts_everywhere_api_enabled%22%3Atrue%2C%22responsive_web_grok_analyze_button_fetch_trends_enabled%22%3Afalse%2C%22premium_content_api_read_enabled%22%3Afalse%2C%22profile_label_improvements_pcf_label_in_post_enabled%22%3Afalse%2C%22responsive_web_grok_share_attachment_enabled%22%3Afalse%2C%22responsive_web_grok_analyze_post_followups_enabled%22%3Afalse%2C%22responsive_web_grok_image_annotation_enabled%22%3Afalse%2C%22responsive_web_grok_analysis_button_from_backend%22%3Afalse%2C%22responsive_web_jetfuel_frame%22%3Afalse%2C%22rweb_video_screen_enabled%22%3Atrue%2C%22responsive_web_grok_show_grok_translated_post%22%3Atrue%7D&fieldToggles=%7B%22withArticleRichContentState%22%3Afalse%7D "HTTP/1.1 200 OK"                                2025-11-01 15:10:47,115 - INFO - Fetched 20 tweets from keyword: AI breakthroughs
2025-11-01 15:10:47,116 - INFO - ✅ Prepared 20 content items.
id='1984555998980555109' source_url='https://twitter.com/YuanZhangZhu14/status/1984555998980555109' channel_username='YuanZhangZhu14' status='pending' added_a
t=datetime.datetime(2025, 11, 1, 9, 40, 47, 116793, tzinfo=datetime.timezone.utc) processed_at=None priority=1 upload_date=None caption=None likes=None video_duration=None hashtags=None post_type=None final_summary_report=None structured_summary=None error_message=None processing_metadata=None                      

id='1984555258362880038' source_url='https://twitter.com/grok/status/1984555258362880038' channel_username='grok' status='pending' added_at=datetime.datetime(
2025, 11, 1, 9, 40, 47, 116793, tzinfo=datetime.timezone.utc) processed_at=None priority=1 upload_date=None caption=None likes=None video_duration=None hashtags=None post_type=None final_summary_report=None structured_summary=None error_message=None processing_metadata=None                                          

id='1984555027185484259' source_url='https://twitter.com/grok/status/1984555027185484259' channel_username='grok' status='pending' added_at=datetime.datetime(


--- Tweets by Keyword ---
Keyword tweets: ['https://twitter.com/YuanZhangZhu14/status/1984555998980555109', 'https://twitter.com/grok/status/1984555258362880038', 'https://twitter.com/
grok/status/1984555027185484259', 'https://twitter.com/grok/status/1984554862152204321', 'https://twitter.com/grok/status/1984552363743723682', 'https://twitter.com/vgman94/status/1984552242821939622', 'https://twitter.com/grok/status/1984550802858631394', 'https://twitter.com/sayed_bin54449/status/1984548500315480126', 'https://twitter.com/grok/status/1984548047649718698', 'https://twitter.com/ZenKairos01/status/1984547454075674705', 'https://twitter.com/grok/status/1984545215332634747', 'https://twitter.com/O4SI5/status/1984545137746161940', 'https://twitter.com/Ayush_Gupta_374/status/1984545059719823551', 'https://twitter.com/CryptoT9468/status/1984544841561481458', 'https://twitter.com/Byte_Beard/status/1984541646407532975', 'https://twitter.com/genaisummitsf/status/1984540997909397800', 'https://twitter.com/Mslrdy20/status/1984538990863884766', 'https://twitter.com/grok/status/1984537439759942016', 'https://twitter.com/grok/status/1984537421460173148', 'https://twitter.com/olusegun04/status/1984537197991903320']                                                                          (.venv) PS C:\Users\voutl\OneDrive\Documents\Projects\insta_summarizer>



"""