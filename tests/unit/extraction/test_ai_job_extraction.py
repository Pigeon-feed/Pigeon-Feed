import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.extractors.ai_job_extraction import (
    Extractor,
    parse_duration_string,
)

# ==============================
# GLOBAL SAFETY FIXTURES
# ==============================

@pytest.fixture(autouse=True)
def test_environment_safety(mocker):
    """
    Keep tests deterministic:
    - No sleep delays
    - No infinite Groq loops
    """
    mocker.patch("asyncio.sleep", new=AsyncMock())

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.key_states",
        []
    )


# ==============================
# UNIT TESTS: Helper Functions
# ==============================

@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("5s", 5.0),
        ("2m", 120.0),
        ("1h", 3600.0),
        ("1m30s", 90.0),
        ("", 0.0),
        (None, 0.0),
        ("invalid", 0.0),
    ],
)
def test_parse_duration_string(input_str, expected):
    assert parse_duration_string(input_str) == expected


# ==============================
# FIXTURES
# ==============================

@pytest.fixture
def extractor():
    return Extractor()


@pytest.fixture
def mock_groq_success_response():
    message = MagicMock()
    message.content = '{"company_name": "OpenAI", "job_title": "Engineer"}'

    choice = MagicMock()
    choice.message = message

    response = MagicMock()
    response.choices = [choice]

    return response


@pytest.fixture
def mock_gemini_success_response():
    response = MagicMock()
    response.text = '{"company_name": "Google", "job_title": "Developer"}'
    return response


# ==============================
# AI EXTRACTION FLOW TESTS
# ==============================

@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_extract_success_with_groq(
    extractor,
    mocker,
    mock_groq_success_response,
):
    """
    Groq works → returns parsed JSON → Gemini NOT used
    """

    mock_key_state = MagicMock()
    mock_key_state.is_available = True
    mock_key_state.key_mask = "***1234"
    mock_key_state.client.chat.completions.create = AsyncMock(
        return_value=mock_groq_success_response
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=mock_key_state,
    )

    gemini_mock = mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client"
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD TEXT",
        job_id="job-001",
    )

    assert result is not None
    assert result["company_name"] == "OpenAI"
    assert result["job_title"] == "Engineer"
    gemini_mock.assert_not_called()


@pytest.mark.asyncio
async def test_groq_rate_limit_fallbacks_to_gemini(
    extractor,
    mocker,
    mock_gemini_success_response,
):
    """
    Groq rate limit → Gemini succeeds
    """

    mock_key_state = MagicMock()
    mock_key_state.is_available = True
    mock_key_state.key_mask = "***9999"
    mock_key_state.client.chat.completions.create = AsyncMock(
        side_effect=Exception("Rate limit exceeded")
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=mock_key_state,
    )

    mock_gemini_client = MagicMock()
    mock_gemini_client.aio.models.generate_content = AsyncMock(
        return_value=mock_gemini_success_response
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client",
        return_value=mock_gemini_client,
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD",
        job_id="job-002",
    )

    assert result is not None
    assert result["company_name"] == "Google"
    assert result["job_title"] == "Developer"


@pytest.mark.asyncio
async def test_groq_unavailable_directly_uses_gemini(
    extractor,
    mocker,
    mock_gemini_success_response,
):
    """
    No Groq key available → Gemini used immediately
    """

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=None,
    )

    mock_gemini_client = MagicMock()
    mock_gemini_client.aio.models.generate_content = AsyncMock(
        return_value=mock_gemini_success_response
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client",
        return_value=mock_gemini_client,
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD",
        job_id="job-003",
    )

    assert result is not None
    assert result["company_name"] == "Google"


@pytest.mark.asyncio
async def test_all_ai_providers_fail_sends_alert(
    extractor,
    mocker,
):
    """
    Groq fails + Gemini fails → critical alert sent
    """

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=None,
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client",
        return_value=None,
    )

    mock_bot = mocker.patch(
        "src.extractors.ai_job_extraction.BotApiClient"
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD",
        job_id="job-004",
    )

    assert result is None
    mock_bot.return_value.send_api_critical_alert.assert_called_once()


@pytest.mark.asyncio
async def test_invalid_json_from_ai_is_handled_gracefully(
    extractor,
    mocker,
):
    """
    AI returns invalid JSON → handled gracefully
    """

    message = MagicMock()
    message.content = "NOT JSON"

    choice = MagicMock()
    choice.message = message

    response = MagicMock()
    response.choices = [choice]

    mock_key_state = MagicMock()
    mock_key_state.is_available = True
    mock_key_state.client.chat.completions.create = AsyncMock(
        return_value=response
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=mock_key_state,
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client",
        return_value=None,
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD",
        job_id="job-005",
    )

    assert result is None
    
@pytest.mark.asyncio
@pytest.mark.timeout(5)
async def test_extract_success_with_groq(
    extractor,
    mocker,
    mock_groq_success_response,
):
    """
    Groq works → returns parsed JSON → Gemini NOT used
    """

    # 🔑 Re-enable Groq loop ONLY for this test
    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.key_states",
        [MagicMock()]
    )

    mock_key_state = MagicMock()
    mock_key_state.is_available = True
    mock_key_state.key_mask = "***1234"
    mock_key_state.client.chat.completions.create = AsyncMock(
        return_value=mock_groq_success_response
    )

    mocker.patch(
        "src.extractors.ai_job_extraction.groq_pool.get_next_client",
        return_value=mock_key_state,
    )

    gemini_mock = mocker.patch(
        "src.extractors.ai_job_extraction.get_gemini_client"
    )

    result = await extractor.extract_details_with_ai(
        filtered_text="JD TEXT",
        job_id="job-001",
    )

    assert result is not None
    assert result["company_name"] == "OpenAI"
    assert result["job_title"] == "Engineer"
    gemini_mock.assert_not_called()


@pytest.mark.asyncio
async def test_ai_extraction_triggers_critical_alert_on_total_failure():
    extractor = Extractor()
    job_id = "panic-test-123"

    # 1. Mock Groq to return 0 keys (Key Exhaustion)
    with patch("src.extractors.ai_job_extraction.groq_pool.get_next_client", return_value=None):
        
        # 2. Mock Gemini to raise an exception (Provider Down)
        with patch("src.extractors.ai_job_extraction.get_gemini_client", side_effect=Exception("Gemini Offline")):
            
            # 3. Mock the BotApiClient to track if the alert was sent
            with patch("src.extractors.ai_job_extraction.BotApiClient") as mock_bot_class:
                mock_bot_instance = mock_bot_class.return_value
                
                # 4. Execute the extraction
                result = await extractor.extract_details_with_ai("Sample JD", job_id)

    # --- VERIFICATIONS ---
    # Result must be None as both providers failed
    assert result is None
    
    # Verify the Alert was triggered exactly once
    mock_bot_instance.send_api_critical_alert.assert_called_once()
    
    # Verify the alert contains the correct title
    args, kwargs = mock_bot_instance.send_api_critical_alert.call_args
    assert kwargs['title'] == "ALL AI KEYS EXHAUSTED"
