import asyncio
# import sys
# from src.services.job_worker import JobWorkerService
# from src.config import logger

# # --- Add this import for direct DB access ---
# from src.database.db import Database
# from src.database.schemas import JobSchema


# def get_job_by_url(url: str):
#     """
#     Fetch a job from the database by its job_url.
#     Returns a JobSchema instance or None.
#     """
#     db = Database()
#     doc = db.jobs.find_one({"job_url": url})
#     if doc:
#         return JobSchema(**doc)
#     return None


# async def process_single_job_by_url(url: str):
#     """Fetch a job by URL and process it once."""
#     job = get_job_by_url(url)
#     if not job:
#         logger.error(f"No job found in DB for URL: {url}")
#         return
#     async with JobWorkerService() as service:
#         await service.process_one_job(job)


# async def main():
#     """Main function to run the service in a continuous loop or process a single job by URL."""
#     # If a URL is passed as an argument, process only that job
#     if len(sys.argv) > 1:
#         url = sys.argv[1]
#         logger.info(f"Processing single job for URL: {url}")
#         await process_single_job_by_url(url)
#         return

#     sleep_duration = 60 * 5  # Sleep for 5 minutes

#     while True:
#         try:
#             async with JobWorkerService() as service:
#                 await service.run_batch_once()
#         except Exception as e:
#             logger.error(
#                 f"An unexpected error occurred in the main loop: {e}", exc_info=True
#             )

#         logger.info(f"Sleeping for {sleep_duration} seconds.")
#         await asyncio.sleep(sleep_duration)


# if __name__ == "__main__":
#     try:
#         asyncio.run(main())
#     except KeyboardInterrupt:
#         logger.info("AI job_worker service stopped by user.")

# from utils.extract_alerts_from_html import extract_and_store_alerts_from_html


# extract_and_store_alerts_from_html("temp_files/alerts.html")


from src.extractors.ai_job_extraction import Extractor

ai_extractor = Extractor()

result = asyncio.run(ai_extractor.extract_details_with_ai(job_id="12345", filtered_text="""

"""))

print(f"Extraction Result: \n{result}")