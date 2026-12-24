import contextlib
import io
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["GOOGLE_GEMINI_API"] = "test-dummy-gemini-key"
os.environ["TAVILY_API_KEY"] = "test-dummy-tavily-key"
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/postgres")

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import requests
from tavily.errors import (
    ForbiddenError,
    InvalidAPIKeyError,
    MissingAPIKeyError,
    TimeoutError as TavilyTimeoutError,
    UsageLimitExceededError,
)

from core import runner
from core.agents import researcher, workflow
from core.agents.errors import ModelUnavailable, QuotaExhausted, SearchProviderUnavailable


def _make_batch(n: int) -> tuple[list[str], list[dict]]:
    batch = [
        {"target_name": f"Scholarship {i}", "is_new": True, "last_verified_at": None, "official_url": None}
        for i in range(1, n + 1)
    ]
    return [item["target_name"] for item in batch], batch


def _mock_lock_ctx(acquired: bool = True):
    @contextlib.contextmanager
    def _ctx():
        yield acquired

    return _ctx


def test_tavily_provider_errors_raise_search_provider_unavailable_without_retry() -> None:
    cases = [
        UsageLimitExceededError("Plan usage limit exceeded"),
        InvalidAPIKeyError("Invalid API key"),
        MissingAPIKeyError(),
        ForbiddenError("Forbidden 403"),
        RuntimeError("HTTP 432 quota exhausted"),
        RuntimeError("HTTP 433 limit reached"),
        RuntimeError("Blocked by CloudFront distribution"),
        RuntimeError("<html><body>Access Denied</body></html>"),
    ]
    for exc in cases:
        with (
            patch.object(researcher.tavily_client, "search", side_effect=exc) as mock_search,
            patch.object(researcher.time, "sleep") as mock_sleep,
        ):
            try:
                researcher._search_tavily("test query")
            except SearchProviderUnavailable:
                pass
            else:
                raise AssertionError(f"Expected SearchProviderUnavailable for {exc!r}")

        assert mock_search.call_count == 1
        mock_sleep.assert_not_called()


def test_tavily_transient_error_retries_once_then_raises() -> None:
    http_503 = requests.exceptions.HTTPError("503 Server Error")
    resp = MagicMock()
    resp.status_code = 503
    http_503.response = resp

    for exc in (TavilyTimeoutError(60), requests.exceptions.ConnectionError("reset"), http_503):
        with (
            patch.object(researcher.tavily_client, "search", side_effect=exc) as mock_search,
            patch.object(researcher.time, "sleep") as mock_sleep,
        ):
            try:
                researcher._search_tavily("test query")
            except SearchProviderUnavailable:
                raise AssertionError(f"Transient error {exc!r} should not raise SearchProviderUnavailable")
            except Exception:
                pass
            else:
                raise AssertionError(f"Expected exception to propagate for {exc!r}")

        assert mock_search.call_count == 2
        assert mock_sleep.call_count == 1


def test_workflow_aborts_on_search_provider_unavailable() -> None:
    catalog, batch = _make_batch(5)
    stdout = io.StringIO()
    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(workflow, "research_scholarship", side_effect=SearchProviderUnavailable("usage limit")) as mock_res,
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep") as mock_sleep,
        contextlib.redirect_stdout(stdout),
    ):
        summary = workflow.run_autonomous_cycle(limit=5)

    assert mock_res.call_count == 1
    mock_record.assert_not_called()
    mock_clear.assert_not_called()
    mock_sleep.assert_not_called()
    assert summary["aborted"] == "search_provider_unavailable"
    assert summary["failed"] == 1
    assert len(summary["details"]) == 1
    assert summary["details"][0]["status"] == "search_unavailable"
    out = stdout.getvalue()
    assert "[MODEL]" in out
    assert "[SEARCH]" in out
    assert "Searching the web through Tavily" in out


