import pytest
import json
from unittest.mock import AsyncMock, patch

# 1. Import the Extractor class
from src.extractors.ai_job_extraction import Extractor

@pytest.mark.e2e
@pytest.mark.asyncio
async def test_job_extraction_e2e_dry_run():
    # 2. Instantiate the extractor inside (or just outside) the test
    extractor = Extractor()

    fake_ai_response = {
        "company_name": "Acme Corp",
        "location": "Remote",
        "job_type": "Full-time",
        "experience_required": "3+ years",
        "salary_range": "$100k - $120k",
        "tech_stack_must_have": ["Python", "AWS"],
        "tech_stack_good_to_have": ["Docker"],
        "job_summary": "Backend engineering role"
    }

    # Mocking Setup
    groq_completion = AsyncMock()
    groq_completion.choices = [
        AsyncMock(message=AsyncMock(content=json.dumps(fake_ai_response)))
    ]
    
    mock_groq_client = AsyncMock()
    mock_groq_client.chat.completions.create.return_value = groq_completion

    mock_key_state = AsyncMock()
    mock_key_state.client = mock_groq_client
    mock_key_state.key_mask = "TEST_KEY"
    mock_key_state.is_available = True

    # 3. Use the patch context manager
    with patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=mock_key_state
    ), patch(
        "src.extractors.ai_job_extraction.groq_pool.key_states",
        [mock_key_state]
    ), patch(
        "src.extractors.ai_job_extraction.BotApiClient.send_api_critical_alert"
    ) as alert_mock:

        # 4. CALL THE METHOD FROM THE INSTANCE
        result = await extractor.extract_details_with_ai(
            filtered_text="Senior Backend Engineer with Python and AWS",
            job_id="e2e-test-001"
        )

    # Assertions
    assert result is not None
    assert isinstance(result, dict)
    assert result["company_name"] == "Acme Corp"
    alert_mock.assert_not_called()