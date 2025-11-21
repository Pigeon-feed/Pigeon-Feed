import re
import os
from bs4 import BeautifulSoup
from datetime import datetime, timezone
from src.database.db import Database
from src.database.schemas import RssFeedSchema

def detect_category(query: str) -> str:
    q = query.lower()
    
    categories = {
        # 1. EMERGING TECH
        "emerging technologies and innovation": [
            "blockchain developer", "blockchain architect", "iot engineer", 
            "rpa developer", "mlops engineer", "prompt engineer", 
            "ux researcher", "devsecops engineer"
        ],

        # 2. CYBER SECURITY
        "cybersecurity and risk management": [
            "cyber security analyst", "security engineer", "penetration tester", 
            "network security engineer", "iam specialist", "security architect", 
            "compliance officer"
        ],

        # 3. DATA SCIENCE
        "data science and analyst": [
            "data analyst", "business intelligence analyst", "data engineer", 
            "data scientist", "machine learning engineer", "ai engineer", 
            "data architect", "big data engineer"
        ],

        # 4. LEADERSHIP (Pure Executive Roles Only)
        # REMOVED: "technical lead", "engineering manager" (Moved to Product Mgmt below)
        "technology leadership and executive roles": [
            "cto", "cio", "chief ai officer", "vp engineering", 
            "chief technology officer", "director of engineering"
        ],

        # 5. DEVOPS & INFRASTRUCTURE
        "cloud, devops and infrastructure": [
            "devops engineer", "site reliability engineer", "sre", 
            "cloud engineer", "cloud architect", "infrastructure engineer", 
            "systems administrator", "network engineer", 
            "build and release engineer", "technical support engineer", 
            "production support engineer"
        ],

        # 6. QA & TESTING
        "quality assurance and testing": [
            "qa engineer", "test engineer", "automation tester", 
            "manual tester", "performance tester", "test analyst"
        ],

        # 7. PRODUCT & PROJECT MANAGEMENT (Updated)
        # ADDED: "technical lead", "engineering manager" here
        "product and project management": [
            "product manager", "project manager", "program manager", 
            "business analyst", "solution architect", "it consultant", 
            "scrum master", "technical lead", "engineering manager"
        ],

        # 8. SOFTWARE ENGINEERING (Catch-All)
        "software development and engineering": [
            "software engineer", "software developer", "front end developer", 
            "back end developer", "full stack developer", "web developer", 
            "mobile app developer", "ui developer", "ux designer", 
            "game developer", "ios", "android", 
            "developer", "game"
        ]
    }

    for category, keywords in categories.items():
        for kw in keywords:
            pattern = r"\b" + re.escape(kw) + r"\b"
            if re.search(pattern, q):
                return category

    return "other"

def detect_platform(query: str) -> str:
    q = query.lower()
    # Dictionary mapping is cleaner and easier to extend
    platforms = {
        "linkedin.com": "LinkedIn",
        "naukri.com": "Naukri",
        "indeed.com": "Indeed",
        "unstop.com": "Unstop",
        "lever.co": "Lever",
        "greenhouse.io": "Greenhouse",
        "wellfound.com": "Wellfound",
        "ycombinator.com": "YCombinator"
    }
    
    for key, name in platforms.items():
        if key in q:
            return name
            
    return "Other"

def extract_and_store_alerts_from_html(html_path="temp_files/alerts.html"):
    if not os.path.exists(html_path):
        print(f"❌ Error: File not found at {html_path}")
        return

    db = Database()

    with open(html_path, "r", encoding="utf-8") as f:
        soup = BeautifulSoup(f, "html.parser")

    alert_items = soup.find_all("li", class_="alert_instance")
    print(f"📄 Found {len(alert_items)} alerts in {html_path}")

    count = 0
    for li in alert_items:
        query_span = li.find("div", class_="query_div").find("span")
        query = query_span.get_text(strip=True) if query_span else None

        rss_link_tag = li.find("a", href=True)
        
        # Validate URL structure to ensure it's a feed
        rss_url = None
        if rss_link_tag and "/alerts/feeds/" in rss_link_tag["href"]:
            rss_url = "https://www.google.com" + rss_link_tag["href"]

        if not query or not rss_url:
            continue

        platform = detect_platform(query)
        category = detect_category(query)

        feed = RssFeedSchema(
            _id=rss_url,
            search_query=query,
            platform=platform,
            category=category,
            is_active=True,
            last_checked_at=datetime.now(timezone.utc),
        )

        try:
            db.upsert_rss_feed(feed)
            count += 1
        except Exception as e:
            print(f"⚠️ Failed to save alert: {query}. Error: {e}")

    print(f"✅ Successfully processed and saved {count} alerts to MongoDB.")

if __name__ == "__main__":
    extract_and_store_alerts_from_html("temp_files/alerts.html")