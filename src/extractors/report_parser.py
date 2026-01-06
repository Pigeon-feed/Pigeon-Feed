# report_parser.py
import re
import time
from typing import Dict, Any, Tuple, List
from src.config import logger

def parse_report(report_text: str) -> Tuple[Dict[str, Any], List[str]]:
    """
    Parses a formatted Markdown report string into a structured dictionary and extracts hashtags.
    This version is robust to multi-line bullets and inline Markdown.

    Args:
        report_text: The string containing the final summary report.

    Returns:
        A tuple: (structured_summary_dict, hashtags_list)
    """
    start_time = time.time()
    
    if not report_text or not report_text.strip():
        logger.warning("Empty report text provided", extra={
            "service": "ReportParser",
            "event_category": "parsing",
            "pipeline_stage": "extraction"
        })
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

    duration_ms = (time.time() - start_time) * 1000
    logger.info("Report parsed successfully", extra={
        "service": "ReportParser",
        "section_count": len(sections),
        "hashtag_count": len(hashtags),
        "event_category": "parsing",
        "pipeline_stage": "extraction",
        "duration_ms": duration_ms,
        "status": "success"
    })
    return parsed_data, hashtags