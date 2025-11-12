from bs4 import BeautifulSoup
from datetime import datetime, timezone
from src.database.db import Database
from src.database.schemas import RssFeedSchema


def detect_category(query: str) -> str:
    q = query.lower()

    categories = {
        "emerging technologies and innovation": [
            "blockchain", "iot", "rpa", "mlops", "prompt engineer", "ux researcher"
        ],
        "cybersecurity and risk management": [
            "cyber", "security", "penetration", "iam", "compliance", "infosec"
        ],
        "data science and analyst": [
            "data", "machine learning", "ml", "ai", "big data", "bi", "analytics"
        ],
        "cloud, devops and infrastructure": [
            "devops", "sre", "cloud", "infrastructure", "systems administrator",
            "network engineer", "production support", "build and release"
        ],
        "product and project management": [
            "product manager", "project manager", "program manager", "scrum master",
            "business analyst", "solution architect", "it consultant", "engineering manager"
        ],
        "quality assurance and testing": [
            "qa", "test", "tester", "automation", "performance testing"
        ],
        "software development and engineering": [
            "software engineer", "developer", "front end", "back end", "full stack",
            "web developer", "mobile app", "ios", "android", "ui", "ux", "game"
        ],
        "technology leadership and executive roles": [
            "cto", "cio", "vp engineering", "chief ai", "technical lead", "engineering manager"
        ],
    }

    for category, keywords in categories.items():
        for kw in keywords:
            if kw in q:
                return category

    return "other"


def detect_platform(query: str) -> str:
    q = query.lower()
    if "linkedin.com" in q:
        return "LinkedIn"
    if "naukri.com" in q:
        return "Naukri"
    if "indeed.com" in q:
        return "Indeed"
    if "unstop.com" in q:
        return "Unstop"
    if "lever.co" in q:
        return "Lever"
    if "greenhouse.io" in q:
        return "Greenhouse"
    if "wellfound.com" in q:
        return "Wellfound"
    return "Other"


def extract_and_store_alerts_from_html(html_path="temp_files/alerts.html"):
    """
    Parses Google Alerts HTML, detects metadata, and stores in MongoDB.
    """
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

        db.upsert_rss_feed(feed)
        count += 1

    print(f"✅ Successfully processed and saved {count} alerts to MongoDB.")


if __name__ == "__main__":
    extract_and_store_alerts_from_html("temp_files/alerts.html")