def test_workflow_single_model_unavailable_continues() -> None:
    catalog, batch = _make_batch(3)
    fake_record = MagicMock(name="record")
    fake_record.name = "Scholarship 2"
    stdout = io.StringIO()
    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(
            workflow,
            "research_scholarship",
            side_effect=[
                ModelUnavailable("503 down"),
                {"target_name": "Scholarship 2", "sources": ["https://a.edu"]},
                ModelUnavailable("503 again"),
            ],
        ) as mock_res,
        patch.object(workflow, "structure_scholarship", return_value=fake_record),
        patch.object(workflow, "write_scholarship", return_value={"status": "created", "id": 10, "official_url": "https://a.edu"}),
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep"),
        contextlib.redirect_stdout(stdout),
    ):
        summary = workflow.run_autonomous_cycle(limit=3)

    assert mock_res.call_count == 3
    assert summary.get("aborted") is None
    assert summary["created"] == 1
    assert summary["failed"] == 2
    assert [d["status"] for d in summary["details"]] == ["model_unavailable", "created", "model_unavailable"]
    mock_record.assert_not_called()
    mock_clear.assert_called_once_with("Scholarship 2")
    out = stdout.getvalue()
    assert "Found 1 search results." in out
    assert "not a validation failure" in out


def test_workflow_two_consecutive_model_unavailable_aborts() -> None:
    catalog, batch = _make_batch(5)
    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(workflow, "research_scholarship", side_effect=ModelUnavailable("503 down")) as mock_res,
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep") as mock_sleep,
    ):
        summary = workflow.run_autonomous_cycle(limit=5)

    assert mock_res.call_count == 2
    mock_record.assert_not_called()
    mock_clear.assert_not_called()
    mock_sleep.assert_not_called()
    assert summary["aborted"] == "model_unavailable"
    assert summary["failed"] == 2
    assert [d["status"] for d in summary["details"]] == ["model_unavailable", "model_unavailable"]


def test_workflow_records_failure_only_for_item_faults() -> None:
    catalog, batch = _make_batch(3)
    fake_record = MagicMock()
    fake_record.name = "Scholarship 3"
    with (
        patch.object(workflow, "fetch_curated_scholarships", return_value=catalog),
        patch.object(workflow, "select_daily_batch", return_value=batch),
        patch.object(
            workflow,
            "research_scholarship",
            side_effect=[
                {"target_name": "Scholarship 1", "sources": []},
                ModelUnavailable("503"),
                {"target_name": "Scholarship 3", "sources": ["https://c.edu"]},
            ],
        ),
        patch.object(workflow, "structure_scholarship", side_effect=[None, fake_record]),
        patch.object(workflow, "write_scholarship", return_value={"status": "updated", "id": 3, "official_url": "https://c.edu"}),
        patch.object(workflow, "record_failure") as mock_record,
        patch.object(workflow, "clear_failure") as mock_clear,
        patch.object(workflow.time, "sleep"),
    ):
        summary = workflow.run_autonomous_cycle(limit=3)

    assert summary["updated"] == 1
    assert summary["failed"] == 2
    mock_record.assert_called_once_with("Scholarship 1")
    mock_clear.assert_called_once_with("Scholarship 3")


def test_runner_exit_codes_for_aborts() -> None:
    for aborted, expected_code in (
        ("quota_exhausted", 2),
        ("search_provider_unavailable", 3),
        ("model_unavailable", 4),
    ):
        fake_summary = {"aborted": aborted, "failed": 1, "created": 0, "updated": 0}
        with (
            patch.object(sys, "argv", ["runner.py", "--limit", "5"]),
            patch("core.tools.db.acquire_run_lock", _mock_lock_ctx(True)),
            patch("core.agents.workflow.run_autonomous_cycle", return_value=fake_summary),
        ):
            try:
                runner.main()
            except SystemExit as exc:
                assert exc.code == expected_code, f"{aborted}: expected {expected_code}, got {exc.code}"
            else:
                raise AssertionError(f"Expected SystemExit({expected_code}) for {aborted}")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"[PASS] {name}")
