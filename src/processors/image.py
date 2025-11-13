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
            logger.info("Image processor initialized with Gemini 2.0 flash-lite.")
        else:
            logger.error("Image processor received no Gemini model!")

    async def process(self, image_paths: List[str]) -> Optional[str]:
        """
        Analyzes all images in a provided list and returns a single summary.

        Args:
            image_paths: A list of absolute string paths to the image files.

        Returns:
            A string containing the generated summary, or None if an error occurs.
        """
        if not self.model:
            logger.error("Gemini model is not initialized. Cannot process images.")
            return None
        
        backoff_delay_seconds = 20

        # The list of paths is now the argument
        if not image_paths:
            logger.warning("No image paths provided to process.")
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
                logger.warning(f"Could not process image {path}: {e}")
                continue

        if not image_objects:
            logger.warning(f"Could not read any of the {len(image_paths)} image files.")
            return "Could not read any of the image files."

        prompt_parts.extend(image_objects)

        max_retries = len(Config.GEMINI_API_KEYS)
        keys_are_available = max_retries > 0

        for attempt in range(max_retries):
            try:
                logger.info(
                    f"Making API call to Gemini with {len(image_objects)} images (Attempt {attempt + 1}/{max_retries})..."
                )
                response = self.model.generate_content(prompt_parts)
                return response.text.strip()

            except exceptions.ResourceExhausted as e:
                logger.warning(f"API key rate limit hit (429). Switching keys. Error: {e}")
                logger.info(f"Backing off for {backoff_delay_seconds} seconds before retrying...")
                time.sleep(backoff_delay_seconds)
                backoff_delay_seconds *= 2

                if not Config.switch_to_next_api_key():
                    logger.critical("ALL API KEYS ARE EXHAUSTED for ImageProcessor.")
                    keys_are_available = False
                    break
                
                # Re-configure the model with the new key
                self._configure_model()
                if not self.model:
                    logger.error("Failed to reconfigure model with new key. Aborting.")
                    break

            except Exception as e:
                logger.error(f"Image post summary generation failed with an unexpected error: {e}", exc_info=True)
                break
        
        if not keys_are_available:
            logger.info("Triggering 'all API keys exhausted' alert for ImageProcessor...")
            api_client = BotApiClient()
            if api_client.send_all_api_keys_exhausted_alert():
                logger.info("✅ 'All keys exhausted' alert sent successfully.")
            else:
                logger.error("❌ Failed to send 'all keys exhausted' alert.")
        
        logger.error("Image post summary failed after all retries.")
        return None