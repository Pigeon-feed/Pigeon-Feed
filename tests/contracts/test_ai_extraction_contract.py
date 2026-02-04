import pytest
import json
from unittest.mock import AsyncMock, patch, MagicMock
from src.extractors.ai_job_extraction import Extractor

# 1. Fixed Schema Keys to match your actual code
EXPECTED_KEYS = {
    "company_name", "location", "job_type", "experience_required",
    "salary_range", "tech_stack_must_have", "tech_stack_good_to_have", "job_summary"
}

@pytest.mark.asyncio
async def test_ai_contract_valid_groq_response():
    extractor = Extractor()

    mock_json_response = {
        "company_name": "Acme Corp",
        "location": "Remote",
        "job_type": "Full-time",
        "experience_required": "3+ years",
        "salary_range": "$120k",
        "tech_stack_must_have": ["Python"],
        "tech_stack_good_to_have": [],
        "job_summary": "Test role"
    }

    # Setup a complete Mock object to prevent 'input_tokens' errors
    mock_completion = MagicMock()
    mock_completion.choices = [MagicMock(message=MagicMock(content=json.dumps(mock_json_response)))]
    # Crucial: Mock usage to avoid the 'input_tokens' crash
    mock_completion.usage = MagicMock(prompt_tokens=10, completion_tokens=5)

    with patch("src.extractors.ai_job_extraction.groq_pool.get_next_client") as mock_get_key:
        fake_key = MagicMock()
        fake_key.is_available = True
        fake_key.key_mask = "***TEST"
        fake_key.client.chat.completions.create = AsyncMock(return_value=mock_completion)
        
        mock_get_key.return_value = fake_key

        result = await extractor.extract_details_with_ai("Test JD", "job-1")

    # 2. Validation
    assert isinstance(result, dict)
    assert set(result.keys()) == EXPECTED_KEYS

@pytest.mark.asyncio
async def test_ai_contract_gemini_fallback_works():
    extractor = Extractor()
    
    # 1. Setup the Gemini Mock Data
    mock_gemini_json = {
        "company_name": "Google",
        "location": "Remote",
        "job_type": "Full-time",
        "experience_required": "None",
        "salary_range": "null",
        "tech_stack_must_have": [],
        "tech_stack_good_to_have": [],
        "job_summary": "Fallback Test"
    }

    # 2. Mock Groq to FAIL with an exception (forces fallback without looping)
    with patch("src.extractors.ai_job_extraction.groq_pool.get_next_client") as mock_get_key:
        fake_key = MagicMock()
        fake_key.is_available = True
        # Force the Groq call to raise an error
        fake_key.client.chat.completions.create = AsyncMock(
            side_effect=Exception("Groq Rate Limit Simulated")
        )
        mock_get_key.return_value = fake_key

        # 3. Mock Gemini to SUCCEED
        with patch("src.extractors.ai_job_extraction.get_gemini_client") as mock_genai:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = AsyncMock(
                return_value=MagicMock(
                    text=json.dumps(mock_gemini_json),
                    usage_metadata=MagicMock(prompt_token_count=10, candidates_token_count=5)
                )
            )
            mock_genai.return_value = mock_client

            # 4. RUN THE TEST
            result = await extractor.extract_details_with_ai("JD text", "job-fallback-test")

    # 5. VERIFY
    assert result is not None
    assert result["company_name"] == "Google"
    assert set(result.keys()) == EXPECTED_KEYS