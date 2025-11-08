from bs4 import BeautifulSoup
from datetime import datetime, timezone
from src.database.db import Database
from src.database.schemas import RssFeedSchema


def detect_category(query: str) -> str:
    q = query.lower()

    if any(k in q for k in ["intern", "fresher", "entry level", "graduate", "trainee", "junior"]):
        return "Internships / Entry Level"
    if any(k in q for k in ["data", "machine learning", "ai", "analyst", "analytics", "scientist", "business intelligence"]):
        return "Data & AI"
    if any(k in q for k in ["devops", "cloud", "infrastructure", "platform", "aws", "azure", "gcp", "kubernetes", "docker", "sre"]):
        return "Cloud & DevOps"
    if any(k in q for k in ["frontend", "backend", "full stack", "developer", "programmer", "software", "engineer"]):
        return "Development"
    if any(k in q for k in ["mobile", "android", "ios", "security", "qa", "test", "blockchain", "cybersecurity"]):
        return "Mobile / Security / QA"
    if any(k in q for k in ["remote", "hybrid", "wfh", "work from home", "flexible"]):
        return "Remote / Flexible"
    return "General"


def detect_platform(query: str) -> str:
    q = query.lower()
    if "linkedin.com" in q:
        return "LinkedIn"
    if "naukri.com" in q:
        return "Naukri"
    if "indeed.com" in q:
        return "Indeed"
    if "glassdoor" in q:
        return "Glassdoor"
    if "unstop.com" in q:
        return "Unstop"
    if "lever.co" in q:
        return "Lever"
    if "greenhouse.io" in q:
        return "Greenhouse"
    if "zohorecruit" in q:
        return "ZohoRecruit"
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

        category = detect_category(query)
        platform = detect_platform(query)

        feed = RssFeedSchema(
            _id=rss_url,
            search_query=query,
            category=category,
            platform=platform,
            is_active=True,
            last_checked_at=datetime.now(timezone.utc),
        )

        db.upsert_rss_feed(feed)
        count += 1

    print(f"✅ Successfully processed and saved {count} alerts to MongoDB.")


if __name__ == "__main__":
    extract_and_store_alerts_from_html("temp_files/alerts.html")
