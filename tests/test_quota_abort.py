import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["GOOGLE_GEMINI_API"] = "test-dummy-key"
os.environ["TAVILY_API_KEY"] = "test-dummy-tavily-key"
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/postgres")

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from google.genai.errors import ClientError, ServerError
from langchain_google_genai.chat_models import GoogleRateLimitError
from tenacity import wait_none

from core.agents import researcher, structurer, workflow
from core.agents.errors import ModelUnavailable, QuotaExhausted


def _make_client_error(code: int, message: str, status: str) -> ClientError:
    return ClientError(
        code,
        {"error": {"code": code, "message": message, "status": status}},
    )


def _make_server_error(code: int, message: str, status: str) -> ServerError:
    return ServerError(
        code,
        {"error": {"code": code, "message": message, "status": status}},
    )


def _reset_structurer_fallback() -> None:
    structurer._fallback_structured_llm = None
    structurer._fallback_model_built = None


def test_researcher_429_raises_quota_exhausted_without_retry() -> None:
    err_429 = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", side_effect=err_429) as mock_gen,
    ):
        try:
            researcher.research_scholarship("Test Scholarship")
        except QuotaExhausted as exc:
            assert "429" in str(exc)
            assert exc.__cause__ is err_429
        else:
            raise AssertionError("Expected QuotaExhausted to be raised")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 2  # 1 primary + 1 fallback


def test_researcher_non_429_client_error_not_retried() -> None:
    err_400 = _make_client_error(400, "Invalid argument", "INVALID_ARGUMENT")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", side_effect=err_400) as mock_gen,
    ):
        try:
            researcher.research_scholarship("Test Scholarship")
        except ClientError as exc:
            assert exc is err_400
        else:
            raise AssertionError("Expected ClientError to be re-raised unchanged")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 1


def test_researcher_503_retries_three_times() -> None:
    err_503 = _make_server_error(503, "Service unavailable", "UNAVAILABLE")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", side_effect=err_503) as mock_gen,
    ):
        try:
            researcher.research_scholarship("Test Scholarship")
        except ModelUnavailable as exc:
            assert exc.__cause__ is err_503
        else:
            raise AssertionError("Expected ModelUnavailable after retries and fallback exhausted")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 4  # 3 primary attempts + 1 fallback


def test_structurer_max_retries_is_one() -> None:
    assert structurer.llm.max_retries == 1


def test_structurer_rate_limit_error_raises_quota_exhausted() -> None:
    _reset_structurer_fallback()
    err = GoogleRateLimitError("Rate limit exceeded")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err
    mock_fallback = MagicMock()
    mock_fallback.invoke.side_effect = err
    with (
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback),
    ):
        try:
            structurer.structure_scholarship({"target_name": "Test", "report": "r", "sources": []})
        except QuotaExhausted as exc:
            assert exc.__cause__ is err
        else:
            raise AssertionError("Expected QuotaExhausted for GoogleRateLimitError")


def test_structurer_client_error_429_raises_quota_exhausted() -> None:
    _reset_structurer_fallback()
    err = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err
    mock_fallback = MagicMock()
    mock_fallback.invoke.side_effect = err
    with (
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback),
    ):
        try:
            structurer.structure_scholarship({"target_name": "Test", "report": "r", "sources": []})
        except QuotaExhausted as exc:
            assert exc.__cause__ is err
        else:
            raise AssertionError("Expected QuotaExhausted for ClientError(429)")


def test_structurer_message_fallback_raises_quota_exhausted() -> None:
    _reset_structurer_fallback()
    err = RuntimeError("Upstream error: RESOURCE_EXHAUSTED")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err
    mock_fallback = MagicMock()
    mock_fallback.invoke.side_effect = err
    with (
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback),
    ):
        try:
            structurer.structure_scholarship({"target_name": "Test", "report": "r", "sources": []})
        except QuotaExhausted as exc:
            assert exc.__cause__ is err
        else:
            raise AssertionError("Expected QuotaExhausted for RESOURCE_EXHAUSTED message")


def test_structurer_non_quota_error_returns_none() -> None:
    _reset_structurer_fallback()
    err = ValueError("Schema mismatch")
    mock_llm = MagicMock()
    mock_llm.invoke.side_effect = err
    with patch.object(structurer, "structured_llm", mock_llm):
        result = structurer.structure_scholarship({"target_name": "Test", "report": "r", "sources": []})
    assert result is None


def test_workflow_aborts_on_first_quota_exhausted() -> None:
    batch = [
        {"target_name": f"Scholarship {i}", "is_new": True, "last_verified_at": None, "official_url": None}
        for i in range(1, 6)
    ]
    catalog = [item["target_name"] for item in batch]

    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(workflow, "research_scholarship", side_effect=QuotaExhausted("429 quota hit")) as mock_res,
        patch.object(workflow, "structure_scholarship") as mock_struct,
        patch.object(workflow, "write_scholarship") as mock_write,
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep") as mock_sleep,
    ):
        summary = workflow.run_autonomous_cycle(limit=5)

    assert mock_res.call_count == 1
    mock_res.assert_called_once_with("Scholarship 1")
    mock_struct.assert_not_called()
    mock_write.assert_not_called()
    mock_record.assert_not_called()
    mock_clear.assert_not_called()
    mock_sleep.assert_not_called()
    assert summary["batch_size"] == 5
    assert summary["failed"] == 1
    assert summary["created"] == 0
    assert summary["updated"] == 0
    assert summary["aborted"] == "quota_exhausted"
    assert len(summary["details"]) == 1
    assert summary["details"][0]["name"] == "Scholarship 1"
    assert summary["details"][0]["status"] == "quota_exhausted"


def test_workflow_non_quota_error_continues_to_next_item() -> None:
    batch = [
        {"target_name": "Scholarship 1", "is_new": True, "last_verified_at": None, "official_url": None},
        {"target_name": "Scholarship 2", "is_new": True, "last_verified_at": None, "official_url": None},
    ]
    catalog = [item["target_name"] for item in batch]

    fake_record = MagicMock()
    fake_record.name = "Scholarship 2"

    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(
            workflow,
            "research_scholarship",
            side_effect=[RuntimeError("transient glitch"), {"target_name": "Scholarship 2", "sources": []}],
        ) as mock_res,
        patch.object(workflow, "structure_scholarship", return_value=fake_record) as mock_struct,
        patch.object(
            workflow,
            "write_scholarship",
            return_value={"status": "created", "id": 1, "official_url": "https://example.org"},
        ) as mock_write,
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep") as mock_sleep,
    ):
        summary = workflow.run_autonomous_cycle(limit=2)

    assert mock_res.call_count == 2
    assert mock_struct.call_count == 1
    assert mock_write.call_count == 1
    assert mock_sleep.call_count == 1
    mock_record.assert_called_once_with("Scholarship 1")
    mock_clear.assert_called_once_with("Scholarship 2")
    assert summary["failed"] == 1
    assert summary["created"] == 1
    assert summary.get("aborted") is None
