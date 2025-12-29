import logging
import logging.handlers
from pathlib import Path

LOG_DIR = Path(__file__).parent.parent / 'logs'
LOG_DIR.mkdir(exist_ok=True)
LOG_FORMAT = (
    '%(asctime)s | %(levelname)s | %(name)s | %(process)d | %(threadName)s | %(message)s'
)
DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

# Stream handler for Docker stdout/stderr (all logs)
stream_handler = logging.StreamHandler()
stream_handler.setLevel(logging.INFO)
stream_handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT))

_category_handlers = {}

def get_category_file_handler(category: str):
    """Get or create a file handler for a specific log category."""
    if category not in _category_handlers:
        log_file = LOG_DIR / f"{category}.log"
        handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8', delay=True
        )
        handler.setLevel(logging.WARNING)  # Only WARNING and above to file
        handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT))
        _category_handlers[category] = handler
    return _category_handlers[category]

def setup_logging(categories=None):
    """
    Set up root logger and category loggers.
    :param categories: List of category names (str) to set up file handlers for.
    """
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()
    root_logger.addHandler(stream_handler)

    if categories:
        for cat in categories:
            logger = logging.getLogger(cat)
            logger.setLevel(logging.INFO)
            logger.handlers.clear()
            logger.addHandler(stream_handler)
            logger.addHandler(get_category_file_handler(cat))

def get_category_logger(category: str):
    """Get a logger for a specific category (e.g., 'jira', 'api')."""
    logger = logging.getLogger(category)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in logger.handlers):
        logger.addHandler(get_category_file_handler(category))
    if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
        logger.addHandler(stream_handler)
    logger.setLevel(logging.INFO)
    return logger

# Example usage:
# from src.logging_config import setup_logging, get_category_logger
# setup_logging(categories=["jira", "api"])
# jira_logger = get_category_logger("jira")
# api_logger = get_category_logger("api")
# jira_logger.error("Jira error occurred!")
# api_logger.warning("API warning!")
# api_logger.info("API info log (not in file)")
