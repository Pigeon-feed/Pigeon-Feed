import re
from typing import Dict, Any
from src.config import logger


def parse_report(report_text: str):
    """
    Parses a formatted Markdown report string into a structured dictionary and extracts hashtags.
    Args:
        report_text: The string containing the final summary report.
    Returns:
        A tuple: (structured_summary_dict, hashtags_list)
    """
    if not report_text or not report_text.strip():
        return {}, []

    parsed_data = {}
    hashtags = []

    # Split the report into sections using Markdown headers
    parts = re.split(r"###\s*(.+)", report_text)

    for i in range(1, len(parts), 2):
        header = parts[i].strip()
        content = parts[i + 1].strip()
        key = header.lower().replace(" ", "_")

        if header == "Hashtags":
            # Extract hashtags (words starting with #)
            hashtags = re.findall(r"#\w+", content)
            continue

        if header in ["Technical Insights", "Developer Perspective"]:
            # First, extract all bullet lines using regex
            bullets_raw = re.findall(r"^\s*[\*\-]\s+(.+)", content, flags=re.MULTILINE)

            bullets = []
            for item in bullets_raw:
                # Merge multiline bullets into a single line
                cleaned_item = re.sub(r"\n\s+", " ", item.strip())
                bullets.append(cleaned_item)

            # If no bullets were found, fallback to manual splitting
            if not bullets:
                lines = re.split(r"\n\s*[\*\-]\s+", content)
                for idx, line in enumerate(lines):
                    line = line.strip()
                    if not line:
                        continue
                    if idx == 0:
                        line = re.sub(r"^[\*\-]\s+", "", line)
                    line = re.sub(r"\n\s+", " ", line)
                    bullets.append(line.strip())

            parsed_data[key] = bullets

        else:
            parsed_data[key] = content

    logger.debug(
        "Successfully parsed final report into a structured dictionary and hashtags."
    )
    return parsed_data, hashtags
