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

from google.genai.errors import ClientError, ServerError
from tenacity import wait_none

from core.agents import models, researcher, structurer
from core.agents.errors import ModelUnavailable, QuotaExhausted
from core.schemas import ScholarshipCreate


def _make_client_error(code: int, message: str, status: str) -> ClientError:
    return ClientError(code, {"error": {"code": code, "message": message, "status": status}})


def _make_server_error(code: int, message: str, status: str) -> ServerError:
    return ServerError(code, {"error": {"code": code, "message": message, "status": status}})


def _reset_structurer_fallback() -> None:
    structurer._fallback_structured_llm = None
    structurer._fallback_model_built = None


def _sample_record(official_url: str | None = "https://www.chevening.org/") -> ScholarshipCreate:
    return ScholarshipCreate(name="Chevening Scholarship", official_url=official_url)


# ------------------------------------------------------------------ model helper

def test_models_helpers_default_and_env() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert models.get_primary_model() == "gemini-2.5-flash"
        assert models.get_fallback_model() == "gemini-2.5-flash-lite"
        desc = models.describe_models()
        assert "gemini-2.5-flash (default)" in desc
        assert "gemini-2.5-flash-lite (default)" in desc

    with patch.dict(
        os.environ,
        {"GEMINI_MODEL": "custom-primary", "GEMINI_FALLBACK_MODEL": "custom-fallback"},
        clear=True,
    ):
        assert models.get_primary_model() == "custom-primary"
        assert models.get_fallback_model() == "custom-fallback"
        desc = models.describe_models()
        assert "custom-primary (env)" in desc
        assert "custom-fallback (env)" in desc


# ----------------------------------------------------------- researcher fallback

def test_researcher_primary_success_no_fallback() -> None:
    ok = MagicMock(text="Report OK")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(
            researcher.tavily_client,
            "search",
            return_value={"results": [{"title": "T", "url": "https://a.edu", "content": "C"}]},
        ) as mock_search,
        patch.object(researcher.client.models, "generate_content", return_value=ok) as mock_gen,
    ):
        result = researcher.research_scholarship("Test")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 1
    assert mock_gen.call_args.kwargs["model"] == models.get_primary_model()
    assert result["report"] == "Report OK"
    assert result["sources"] == ["https://a.edu"]


def test_researcher_primary_503_then_fallback_success_tavily_called_once() -> None:
    err_503 = _make_server_error(503, "high demand", "UNAVAILABLE")
    ok = MagicMock(text="Fallback Report")
    stdout = io.StringIO()
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(
            researcher.tavily_client,
            "search",
            return_value={"results": [{"title": "T", "url": "https://a.edu", "content": "C"}]},
        ) as mock_search,
        patch.object(
            researcher.client.models,
            "generate_content",
            side_effect=[err_503, err_503, err_503, ok],
        ) as mock_gen,
        contextlib.redirect_stdout(stdout),
    ):
        result = researcher.research_scholarship("Test")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 4
    assert mock_gen.call_args_list[-1].kwargs["model"] == models.get_fallback_model()
    assert "[FALLBACK]" in stdout.getvalue()
    assert result["report"] == "Fallback Report"


def test_researcher_primary_429_then_fallback_success() -> None:
    err_429 = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    ok = MagicMock(text="Fallback After 429")
    stdout = io.StringIO()
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(
            researcher.client.models,
            "generate_content",
            side_effect=[err_429, ok],
        ) as mock_gen,
        contextlib.redirect_stdout(stdout),
    ):
        result = researcher.research_scholarship("Test")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 2
    assert mock_gen.call_args_list[1].kwargs["model"] == models.get_fallback_model()
    assert "[FALLBACK]" in stdout.getvalue()
    assert result["report"] == "Fallback After 429"


def test_researcher_both_429_raises_quota_exhausted() -> None:
    err_429 = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", side_effect=err_429) as mock_gen,
    ):
        try:
            researcher.research_scholarship("Test")
        except QuotaExhausted:
            pass
        else:
            raise AssertionError("Expected QuotaExhausted")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 2


def test_researcher_both_503_raises_model_unavailable() -> None:
    err_503 = _make_server_error(503, "Unavailable", "UNAVAILABLE")
    with (
        patch.object(researcher._generate_primary.retry, "wait", wait_none()),
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", side_effect=err_503) as mock_gen,
    ):
        try:
            researcher.research_scholarship("Test")
        except ModelUnavailable:
            pass
        else:
            raise AssertionError("Expected ModelUnavailable")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 4


