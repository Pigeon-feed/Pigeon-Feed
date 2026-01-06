import google.generativeai as genai
import time
from PIL import Image
from typing import List, Optional
from google.api_core import exceptions
from src.config import logger, Config

try:
    from src.notifier.bot_api_client import BotApiClient
except ImportError:
    logger.warning("Could not import BotApiClient. Critical alerts will be disabled.")
    class BotApiClient:
        def send_all_api_keys_exhausted_alert(self):
            return False

class ImageProcessor:
    """
    Processes a collection of images from a single post, sending them
    all in a single API call to Google Gemini to generate a cohesive summary.
    This processor now accepts a list of paths, not a folder.
    """

    def __init__(self):
        # Configure the Gemini API client
        genai.configure(api_key=Config.GEMINI_API_KEYS)
        self.model = genai.GenerativeModel("gemini-2.0-flash-lite")
        if self.model:
            logger.info("Image processor initialized", extra={
                "service": "ImageProcessor",
                "model": "gemini-2.0-flash-lite",
                "event_category": "initialization"
            })
        else:
            logger.error("Image processor received no Gemini model", extra={
                "service": "ImageProcessor",
                "event_category": "initialization",
                "status": "failed"
            })

    def process(self, image_paths: List[str]) -> Optional[str]:
        """
        Analyzes all images in a provided list and returns a single summary.

        Args:
            image_paths: A list of absolute string paths to the image files.

        Returns:
            A string containing the generated summary, or None if an error occurs.
        """
        start_time = time.time()
        
        if not self.model:
            logger.error("Gemini model is not initialized, cannot process images", extra={
                "service": "ImageProcessor",
                "event_category": "media_processing",
                "pipeline_stage": "processing",
                "status": "failed"
            })
            return None
        
        backoff_delay_seconds = 20

        # The list of paths is now the argument
        if not image_paths:
            logger.warning("No image paths provided for processing", extra={
                "service": "ImageProcessor",
                "image_count": 0,
                "event_category": "media_processing",
                "pipeline_stage": "processing"
            })
            return "No images were found in this post."

        # 1. Prepare the prompt and images for the single API call
        prompt_parts = [
            """
            You are a tech analyst. The following images are from a single social media post, likely an informational carousel.
            Analyze all images in the sequence they are provided. Your task is to synthesize the information across all of them into one, single, cohesive summary.
            - Transcribe important text, code snippets, or titles from each image.
            - Explain any diagrams, charts, or key visual elements.
            - Capture the main topic and the key takeaways presented across the entire post.
            - Provide a final, well-structured summary.
            """
        ]

        image_objects = []
        for path in image_paths:
            try:
                img = Image.open(path)
                image_objects.append(img)
            except Exception as e:
                logger.warning("Could not process image file", extra={
                    "service": "ImageProcessor",
                    "path": path,
                    "error": str(e),
                    "event_category": "media_processing",
                    "pipeline_stage": "processing"
                })
                continue

        if not image_objects:
            logger.warning("Could not read any image files", extra={
                "service": "ImageProcessor",
                "image_count": len(image_paths),
                "readable_count": 0,
                "event_category": "media_processing",
                "pipeline_stage": "processing"
            })
            return "Could not read any of the image files."

        prompt_parts.extend(image_objects)

        max_retries = len(Config.GEMINI_API_KEYS)
        keys_are_available = max_retries > 0

        for attempt in range(max_retries):
            try:
                logger.info("Calling Gemini API for image processing", extra={
                    "service": "ImageProcessor",
                    "image_count": len(image_objects),
                    "attempt": attempt + 1,
                    "max_retries": max_retries,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing"
                })
                response = self.model.generate_content(prompt_parts)
                duration_ms = (time.time() - start_time) * 1000
                logger.info("Image processing completed successfully", extra={
                    "service": "ImageProcessor",
                    "image_count": len(image_objects),
                    "attempt": attempt + 1,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing",
                    "duration_ms": duration_ms,
                    "status": "success"
                })
                return response.text.strip()

            except exceptions.ResourceExhausted as e:
                logger.warning("Gemini API rate limit hit, switching keys", extra={
                    "service": "ImageProcessor",
                    "attempt": attempt + 1,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing",
                    "error": str(e)
                })
                logger.info("Backing off before retrying", extra={
                    "service": "ImageProcessor",
                    "backoff_seconds": backoff_delay_seconds,
                    "event_category": "media_processing"
                })
                time.sleep(backoff_delay_seconds)
                backoff_delay_seconds *= 2

                if not Config.switch_to_next_api_key():
                    logger.critical("All Gemini API keys exhausted for ImageProcessor", extra={
                        "service": "ImageProcessor",
                        "event_category": "api_exhaustion"
                    })
                    keys_are_available = False
                    break
                
                # Re-configure the model with the new key
                self._configure_model()
                if not self.model:
                    logger.error("Failed to reconfigure model with new key", extra={
                        "service": "ImageProcessor",
                        "event_category": "media_processing",
                        "status": "failed"
                    })
                    break

            except Exception as e:
                duration_ms = (time.time() - start_time) * 1000
                logger.exception("Unexpected error during image processing", extra={
                    "service": "ImageProcessor",
                    "attempt": attempt + 1,
                    "event_category": "media_processing",
                    "pipeline_stage": "processing",
                    "duration_ms": duration_ms,
                    "status": "failed"
                })
                break
        
        if not keys_are_available:
            logger.info("Triggering all API keys exhausted alert", extra={
                "service": "ImageProcessor",
                "event_category": "api_exhaustion"
            })
            api_client = BotApiClient()
            if api_client.send_all_api_keys_exhausted_alert():
                logger.info("API keys exhausted alert sent successfully", extra={
                    "service": "ImageProcessor",
                    "event_category": "api_exhaustion",
                    "status": "success"
                })
            else:
                logger.error("Failed to send API keys exhausted alert", extra={
                    "service": "ImageProcessor",
                    "event_category": "api_exhaustion",
                    "status": "failed"
                })
        
        duration_ms = (time.time() - start_time) * 1000
        logger.error("Image processing failed after all retries", extra={
            "service": "ImageProcessor",
            "event_category": "media_processing",
            "pipeline_stage": "processing",
            "duration_ms": duration_ms,
            "status": "failed"
        })
        return None