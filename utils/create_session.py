import os
import sys
from instagrapi import Client
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import Config, logger

SESSION_FILE = "temp_files/session.json"

def create_instagram_session():
    """
    Performs a fresh login to Instagram to create a trusted session file.
    This is intended for manual execution to solve login challenges.
    """
    if not Config.INSTA_ACCOUNTS:
        logger.error("No Instagram accounts configured in your .env file.")
        return

    # For simplicity, this script will use the FIRST account in your .env list.
    # You can enhance this to select a specific user if needed.
    USERNAME, PASSWORD = Config.INSTA_ACCOUNTS[0]
    logger.info(f"This script will attempt to create a session for the user: '{USERNAME}'")
    
    if os.path.exists(SESSION_FILE):
        logger.info(f"'{SESSION_FILE}' already exists. Deleting it to force a fresh login.")
        os.remove(SESSION_FILE)

    cl = Client()
    cl.delay_range = [1, 3]

    try:
        logger.info(f"Attempting to log in as '{USERNAME}'...")

        # Instagrapi will prompt for challenge solutions in the console.
        cl.login(USERNAME, PASSWORD)

        # If login is successful, save the session
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        cl.dump_settings(SESSION_FILE)

        logger.info(f"✅ Successfully logged in and saved session to '{SESSION_FILE}'")
        logger.info("You can now run your main discoverer script.")

    except Exception as e:
        logger.error(f"❌ An error occurred during login: {e}")
        logger.error("Please try again. If you received a challenge, you might need to enter a code from your email or SMS.")

if __name__ == "__main__":
    create_instagram_session()