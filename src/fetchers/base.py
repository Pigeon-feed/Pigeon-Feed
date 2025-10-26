from abc import ABC, abstractmethod
import os
from typing import Dict
from src.database.schemas import ContentItemSchema

class BaseDownloader(ABC):
    @abstractmethod
    def download(self, job: ContentItemSchema) -> Dict[str, str]:
        """Download content from URL, return local file path."""
        pass

    def _cleanup(self, path: str):
        if os.path.exists(path):
            os.remove(path)