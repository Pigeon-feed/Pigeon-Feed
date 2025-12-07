# import asyncio
# import aiohttp
# from src.services.job_discoverer import JobDiscovererService
# from src.services.job_worker import JobWorkerService
# from src.extractors.jina_filter import Filter
# from src.config import logger

# # jobs = JobDiscovererService()

# # asyncio.run(
# #     jobs.run_once()
# # )

# async def main():
#     """Main function to run the service in a continuous loop."""
#     sleep_duration = 60 * 5  # 5 minutes
#     while True:
#         try:
#             async with JobWorkerService() as service:
#                 await service.run_batch_once()
#         except Exception as e:
#             logger.error(f"Unexpected error in main loop: {e}", exc_info=True)

#         logger.info(f"Sleeping for {sleep_duration} seconds.")
#         await asyncio.sleep(sleep_duration)


# if __name__ == "__main__":
#     try:
#         asyncio.run(main())
#     except KeyboardInterrupt:
#         logger.info("AI job_worker service stopped by user.")

import src.extractors.jina_filter as Filter

Filter_instance = Filter()

with open(r"temp_files/sample.md", "r", encoding="utf-8") as f:
    markdown_content = f.read()

filtered_markdown = Filter_instance.filter_markdown(
    markdown_content, platform="Naukri"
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
