import asyncio
from src.services.job_worker import JobWorkerService
from src.config import logger

async def main():
    """Main function to run the service in a continuous loop."""
    sleep_duration = 60 * 5 # Sleep for 5 minutes
    
    while True:
        try:
            async with JobWorkerService() as service:
                await service.run_batch_once()
        except Exception as e:
            logger.error(f"An unexpected error occurred in the main loop: {e}", exc_info=True)
        
        logger.info(f"Sleeping for {sleep_duration} seconds.")
        await asyncio.sleep(sleep_duration)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("AI job_worker service stopped by user.")