def test_researcher_400_and_401_no_fallback() -> None:
    for code, status in ((400, "INVALID_ARGUMENT"), (401, "UNAUTHENTICATED")):
        err = _make_client_error(code, "Client failure", status)
        with (
            patch.object(researcher._generate_primary.retry, "wait", wait_none()),
            patch.object(researcher.tavily_client, "search", return_value={"results": []}),
            patch.object(researcher.client.models, "generate_content", side_effect=err) as mock_gen,
        ):
            try:
                researcher.research_scholarship("Test")
            except ClientError as exc:
                assert exc.code == code
            else:
                raise AssertionError(f"Expected ClientError({code})")
        assert mock_gen.call_count == 1


# ----------------------------------------------------------- structurer fallback

def test_structurer_primary_success_fallback_never_built() -> None:
    _reset_structurer_fallback()
    mock_primary = MagicMock()
    mock_primary.invoke.return_value = _sample_record()
    with (
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm") as mock_build,
    ):
        result = structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})

    assert result is not None
    assert mock_primary.invoke.call_count == 1
    mock_build.assert_not_called()


def test_structurer_primary_503_then_fallback_success() -> None:
    _reset_structurer_fallback()
    err_503 = _make_server_error(503, "Model is experiencing high demand", "UNAVAILABLE")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = [err_503, err_503, err_503]
    mock_fallback = MagicMock()
    mock_fallback.invoke.return_value = _sample_record()
    stdout = io.StringIO()
    with (
        patch.object(structurer._invoke_primary.retry, "wait", wait_none()),
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback) as mock_build,
        contextlib.redirect_stdout(stdout),
    ):
        result = structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})

    assert result is not None
    assert mock_primary.invoke.call_count == 3
    assert mock_build.call_count == 1
    assert mock_fallback.invoke.call_count == 1
    assert "[FALLBACK]" in stdout.getvalue()


def test_structurer_primary_429_then_fallback_success() -> None:
    _reset_structurer_fallback()
    err_429 = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err_429
    mock_fallback = MagicMock()
    mock_fallback.invoke.return_value = _sample_record()
    with (
        patch.object(structurer._invoke_primary.retry, "wait", wait_none()),
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback) as mock_build,
    ):
        result = structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})

    assert result is not None
    assert mock_primary.invoke.call_count == 1
    assert mock_build.call_count == 1
    assert mock_fallback.invoke.call_count == 1


def test_structurer_both_429_raises_quota_exhausted() -> None:
    _reset_structurer_fallback()
    err_429 = _make_client_error(429, "Quota exceeded", "RESOURCE_EXHAUSTED")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err_429
    mock_fallback = MagicMock()
    mock_fallback.invoke.side_effect = err_429
    with (
        patch.object(structurer._invoke_primary.retry, "wait", wait_none()),
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback),
    ):
        try:
            structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})
        except QuotaExhausted:
            pass
        else:
            raise AssertionError("Expected QuotaExhausted")

    assert mock_primary.invoke.call_count == 1
    assert mock_fallback.invoke.call_count == 1


def test_structurer_both_503_raises_model_unavailable_without_validation_label() -> None:
    _reset_structurer_fallback()
    err_503 = _make_server_error(503, "Service unavailable", "UNAVAILABLE")
    mock_primary = MagicMock()
    mock_primary.invoke.side_effect = err_503
    mock_fallback = MagicMock()
    mock_fallback.invoke.side_effect = err_503
    stdout = io.StringIO()
    with (
        patch.object(structurer._invoke_primary.retry, "wait", wait_none()),
        patch.object(structurer, "structured_llm", mock_primary),
        patch.object(structurer, "_build_structured_llm", return_value=mock_fallback),
        contextlib.redirect_stdout(stdout),
    ):
        try:
            structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})
        except ModelUnavailable:
            pass
        else:
            raise AssertionError("Expected ModelUnavailable")

    assert mock_primary.invoke.call_count == 3
    assert mock_fallback.invoke.call_count == 1
    assert "Validation failed" not in stdout.getvalue()


