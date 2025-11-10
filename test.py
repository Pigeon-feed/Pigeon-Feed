# from src.summarizers.digester import DigesterService

# digest = DigesterService()
# digest.run_daily_digest()

from utils.extract_alerts_from_html import extract_and_store_alerts_from_html
extract_and_store_alerts_from_html("temp_files/alerts.html")