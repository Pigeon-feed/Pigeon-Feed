"""RSS enrichment worker.

Consumes pending jobs (produced by the RSS discoverer), runs the existing
Jina-fetch -> Groq-extract -> embedding pipeline, and marks them `processed`.

It does NOT push to the bot -- delivery is the SEPARATE delivery worker (Stage G)
that polls processed + undelivered jobs. This is the existing JobWorkerService with
the bot push neutralized (a one-method subclass override), so every bit of the
enrichment logic -- rate limiting, closed-application check, Groq extraction, vector
embedding, failed-job retry -- is reused verbatim.

Embeddings stay RSS-only in Phase 1 (structured sources land `processed` directly and
aren't enriched/embedded); extending embeddings to all sources is Phase 2.
"""
from typing import Any, Dict, Optional

from src.enrichment.service import JobWorkerService


class EnrichmentWorker(JobWorkerService):
    """JobWorkerService, minus the bot push (delivery is decoupled) and minus Qdrant
    (every job is embedded locally into Mongo as BinData)."""

    # Skip the Qdrant/sentence-transformers VectorStore entirely (saves RAM on the 1GB box).
    # An RSS row gets its Mongo BinData vector from JobWorkerService._inline_embedding, in the
    # same update that flips it to `processed` -- the moment its text is final. There is no
    # embedding sweep behind that (removed 2026-08-10), so that write is the only chance.
    USE_VECTOR_STORE = False

    async def send_job_alert_to_bot(self, alert_payload: Dict[str, Any],
                                    job_id: Optional[str] = None) -> None:
        # No-op: enrichment only marks jobs processed (delivered stays False);
        # the delivery worker is the single component that pushes to the bot.
        return None

    async def _store_job_embedding(self, job_id: str, text: str, metadata: dict) -> bool:
        # Qdrant retired. The vector is written by JobWorkerService._inline_embedding, in the
        # same update that flips the row to `processed`. No-op here so enrichment never touches
        # Qdrant; True because there is nothing for the caller to recover from.
        return True
