# twitter_create_session.py
import asyncio
import json
import os
import urllib.parse
from twscrape.utils import parse_cookies
from twscrape import API

DB_FILE = "temp_files/accounts.db"
COOKIES_FILE = "temp_files/x_cookies.json"
USERNAME = "Jayendravoutla"

async def main():
    if not os.path.exists("temp_files"):
        os.makedirs("temp_files", exist_ok=True)

    if not os.path.exists(COOKIES_FILE):
        print(f"❌ Missing {COOKIES_FILE}. Export cookies from your browser first.")
        return

    # --- Load and normalize cookies ---
    raw = json.load(open(COOKIES_FILE, "r"))
    if isinstance(raw, list):
        raw_cookies = {c["name"]: c["value"] for c in raw if "name" in c and "value" in c}
    elif isinstance(raw, dict):
        raw_cookies = raw
    else:
        print("❌ Unknown cookie file format")
        return

    # Decode and sanitize cookie values
    cookies = {}
    for k, v in raw_cookies.items():
        # URL decode and strip extra quotes
        decoded = urllib.parse.unquote(v).strip('"')
        cookies[k] = decoded

    # Check essentials
    required = {"auth_token", "ct0"}
    missing = [k for k in required if k not in cookies]
    if missing:
        print(f"⚠️ Missing essential cookies: {missing}")
        return
    else:
        print(f"✅ Cookies look good: found {list(required)}")

    # Reset DB
    if os.path.exists(DB_FILE):
        os.remove(DB_FILE)
        print("🧹 Removed old DB")

    api = API(DB_FILE)
    if isinstance(cookies, dict):
        cookie_str = "; ".join([f"{k}={v}" for k, v in cookies.items()])
    else:
        cookie_str = cookies

    # Try to add account using cookies only
    try:
        await api.pool.add_account(USERNAME, "", "", "", cookies=cookie_str)
    except TypeError:
        await api.pool.add_account(USERNAME, cookies=cookie_str)

    accounts = await api.pool.get_all()
    for acc in accounts:
        print(f"🧩 Account: {acc.username}, active={acc.active}")

    # Quick validation
    try:
        user = await api.user_by_login(USERNAME)
        print(f"✅ Cookie session works! User found: {user.username}")
    except Exception as e:
        print(f"⚠️ Cookie check failed but DB is ready: {e}")

if __name__ == "__main__":
    asyncio.run(main())
