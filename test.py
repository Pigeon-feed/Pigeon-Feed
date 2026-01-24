import asyncio
# import sys
# from src.services.job_worker import JobWorkerService
# from src.services.job_discoverer import JobDiscovererService
# from src.config import logger

# # # --- Add this import for direct DB access ---
# from src.database.db import Database
# from src.database.schemas import JobSchema

# job_discoverer = JobDiscovererService()
# async def main():
#     # async with JobWorkerService() as worker:
#     #         await worker.run_batch_once(batch_run_id="test 001")
#     await job_discoverer.run_once(batch_run_id="test 001")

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


# from src.fetchers.jobs_urls import clean_job_title
# cleaned_title = clean_job_title("4AT CONSULTING hiring <b>DevOps Engineer</b> (6+ Years) in Hyderabad, Telangana, <b>India</b>")
# print(f"Cleaned Job Title: {cleaned_title}")


# from google import genai

# # The client gets the API key from the environment variable `GEMINI_API_KEY`.
# client = genai.Client(api_key="AIzaSyBp6UJOLkdG0MqAYNHIV43I6p4MoENzum4")

# response = client.models.generate_content(
#     model="gemini-flash-latest", contents="Explain how AI works in a few words"
# )
# print(response.text)


# List available models
# print("Available Models:")
# for model in client.models.list():
#     print(f"Name: {model.name}\nDescription: {model.description}\n")


"""
Available Models:
Name: models/embedding-gecko-001
Description: Obtain a distributed representation of a text.

Name: models/gemini-2.5-flash
Description: Stable version of Gemini 2.5 Flash, our mid-size multimodal model that supports up to 1 million tokens, released in June of 2025.

Name: models/gemini-2.5-pro
Description: Stable release (June 17th, 2025) of Gemini 2.5 Pro

Name: models/gemini-2.0-flash-exp
Description: Gemini 2.0 Flash Experimental

Name: models/gemini-2.0-flash
Description: Gemini 2.0 Flash

Name: models/gemini-2.0-flash-001
Description: Stable version of Gemini 2.0 Flash, our fast and versatile multimodal model for scaling across diverse tasks, released in January of 2025.

Name: models/gemini-2.0-flash-exp-image-generation
Description: Gemini 2.0 Flash (Image Generation) Experimental

Name: models/gemini-2.0-flash-lite-001
Description: Stable version of Gemini 2.0 Flash-Lite

Name: models/gemini-2.0-flash-lite
Description: Gemini 2.0 Flash-Lite

Name: models/gemini-2.0-flash-lite-preview-02-05
Description: Preview release (February 5th, 2025) of Gemini 2.0 Flash-Lite

Name: models/gemini-2.0-flash-lite-preview
Description: Preview release (February 5th, 2025) of Gemini 2.0 Flash-Lite

Name: models/gemini-exp-1206
Description: Experimental release (March 25th, 2025) of Gemini 2.5 Pro

Name: models/gemini-2.5-flash-preview-tts
Description: Gemini 2.5 Flash Preview TTS

Name: models/gemini-2.5-pro-preview-tts
Description: Gemini 2.5 Pro Preview TTS

Name: models/gemma-3-1b-it
Description: None

Name: models/gemma-3-4b-it
Description: None

Name: models/gemma-3-12b-it
Description: None

Name: models/gemma-3-27b-it
Description: None

Name: models/gemma-3n-e4b-it
Description: None

Name: models/gemma-3n-e2b-it
Description: None

Name: models/gemini-flash-latest
Description: Latest release of Gemini Flash

Name: models/gemini-flash-lite-latest
Description: Latest release of Gemini Flash-Lite

Name: models/gemini-pro-latest
Description: Latest release of Gemini Pro

Name: models/gemini-2.5-flash-lite
Description: Stable version of Gemini 2.5 Flash-Lite, released in July of 2025

Name: models/gemini-2.5-flash-image
Description: Gemini 2.5 Flash Preview Image

Name: models/gemini-2.5-flash-preview-09-2025
Description: Gemini 2.5 Flash Preview Sep 2025

Name: models/gemini-2.5-flash-lite-preview-09-2025
Description: Preview release (Septempber 25th, 2025) of Gemini 2.5 Flash-Lite

Name: models/gemini-3-pro-preview
Description: Gemini 3 Pro Preview

Name: models/gemini-3-flash-preview
Description: Gemini 3 Flash Preview

Name: models/gemini-3-pro-image-preview
Description: Gemini 3 Pro Image Preview

Name: models/nano-banana-pro-preview
Description: Gemini 3 Pro Image Preview

Name: models/gemini-robotics-er-1.5-preview
Description: Gemini Robotics-ER 1.5 Preview

Name: models/gemini-2.5-computer-use-preview-10-2025
Description: Gemini 2.5 Computer Use Preview 10-2025

Name: models/deep-research-pro-preview-12-2025
Description: Preview release (December 12th, 2025) of Deep Research Pro

Name: models/embedding-001
Description: Obtain a distributed representation of a text.

Name: models/text-embedding-004
Description: Obtain a distributed representation of a text.

Name: models/gemini-embedding-exp-03-07
Description: Obtain a distributed representation of a text.

Name: models/gemini-embedding-exp
Description: Obtain a distributed representation of a text.

Name: models/gemini-embedding-001
Description: Obtain a distributed representation of a text.

Name: models/aqa
Description: Model trained to return answers to questions that are grounded in provided sources, along with estimating answerable probability.

Name: models/imagen-4.0-generate-preview-06-06
Description: Vertex served Imagen 4.0 model

Name: models/imagen-4.0-ultra-generate-preview-06-06
Description: Vertex served Imagen 4.0 ultra model

Name: models/imagen-4.0-generate-001
Description: Vertex served Imagen 4.0 model

Name: models/imagen-4.0-ultra-generate-001
Description: Vertex served Imagen 4.0 ultra model

Name: models/imagen-4.0-fast-generate-001
Description: Vertex served Imagen 4.0 Fast model

Name: models/veo-2.0-generate-001
Description: Vertex served Veo 2 model. Access to this model requires billing to be enabled on the associated Google Cloud Platform account. Please visit https://console.cloud.google.com/billing to enable it.

Name: models/veo-3.0-generate-001
Description: Veo 3

Name: models/veo-3.0-fast-generate-001
Description: Veo 3 fast

Name: models/veo-3.1-generate-preview
Description: Veo 3.1

Name: models/veo-3.1-fast-generate-preview
Description: Veo 3.1 fast

Name: models/gemini-2.5-flash-native-audio-latest
Description: Latest release of Gemini 2.5 Flash Native Audio

Name: models/gemini-2.5-flash-native-audio-preview-09-2025
Description: Gemini 2.5 Flash Native Audio Preview 09-2025

Name: models/gemini-2.5-flash-native-audio-preview-12-2025
Description: Gemini 2.5 Flash Native Audio Preview 12-2025
"""