def test_structurer_400_and_401_no_fallback_returns_none() -> None:
    for code, status in ((400, "INVALID_ARGUMENT"), (401, "UNAUTHENTICATED")):
        _reset_structurer_fallback()
        err = _make_client_error(code, "Client failure", status)
        mock_primary = MagicMock()
        mock_primary.invoke.side_effect = err
        stdout = io.StringIO()
        with (
            patch.object(structurer._invoke_primary.retry, "wait", wait_none()),
            patch.object(structurer, "structured_llm", mock_primary),
            patch.object(structurer, "_build_structured_llm") as mock_build,
            contextlib.redirect_stdout(stdout),
        ):
            result = structurer.structure_scholarship({"target_name": "Chevening", "report": "r", "sources": []})

        assert result is None
        assert mock_primary.invoke.call_count == 1
        mock_build.assert_not_called()
        assert "Validation failed" not in stdout.getvalue()


def test_structurer_is_unavailable_error_detection() -> None:
    assert structurer._is_unavailable_error(_make_server_error(503, "down", "UNAVAILABLE"))
    assert structurer._is_unavailable_error(RuntimeError("HTTP 503 error"))
    assert structurer._is_unavailable_error(RuntimeError("status UNAVAILABLE"))
    assert structurer._is_unavailable_error(RuntimeError("500 INTERNAL server error"))
    assert structurer._is_unavailable_error(RuntimeError("Model is experiencing high demand"))
    wrapper = RuntimeError("outer")
    wrapper.__cause__ = RuntimeError("503 UNAVAILABLE")
    assert structurer._is_unavailable_error(wrapper)
    assert not structurer._is_unavailable_error(_make_client_error(400, "bad request", "INVALID_ARGUMENT"))
    assert not structurer._is_unavailable_error(ValueError("Schema mismatch"))


# ------------------------------------------------------- official URL helper

def test_pick_official_source() -> None:
    sources = [
        "https://en.wikipedia.org/wiki/Chevening_Scholarship",
        "https://www.linkedin.com/company/chevening/",
        "https://www.facebook.com/chevening",
        "https://twitter.com/chevening",
        "https://x.com/chevening",
        "https://www.youtube.com/watch?v=123",
        "https://www.reddit.com/r/scholarships/",
        "https://www.quora.com/How-to-apply",
        "https://medium.com/@blog/scholarship",
        "https://random-aggregator.com/scholarships",
        "https://ac.evil-domain.com/fake",
        "https://www.ox.ac.uk/admissions/graduate",
    ]
    assert structurer._pick_official_source(sources) == "https://www.ox.ac.uk/admissions/graduate"
    assert structurer._pick_official_source(["https://www.harvard.edu/aid"]) == "https://www.harvard.edu/aid"
    assert structurer._pick_official_source(["https://cscuk.fcdo.gov.uk/apply/"]) == "https://cscuk.fcdo.gov.uk/apply/"
    assert structurer._pick_official_source(["https://www.daad.org/en/"]) == "https://www.daad.org/en/"
    assert structurer._pick_official_source(["https://www.usp.edu.br/scholarships"]) == "https://www.usp.edu.br/scholarships"
    assert structurer._pick_official_source([
        "https://en.wikipedia.org/wiki/Scholarship",
        "https://example-blog.com/scholarship",
    ]) is None
    assert structurer._pick_official_source([]) is None
    assert structurer._pick_official_source(None) is None


def test_structurer_leaves_official_url_none_when_no_source_qualifies() -> None:
    _reset_structurer_fallback()
    mock_primary = MagicMock()
    mock_primary.invoke.return_value = _sample_record(official_url=None)
    with patch.object(structurer, "structured_llm", mock_primary):
        result = structurer.structure_scholarship({
            "target_name": "Chevening",
            "report": "r",
            "sources": ["https://en.wikipedia.org/wiki/Chevening", "https://random-blog.com/chevening"],
        })
    assert result is not None
    assert result.official_url is None


def test_structurer_fills_official_url_from_qualifying_source() -> None:
    _reset_structurer_fallback()
    mock_primary = MagicMock()
    mock_primary.invoke.return_value = _sample_record(official_url=None)
    with patch.object(structurer, "structured_llm", mock_primary):
        result = structurer.structure_scholarship({
            "target_name": "Chevening",
            "report": "r",
            "sources": ["https://random-blog.com/chevening", "https://www.chevening.org/scholarships/"],
        })
    assert result is not None
    assert str(result.official_url) == "https://www.chevening.org/scholarships/"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"[PASS] {name}")
