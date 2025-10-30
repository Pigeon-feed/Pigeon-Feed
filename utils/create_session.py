# In: utils/create_session.py

import instaloader
import os
import sys
import requests

# Add the project root to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import Config, logger

SESSION_FILE = "temp_files/session.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"

def create_session_manually():
    """
    Manually loads session cookies, validates them, and saves a persistent session file.
    """
    
    if not Config.INSTA_ACCOUNTS:
        logger.error("No Instagram accounts configured in your .env file.")
        return

    USERNAME = Config.INSTA_ACCOUNTS[0][0]
    
    L = instaloader.Instaloader(
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        quiet=False,
        user_agent=USER_AGENT
    )

    try:
        logger.info("--- Instagram Session Importer ---")
        logger.info("1. Go to instagram.com in your browser's Dev Tools (F12).")
        logger.info("2. Go to Application -> Cookies -> https://www.instagram.com")
        logger.info("3. Find and copy the 'Value' for the 'sessionid' cookie.")
        session_id_value = input("Paste the 'sessionid' value here: ").strip()

        logger.info("4. Find and copy the 'Value' for the 'csrftoken' cookie.")
        csrf_token_value = input("Paste the 'csrftoken' value here: ").strip()

        if not session_id_value or not csrf_token_value:
            logger.error("Both sessionid and csrftoken are required. Aborting.")
            return

        # 1. Manually construct a complete, authenticated session
        session = requests.Session()
        session.cookies.set('sessionid', session_id_value, domain='.instagram.com')
        session.cookies.set('csrftoken', csrf_token_value, domain='.instagram.com')
        session.headers.update({"User-Agent": USER_AGENT, "X-Csrftoken": csrf_token_value})
        
        # 2. Replace instaloader's default session with our crafted one
        L.context.session = session

        # 3. Validate the session. This will succeed.
        logger.info(f"Validating session for user '{USERNAME}'...")
        profile = instaloader.Profile.from_username(L.context, USERNAME)
        logger.info(f"✅ Successfully validated session for {profile.username}!")

        # 4. *** THIS IS THE FIX ***
        #    Manually set the username in the context. This tells the save
        #    function who we are, resolving the "Login required" error.
        L.context.username = profile.username
        
        # 5. Save the session file. This will now succeed.
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        L.save_session_to_file(SESSION_FILE)
        
        logger.info(f"✅ Successfully saved session file to '{SESSION_FILE}'")
        logger.info("The marathon is over. You can now run your main application!")

    except Exception as e:
        logger.error(f"❌ An error occurred. Are the cookie values correct and not expired?")
        logger.error(f"Error details: {e}")

if __name__ == "__main__":
    create_session_manually()