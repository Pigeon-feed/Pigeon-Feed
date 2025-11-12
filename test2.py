import asyncio
from src.services.job_discoverer import JobDiscovererService

jobs = JobDiscovererService()

asyncio.run(
    jobs.run_once()
)

# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html

# extract_and_store_alerts_from_html("temp_files/alerts.html")


"""
emerging technologies and innovation
cybersecurity and risk management
data science and analyst
cloud, devops and infrastructure
product and project management
quality assurance and testing
software development and engineering
technology leadership and executive roles
"""


