import re
import os
from bs4 import BeautifulSoup
from datetime import datetime, timezone
from src.database.db import Database
from src.database.schemas import RssFeedSchema

# def detect_category(query: str) -> str:
#     q = query.lower()

#     categories = {
#         # -------------------------------------------------------
#         # PRIORITY 1: LEADERSHIP & EXECUTIVE ROLES
#         # -------------------------------------------------------
#         "technology leadership and executive roles": [
#             "cto", "cio", "chief ai officer", "vp engineering", 
#             "chief technology officer", "director of engineering",
#             "technical lead", "engineering manager" # Moved here from Product
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 2: PRODUCT & PROJECT MANAGEMENT
#         # -------------------------------------------------------
#         "product and project management": [
#             "product manager", "project manager", "program manager", 
#             "business analyst", "it consultant", 
#             "scrum master"
#             # Removed "Solution Architect" (Moved to Software)
#             # Removed "Tech Lead/Eng Manager" (Moved to Leadership)
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 3: CYBER SECURITY
#         # -------------------------------------------------------
#         "cybersecurity and risk management": [
#             "cyber security analyst", "security engineer", "penetration tester", 
#             "network security engineer", "iam specialist", "security architect", 
#             "compliance officer"
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 4: DATA SCIENCE
#         # -------------------------------------------------------
#         "data science and analyst": [
#             "data analyst", "business intelligence analyst", "data engineer", 
#             "data scientist", "machine learning engineer", "ai engineer", 
#             "data architect", "big data engineer"
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 5: EMERGING TECH
#         # -------------------------------------------------------
#         "emerging technologies and innovation": [
#             "blockchain developer", "blockchain architect", "iot engineer", 
#             "rpa developer", "mlops engineer", "prompt engineer", 
#             "ux researcher", "devsecops engineer"
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 6: QA & TESTING
#         # -------------------------------------------------------
#         "quality assurance and testing": [
#             "qa engineer", "test engineer", "automation tester", 
#             "manual tester", "performance tester", "test analyst"
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 7: DEVOPS & INFRASTRUCTURE
#         # -------------------------------------------------------
#         "cloud, devops and infrastructure": [
#             "devops engineer", "site reliability engineer", "sre", 
#             "cloud engineer", "cloud architect", "infrastructure engineer", 
#             "systems administrator", "network engineer", 
#             "build and release engineer", "technical support engineer", 
#             "production support engineer"
#         ],

#         # -------------------------------------------------------
#         # PRIORITY 8: SOFTWARE ENGINEERING (The Catch-All)
#         # -------------------------------------------------------
#         "software development and engineering": [
#             "software engineer", "software developer", "front end developer", 
#             "back end developer", "full stack developer", "web developer", 
#             "mobile app developer", "ui developer", "ux designer", 
#             "game developer", "ios", "android", 
#             "developer", "game",
#             "solution architect" # Moved here because it is a technical/dev role
#         ]
#     }

#     for category, keywords in categories.items():
#         for kw in keywords:
#             # Regex \b ensures exact word matching
#             pattern = r"\b" + re.escape(kw) + r"\b"
#             if re.search(pattern, q):
#                 return category

#     return "other"



QUERY_LEADERSHIP = '("CTO" OR "CIO" OR "Chief AI Officer" OR "VP Engineering" OR "Chief Technology Officer" OR "Director of Engineering")'
QUERY_PRODUCT_MGMT = '("Product Manager" OR "Project Manager" OR "Program Manager" OR "Business Analyst" OR "Solution Architect" OR "IT Consultant" OR "Scrum Master")'

QUERY_CYBERSECURITY = '("Cyber Security Analyst" OR "Security Engineer" OR "Penetration Tester" OR "Network Security Engineer" OR "IAM Specialist" OR "Security Architect" OR "Compliance Officer")'

QUERY_DATA_SCIENCE = '("Data Analyst" OR "Business Intelligence Analyst" OR "Data Engineer" OR "Data Scientist" OR "Machine Learning Engineer" OR "AI Engineer" OR "Data Architect" OR "Big Data Engineer")'

QUERY_EMERGING_TECH = '("Blockchain Developer" OR "Blockchain Architect" OR "IoT Engineer" OR "RPA Developer" OR "MLOps Engineer" OR "Prompt Engineer" OR "UX Researcher" OR "DevSecOps Engineer")'

QUERY_QA_TESTING = '("QA Engineer" OR "Test Engineer" OR "Automation Tester" OR "Manual Tester" OR "Performance Tester" OR "Test Analyst")'

QUERY_DEVOPS = '("DevOps Engineer" OR "Site Reliability Engineer" OR "SRE" OR "Cloud Engineer" OR "Cloud Architect" OR "Infrastructure Engineer" OR "Systems Administrator" OR "Network Engineer" OR "Build and Release Engineer" OR "Technical Support Engineer" OR "Production Support Engineer")'

QUERY_SOFTWARE_ENG = '("Software Engineer" OR "Software Developer" OR "Front End Developer" OR "Back End Developer" OR "Full Stack Developer" OR "Web Developer" OR "Mobile App Developer" OR "UI Developer" OR "UX Designer" OR "Game Developer" OR "Game" OR "IOS" OR "Android" OR "Developer" OR "Technical Lead" OR "Engineering Manager")'


# --- 2. HELPER FUNCTION TO CLEAN GOOGLE SYNTAX ---
def parse_google_query(raw_query):
    """
    Turns '("Java" OR "Python")' into ['java', 'python']
    """
    # Remove parentheses and quotes
    clean = raw_query.replace('(', '').replace(')', '').replace('"', '')
    
    # Split by ' OR ' (note the spaces)
    keywords = clean.split(' OR ')
    
    # Strip whitespace and lowercase
    return [k.strip().lower() for k in keywords if k.strip()]


# --- 3. THE MAIN DETECTION FUNCTION ---
def detect_category(query: str) -> str:
    q = query.lower()

    # Map Categories to your Raw Query Variables
    # THE ORDER HERE IS CRITICAL (Priority 1 to 8)
    categories_map = {
        "technology leadership and executive roles": QUERY_LEADERSHIP,
        "product and project management": QUERY_PRODUCT_MGMT,
        "cybersecurity and risk management": QUERY_CYBERSECURITY,
        "data science and analyst": QUERY_DATA_SCIENCE,
        "emerging technologies and innovation": QUERY_EMERGING_TECH,
        "quality assurance and testing": QUERY_QA_TESTING,
        "cloud, devops and infrastructure": QUERY_DEVOPS,
        "software development and engineering": QUERY_SOFTWARE_ENG
    }

    for category, raw_query_string in categories_map.items():
        # Convert the raw string to a list of keywords on the fly
        keywords = parse_google_query(raw_query_string)
        
        for kw in keywords:
            # Use Regex for exact word matching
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