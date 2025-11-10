# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html

# extract_and_store_alerts_from_html("temp_files/alerts.html")

import asyncio
from src.services.job_discoverer import JobDiscovererService

jobs = JobDiscovererService()

asyncio.run(
    jobs.run_once()
)
