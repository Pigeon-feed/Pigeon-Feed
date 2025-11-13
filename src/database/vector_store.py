from qdrant_client import QdrantClient
from qdrant_client.http import models
from sentence_transformers import SentenceTransformer
from src.config import Config
from src.config import logger

class VectorStore:
    """
    Handles embedding generation and storage in Qdrant for processed posts.
    Uses all-MiniLM-L6-v2 model for semantic embeddings (384 dimensions).
    """

    def __init__(self):
        self.client = QdrantClient(
            url=Config.QDRANT_URL,
            api_key=Config.QDRANT_API_KEY,
        )
        self.collection_name = "processed_jobs"
        
        # --- MODIFIED FOR 1GB VM ---
        self.embedding_model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        self.embedding_dim = 384
        # ---------------------------

        self._ensure_collection()
        logger.info("✅ Qdrant vector store initialized with all-MiniLM-L6-v2 embeddings.")

    def _ensure_collection(self):
        """Create collection if it doesn't exist."""
        if self.client.collection_exists(self.collection_name):
            logger.info(f"🧱 Qdrant collection '{self.collection_name}' already exists.")
            return

        self.client.recreate_collection( # Use recreate_collection to be safe
            collection_name=self.collection_name,
            vectors_config=models.VectorParams(
                size=self.embedding_dim,
                distance=models.Distance.COSINE
            )
        )
        logger.info(f"🧱 Created Qdrant collection '{self.collection_name}' with {self.embedding_dim}-dim vectors.")

    def store_processed_data(self, post_id: str, text: str, metadata: dict):
        """
        Generate embedding and store in Qdrant.
        This is a SYNCHRONOUS, CPU-bound operation.
        """
        try:
            # This 'encode' call is blocking
            vector = self.embedding_model.encode(text).tolist()
            
            # This 'upsert' call is I/O blocking
            self.client.upsert(
                collection_name=self.collection_name,
                points=[
                    models.PointStruct(
                        id=post_id,
                        vector=vector,
                        # Flatten the payload for easier filtering
                        payload={
                            "post_id": post_id,
                            "text": text, # Storing the embedded text is optional but good for debug
                            **metadata,  
                        }
                    )
                ]
            )
            logger.info(f"📥 Stored embedding for post {post_id} in Qdrant.")
        except Exception as e:
            logger.error(f"Failed to store embedding for {post_id}: {e}", exc_info=True)