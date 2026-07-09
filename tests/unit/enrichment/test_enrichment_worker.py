"""EnrichmentWorker decouples delivery: it reuses JobWorkerService's enrichment but
never pushes to the bot."""
import asyncio
from unittest.mock import MagicMock

from src.jobs.enrichment.worker import EnrichmentWorker
from src.services.job_worker import JobWorkerService


def test_overrides_the_push():
    assert EnrichmentWorker.send_job_alert_to_bot is not JobWorkerService.send_job_alert_to_bot


def test_push_is_a_noop():
    fake_self = MagicMock()   # avoid the heavy JobWorkerService.__init__
    result = asyncio.run(EnrichmentWorker.send_job_alert_to_bot(fake_self, {"id": "x"}, job_id="x"))
    assert result is None
    fake_self.session.post.assert_not_called()


def test_reuses_enrichment_pipeline():
    # inherits the real processing/cycle logic from JobWorkerService (not re-implemented)
    assert EnrichmentWorker.process_one_job is JobWorkerService.process_one_job
    assert EnrichmentWorker.run_continuous_cycle is JobWorkerService.run_continuous_cycle
