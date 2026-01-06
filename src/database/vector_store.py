import uuid
import time
from typing import Dict, Tuple
from qdrant_client import QdrantClient
from qdrant_client.http import models
from qdrant_client.http.exceptions import UnexpectedResponse, ResponseHandlingException
from sentence_transformers import SentenceTransformer
from src.config import Config, logger


class VectorStoreError(Exception):
    """Custom exception for vector store operations."""
    pass


class VectorStore:
    """
    Handles embedding generation and storage in Qdrant for processed posts/jobs.
    Uses all-MiniLM-L6-v2 model for semantic embeddings (384 dimensions).

    Thread-safe for use in both sync (ContentWorker) and async (JobWorker) contexts.
    Designed for low-memory environments (1GB VMs).
    """

    # Class-level constants
    EMBEDDING_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DIM = 384
    MAX_RETRIES = 3
    RETRY_DELAY = 2
    REQUEST_TIMEOUT = 30
    MAX_TEXT_LENGTH = 50000
    SNIPPET_LENGTH = 500

    def __init__(self):
        """
        Initialize Qdrant client and embedding model.
        """
        start_time = time.time()
        try:
            logger.info(
                "VectorStore initialization started",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "pipeline_stage": "startup",
                },
            )

            self.client = QdrantClient(
                url=Config.QDRANT_URL,
                api_key=Config.QDRANT_API_KEY,
                timeout=self.REQUEST_TIMEOUT,
            )
            self.collection_name = "processed_jobs"

            # Load embedding model - this is memory-heavy but manageable on 1GB VM
            logger.info(
                "Embedding model loading started",
                extra={
                    "service": "VectorStore",
                    "event_category": "model_loading",
                    "pipeline_stage": "startup",
                    "model_name": self.EMBEDDING_MODEL_NAME,
                },
            )
            self.embedding_model = SentenceTransformer(self.EMBEDDING_MODEL_NAME)
            logger.info(
                "Embedding model loaded",
                extra={
                    "service": "VectorStore",
                    "event_category": "model_loading",
                    "pipeline_stage": "startup",
                    "model_name": self.EMBEDDING_MODEL_NAME,
                    "estimated_memory_mb": 80,
                },
            )

            self._ensure_collection()

            duration_ms = (time.time() - start_time) * 1000
            logger.info(
                "VectorStore initialization completed",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "pipeline_stage": "startup",
                    "duration_ms": duration_ms,
                    "status": "success",
                },
            )

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception(
                "VectorStore initialization failed",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "pipeline_stage": "startup",
                    "duration_ms": duration_ms,
                    "status": "failed",
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                },
            )
            raise VectorStoreError(f"VectorStore initialization failed: {e}") from e

    def _ensure_collection(self) -> None:
        """
        Create collection if it doesn't exist.
        Race-safe: handles concurrent creation by multiple workers.
        """
        try:
            if self.client.collection_exists(self.collection_name):
                logger.info(
                    "Qdrant collection exists",
                    extra={
                        "service": "VectorStore",
                        "event_category": "initialization",
                        "collection_name": self.collection_name,
                        "status": "exists",
                    },
                )
                return

            # Collection doesn't exist, create it
            logger.info(
                "Creating Qdrant collection",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "collection_name": self.collection_name,
                },
            )
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=models.VectorParams(
                    size=self.EMBEDDING_DIM, distance=models.Distance.COSINE
                ),
            )
            logger.info(
                "Qdrant collection created",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "collection_name": self.collection_name,
                    "vector_dim": self.EMBEDDING_DIM,
                    "distance": "COSINE",
                },
            )

        except UnexpectedResponse as e:
            # Race condition: another worker created it between our check and create
            if "already exists" in str(e).lower():
                logger.info(
                    "Qdrant collection created by another worker",
                    extra={
                        "service": "VectorStore",
                        "event_category": "initialization",
                        "collection_name": self.collection_name,
                        "status": "created_by_other",
                    },
                )
                return
            # Other Qdrant API errors
            logger.exception(
                "Qdrant UnexpectedResponse during collection ensure",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "collection_name": self.collection_name,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                },
            )
            raise VectorStoreError(f"Qdrant API error: {e}") from e
        except Exception as e:
            logger.exception(
                "Failed to ensure Qdrant collection exists",
                extra={
                    "service": "VectorStore",
                    "event_category": "initialization",
                    "collection_name": self.collection_name,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                },
            )
            raise VectorStoreError(f"Collection setup failed: {e}") from e

    def _truncate_text(self, text: str) -> str:
        """
        Truncate text to prevent memory issues during embedding generation.
        Takes from beginning where key information usually resides.
        """
        if len(text) <= self.MAX_TEXT_LENGTH:
            return text

        truncated = text[: self.MAX_TEXT_LENGTH]
        logger.warning(
            "Text truncated",
            extra={
                "service": "VectorStore",
                "event_category": "processing",
                "original_length": len(text),
                "max_length": self.MAX_TEXT_LENGTH,
                "discarded_chars": len(text) - self.MAX_TEXT_LENGTH,
            },
        )
        return truncated

    def _generate_embedding(self, text: str) -> Tuple[list, int]:
        """
        Generate embedding vector from text using SentenceTransformer.
        This is a CPU-intensive, blocking operation.
        """
        start_time = time.time()
        try:
            # Truncate if necessary to prevent OOM
            processed_text = self._truncate_text(text)

            # Generate embedding (CPU-bound, blocking)
            vector = self.embedding_model.encode(processed_text).tolist()

            # Validate dimension matches expected
            if len(vector) != self.EMBEDDING_DIM:
                raise VectorStoreError(
                    f"Dimension mismatch: expected {self.EMBEDDING_DIM}, got {len(vector)}"
                )

            duration_ms = (time.time() - start_time) * 1000
            logger.debug(
                "Embedding generated",
                extra={
                    "service": "VectorStore",
                    "event_category": "processing",
                    "vector_dim": len(vector),
                    "input_length": len(text),
                    "processed_length": len(processed_text),
                    "duration_ms": duration_ms,
                },
            )
            return vector, len(vector)

        except VectorStoreError:
            raise  # Re-raise our own errors
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception(
                "Embedding generation failed",
                extra={
                    "service": "VectorStore",
                    "event_category": "processing",
                    "duration_ms": duration_ms,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                },
            )
            raise VectorStoreError(f"Failed to generate embedding: {e}") from e

    def _is_retryable_error(self, error: Exception) -> bool:
        """
        Determine if an error is retryable (network/rate-limit issues).
        """
        error_str = str(error).lower()

        # Network-related errors
        if isinstance(error, (ConnectionError, TimeoutError)):
            return True

        # Qdrant-specific network errors
        if isinstance(error, ResponseHandlingException):
            return True

        # Rate limit errors
        if "rate limit" in error_str or "429" in error_str:
            return True

        # Timeout errors
        if "timeout" in error_str or "timed out" in error_str:
            return True

        # Connection errors
        if "connection" in error_str or "network" in error_str:
            return True

        # Service unavailable
        if "503" in error_str or "unavailable" in error_str:
            return True

        # Default: don't retry
        return False

    def _upsert_with_retry(self, point_id: str, vector: list, payload: dict) -> None:
        """
        Upsert point to Qdrant with retry logic for network/rate-limit errors.

        Only retries on network errors or rate limits, not on validation errors.

        Args:
            point_id: Unique point ID
            vector: Embedding vector
            payload: Metadata payload

        Raises:
            VectorStoreError: If all retry attempts fail or non-retryable error occurs
        """
        last_error = None

        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                self.client.upsert(
                    collection_name=self.collection_name,
                    points=[
                        models.PointStruct(id=point_id, vector=vector, payload=payload)
                    ],
                )
                # Success!
                if attempt > 1:
                    logger.info(
                        "Upsert succeeded on retry",
                        extra={
                            "service": "VectorStore",
                            "event_category": "vector_storage",
                            "point_id": point_id,
                            "attempt": attempt,
                            "max_retries": self.MAX_RETRIES,
                            "status": "success",
                        },
                    )
                return

            except Exception as e:
                last_error = e

                # Check if this error is retryable
                if not self._is_retryable_error(e):
                    logger.exception(
                        "Non-retryable error during upsert",
                        extra={
                            "service": "VectorStore",
                            "event_category": "vector_storage",
                            "point_id": point_id,
                            "error_type": type(e).__name__,
                            "error_details": str(e),
                        },
                    )
                    raise VectorStoreError(
                        f"Upsert failed with non-retryable error: {e}"
                    ) from e

                # It's retryable - should we retry?
                if attempt < self.MAX_RETRIES:
                    wait_time = self.RETRY_DELAY * attempt  # Exponential backoff
                    logger.warning(
                        "Upsert attempt failed (retryable)",
                        extra={
                            "service": "VectorStore",
                            "event_category": "vector_storage",
                            "point_id": point_id,
                            "attempt": attempt,
                            "max_retries": self.MAX_RETRIES,
                            "error_type": type(e).__name__,
                            "wait_time_s": wait_time,
                        },
                    )
                    time.sleep(wait_time)
                else:
                    logger.exception(
                        "Upsert failed after max retries",
                        extra={
                            "service": "VectorStore",
                            "event_category": "vector_storage",
                            "point_id": point_id,
                            "attempt": attempt,
                            "max_retries": self.MAX_RETRIES,
                            "error_type": type(e).__name__,
                            "error_details": str(e),
                            "status": "failed",
                        },
                    )

        # All retries exhausted
        raise VectorStoreError(
            f"Upsert failed after {self.MAX_RETRIES} retries: {last_error}"
        ) from last_error

    def store_processed_data(self, post_id: str, text: str, metadata: Dict) -> bool:
        """
        Generate embedding and store in Qdrant.

        This is a SYNCHRONOUS, CPU-bound operation. When called from async contexts,
        wrap with: await asyncio.to_thread(store_processed_data, ...)

        Args:
            post_id: Unique identifier (job ID, post ID, etc.)
            text: Full text content to embed
            metadata: Additional metadata for filtering (must be JSON-serializable)

        Returns:
            True if successful

        Raises:
            VectorStoreError: If storage fails (network errors, validation, etc.)

        Note:
            - Full text is NOT stored in Qdrant payload (saved in MongoDB instead)
            - Only a small snippet is kept for debugging purposes
            - Use the main database as the source of truth for full content
        """
        start_time = time.time()
        try:
            # Generate stable UUID from post_id
            point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, post_id))

            # Step 1: Generate embedding (CPU-intensive)
            vector, vector_dim = self._generate_embedding(text)

            # Step 2: Prepare payload
            # Store only snippet + metadata, NOT full text
            text_snippet = text[: self.SNIPPET_LENGTH]
            if len(text) > self.SNIPPET_LENGTH:
                text_snippet += "..."

            payload = {
                "post_id": post_id,
                "text_snippet": text_snippet,  # Small snippet for debugging only
                "text_length": len(text),  # Track original length
                "vector_dim": vector_dim,  # For validation
                **metadata,  # User-provided metadata (platform, url, etc.)
            }

            # Validate payload is JSON-serializable (catches common mistakes)
            import json

            try:
                json.dumps(payload)
            except (TypeError, ValueError) as e:
                raise VectorStoreError(f"Metadata is not JSON-serializable: {e}") from e

            # Step 3: Store with retry logic (network/rate-limit errors only)
            self._upsert_with_retry(point_id, vector, payload)

            duration_ms = (time.time() - start_time) * 1000
            logger.info(
                "Embedding stored",
                extra={
                    "service": "VectorStore",
                    "event_category": "vector_storage",
                    "pipeline_stage": "storage",
                    "post_id": post_id,
                    "point_id": point_id,
                    "vector_dim": vector_dim,
                    "text_length": len(text),
                    "snippet_length": len(text_snippet),
                    "duration_ms": duration_ms,
                    "status": "success",
                },
            )
            return True

        except VectorStoreError:
            # Re-raise our custom errors (already logged)
            raise
        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception(
                "Unexpected error storing embedding",
                extra={
                    "service": "VectorStore",
                    "event_category": "vector_storage",
                    "pipeline_stage": "storage",
                    "post_id": post_id,
                    "duration_ms": duration_ms,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                    "status": "failed",
                },
            )
            raise VectorStoreError(f"Unexpected storage error: {e}") from e

    def close(self) -> None:
        """
        Clean up resources.
        """
        logger.info(
            "VectorStore closing",
            extra={
                "service": "VectorStore",
                "event_category": "lifecycle",
                "pipeline_stage": "shutdown",
            },
        )
        logger.info(
            "VectorStore closed",
            extra={
                "service": "VectorStore",
                "event_category": "lifecycle",
                "pipeline_stage": "shutdown",
                "status": "closed",
            },
        )

    def health_check(self) -> bool:
        """
        Verify connection to Qdrant and collection status.
        Useful for startup checks in schedulers.

        Returns:
            True if healthy, False otherwise
        """
        start_time = time.time()
        try:
            # Check connection by listing collections
            collections = self.client.get_collections()

            # Verify our collection exists
            collection_names = [c.name for c in collections.collections]
            if self.collection_name not in collection_names:
                duration_ms = (time.time() - start_time) * 1000
                logger.error(
                    "Health check failed: collection missing",
                    extra={
                        "service": "VectorStore",
                        "event_category": "health_check",
                        "collection_name": self.collection_name,
                        "duration_ms": duration_ms,
                        "status": "failed",
                    },
                )
                return False

            # Get collection info
            info = self.client.get_collection(self.collection_name)
            duration_ms = (time.time() - start_time) * 1000
            logger.info(
                "Health check passed",
                extra={
                    "service": "VectorStore",
                    "event_category": "health_check",
                    "collection_name": self.collection_name,
                    "points_count": getattr(info, "points_count", None),
                    "duration_ms": duration_ms,
                    "status": "healthy",
                },
            )
            return True

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            logger.exception(
                "Health check failed",
                extra={
                    "service": "VectorStore",
                    "event_category": "health_check",
                    "collection_name": self.collection_name,
                    "duration_ms": duration_ms,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                    "status": "failed",
                },
            )
            return False
