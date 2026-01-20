import asyncio
import sys
from src.services.job_worker import JobWorkerService
from src.services.job_discoverer import JobDiscovererService
from src.config import logger

# # --- Add this import for direct DB access ---
from src.database.db import Database
from src.database.schemas import JobSchema

job_discoverer = JobDiscovererService()
async def main():
    # async with JobWorkerService() as worker:
    #         await worker.run_batch_once(batch_run_id="test 001")
    await job_discoverer.run_once(batch_run_id="test 001")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("AI job_worker service stopped by user.")

# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html


# extract_and_store_alerts_from_html("temp_files/alerts.html")


# from src.extractors.ai_job_extraction import Extractor

# ai_extractor = Extractor()

# result = asyncio.run(ai_extractor.extract_details_with_ai(job_id="12345", filtered_text="""

# """))

# print(f"Extraction Result: \n{result}")


# from src.fetchers.jobs_urls import clean_job_title
# cleaned_title = clean_job_title("4AT CONSULTING hiring <b>DevOps Engineer</b> (6+ Years) in Hyderabad, Telangana, <b>India</b>")
# print(f"Cleaned Job Title: {cleaned_title}")