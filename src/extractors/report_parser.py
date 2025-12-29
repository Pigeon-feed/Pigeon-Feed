# report_parser.py
import re
from typing import Dict, Any, Tuple, List
from src.logging_config import get_category_logger

# Use a category logger for report logs
logger = get_category_logger("report")

def parse_report(report_text: str) -> Tuple[Dict[str, Any], List[str]]:
    """
    Parses a formatted Markdown report string into a structured dictionary and extracts hashtags.
    This version is robust to multi-line bullets and inline Markdown.

    Args:
        report_text: The string containing the final summary report.

    Returns:
        A tuple: (structured_summary_dict, hashtags_list)
    """
    if not report_text or not report_text.strip():
        return {}, []

    parsed_data: Dict[str, Any] = {}
    hashtags: List[str] = []

    sections = re.split(r'###\s+', report_text.strip())

    for section in sections:
        if not section.strip():
            continue

        # Split each section into its title and content
        parts = section.split('\n', 1)
        header = parts[0].strip()
        content = parts[1].strip() if len(parts) > 1 else ""
        key = header.lower().replace(" ", "_")

        if key == "hashtags":
            # Extract all words starting with #
            hashtags = re.findall(r"#\w+", content)
        elif key in ["technical_insights", "developer_perspective"]:
            bullets = re.split(r'\n\s*[\*\-]\s*', content)
            cleaned_bullets = [item.strip() for item in bullets if item.strip()]
            parsed_data[key] = cleaned_bullets
        else:
            parsed_data[key] = content

    logger.info("Successfully parsed final report into a structured dictionary and hashtags.")
    return parsed_data, hashtags