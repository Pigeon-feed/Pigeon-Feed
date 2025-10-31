# In: utils/create_session.py
import instaloader
import os
import sys
import browser_cookie3  # We are using this library
import requests

# Add the project root to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import Config, logger

SESSION_FILE = "temp_files/session.json"

# --- IMPORTANT: PASTE YOUR EXACT FIREFOX USER-AGENT BELOW ---
# Visit https://www.whatismybrowser.com/ in your logged-in Firefox and copy the User-Agent string.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:144.0) Gecko/20100101 Firefox/144.0"
)
# --- END OF USER-AGENT FIX ---


def create_session_from_firefox():
    """
    Automatically imports the high-trust session from a logged-in
    Firefox browser. This is the most reliable method.
    """

    if not Config.INSTA_ACCOUNTS:
        logger.error("No Instagram accounts configured in your .env file.")
        return

    USERNAME = Config.INSTA_ACCOUNTS[0][0]

    try:
        logger.info("--- Firefox Session Importer ---")
        logger.info("Please make sure you are logged into Instagram on FIREFOX.")

        # 1. Load the complete cookie jar from Firefox
        logger.info("Loading cookies from Firefox...")
        cookie_jar = browser_cookie3.firefox(domain_name="instagram.com")

        # Use the exact User-Agent string
        firefox_user_agent = USER_AGENT

        # Set all relevant headers from your browser (except Cookie and Host)
        firefox_headers = {
            "User-Agent": firefox_user_agent,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.5",
            "Connection": "keep-alive",
            "Referer": "https://www.instagram.com/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
            "TE": "trailers",
            # Do not include Cookie or Host
        }

        # Re-create Instaloader with correct User-Agent
        L = instaloader.Instaloader(
            download_videos=False,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            quiet=False,
            user_agent=firefox_user_agent,
        )

        # Set all headers for requests session before any requests
        L.context._session.headers.update(firefox_headers)

        # Also set User-Agent for all adapters (covers redirects, etc.)
        for prefix, adapter in L.context._session.adapters.items():
            if hasattr(adapter, "add_headers"):
                adapter.add_headers = lambda request, **kwargs: request.headers.update(
                    {"User-Agent": firefox_user_agent}
                )

        # 2. Manually copy all cookies into instaloader's session
        # (This uses L.context._session, as you correctly found)
        logger.info(f"Found cookies. Importing them...")
        count = 0
        csrf_token_value = None  # Store the correct csrftoken value
        for cookie in cookie_jar:
            if cookie.name in ["sessionid", "csrftoken", "ds_user_id", "rur", "mid"]:
                L.context._session.cookies.set(
                    name=cookie.name,
                    value=cookie.value,
                    domain=cookie.domain,
                    path=cookie.path,
                    expires=cookie.expires,
                )
                count += 1
                # Save csrftoken for instagram.com and path '/'
                if (
                    cookie.name == "csrftoken"
                    and cookie.domain.endswith("instagram.com")
                    and cookie.path == "/"
                ):
                    csrf_token_value = cookie.value
        logger.info(f"Imported {count} essential cookies.")

        if count == 0:
            raise Exception("No Instagram cookies found in Firefox. Are you logged in?")

        # 3. Set the username for validation
        L.context.login_username = USERNAME

        # 4. Set the CSRF token in the header, which is also critical
        if not csrf_token_value:
            # Fallback: try to find any csrftoken if not found above
            for cookie in cookie_jar:
                if cookie.name == "csrftoken":
                    csrf_token_value = cookie.value
                    break
        if not csrf_token_value:
            raise Exception(
                "Could not find a valid csrftoken cookie for instagram.com."
            )

        # Set CSRF token header
        L.context._session.headers["X-Csrftoken"] = csrf_token_value

        # 5. Validate the session
        logger.info(f"Validating session for user '{USERNAME}'...")

        # Use web endpoint for validation instead of API
        test_url = "https://www.instagram.com/accounts/edit/"
        resp = L.context._session.get(test_url)
        logger.info(f"Direct GET to {test_url}: status {resp.status_code}")

        # Check if redirected to login or got a valid page
        if resp.status_code == 200 and "profilePage" in resp.text:
            logger.info(
                f"✅ Successfully validated session for {USERNAME} using web endpoint!"
            )
            validated_username = USERNAME
        elif resp.status_code == 200:
            logger.warning(
                "Received 200 OK but could not find profilePage marker. Check if session is really valid."
            )
            validated_username = USERNAME
        else:
            raise Exception(
                "Session validation failed: likely redirected to login or error page."
            )

        # 6. Set the final username in the context for saving
        L.context.username = validated_username

        # 7. Save the session file.
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        L.save_session_to_file(SESSION_FILE)

        logger.info(
            f"✅ Successfully saved complete, high-trust session file to '{SESSION_FILE}'"
        )
        logger.info("You can now run your main application!")

    except Exception as e:
        logger.error(f"❌ Failed to import Firefox session.")
        logger.error(f"Error details: {e}", exc_info=True)
        logger.error(
            "Make sure Firefox is installed and you are logged into instagram.com."
        )


if __name__ == "__main__":
    create_session_from_firefox()
