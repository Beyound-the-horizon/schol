import importlib
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["GOOGLE_GEMINI_API"] = "test-dummy-gemini-key"
os.environ["TAVILY_API_KEY"] = "test-dummy-tavily-key"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.agents import researcher


def test_research_uses_tavily_context_and_no_tools() -> None:
    long_content = "A" * 2500
    tavily_payload = {
        "results": [
            {
                "title": "Official Chevening Portal",
                "url": "https://www.chevening.org/scholarships/",
                "content": "Fully funded master's scholarship in the UK.",
            },
            {
                "title": "Chevening Eligibility",
                "url": "https://www.chevening.org/eligibility/",
                "content": long_content,
            },
            {
                "title": "Duplicate URL Entry",
                "url": "https://www.chevening.org/scholarships/",
                "content": "Duplicate entry should not duplicate sources.",
            },
        ]
    }
    gemini_response = MagicMock()
    gemini_response.text = "Structured factual report."

    with (
        patch.object(researcher.tavily_client, "search", return_value=tavily_payload) as mock_search,
        patch.object(researcher.client.models, "generate_content", return_value=gemini_response) as mock_gen,
    ):
        result = researcher.research_scholarship("Chevening")

    assert mock_search.call_count == 1
    search_kwargs = mock_search.call_args.kwargs
    assert search_kwargs["max_results"] == 10
    assert search_kwargs["search_depth"] == "basic"
    assert "Chevening" in search_kwargs["query"]

    assert mock_gen.call_count == 1
    gen_kwargs = mock_gen.call_args.kwargs
    assert "tools" not in gen_kwargs
    config = gen_kwargs["config"]
    assert getattr(config, "tools", None) is None
    assert config.temperature == 0.0
    assert "search the web" not in config.system_instruction.lower()
    assert "only" in config.system_instruction.lower()

    prompt = gen_kwargs["contents"]
    assert "https://www.chevening.org/scholarships/" in prompt
    assert "https://www.chevening.org/eligibility/" in prompt
    assert "Fully funded master's scholarship in the UK." in prompt
    assert "A" * 2000 in prompt
    assert "A" * 2001 not in prompt

    assert set(result.keys()) == {"target_name", "report", "sources", "queries"}
    assert result["target_name"] == "Chevening"
    assert result["report"] == "Structured factual report."
    assert result["sources"] == [
        "https://www.chevening.org/scholarships/",
        "https://www.chevening.org/eligibility/",
    ]
    assert result["queries"] == [search_kwargs["query"]]


def test_research_zero_tavily_results() -> None:
    gemini_response = MagicMock()
    gemini_response.text = "Nothing was found in the provided search results."

    with (
        patch.object(researcher.tavily_client, "search", return_value={"results": []}) as mock_search,
        patch.object(researcher.client.models, "generate_content", return_value=gemini_response) as mock_gen,
    ):
        result = researcher.research_scholarship("Nonexistent Scholarship")

    assert mock_search.call_count == 1
    assert mock_gen.call_count == 1
    prompt = mock_gen.call_args.kwargs["contents"]
    assert "No search results were found" in prompt
    assert set(result.keys()) == {"target_name", "report", "sources", "queries"}
    assert result["sources"] == []
    assert result["queries"] == [mock_search.call_args.kwargs["query"]]


def test_research_tavily_failure_raises_without_calling_gemini() -> None:
    with (
        patch.object(researcher.tavily_client, "search", side_effect=RuntimeError("Tavily down")) as mock_search,
        patch.object(researcher.client.models, "generate_content") as mock_gen,
    ):
        try:
            researcher.research_scholarship("Chevening")
        except RuntimeError as exc:
            assert "Tavily down" in str(exc)
        else:
            raise AssertionError("Expected Tavily error to propagate")

    assert mock_search.call_count == 1
    mock_gen.assert_not_called()


def test_missing_tavily_api_key_raises_value_error() -> None:
    saved_env = os.environ.copy()
    try:
        os.environ["GOOGLE_GEMINI_API"] = "test-dummy-gemini-key"
        os.environ.pop("TAVILY_API_KEY", None)
        with (
            patch("dotenv.load_dotenv"),
            patch("dotenv.find_dotenv", return_value=""),
            patch("tavily.TavilyClient"),
            patch("google.genai.Client"),
        ):
            try:
                importlib.reload(researcher)
            except ValueError as exc:
                assert "TAVILY_API_KEY" in str(exc)
            else:
                raise AssertionError("Expected ValueError when TAVILY_API_KEY is missing")
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        importlib.reload(researcher)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"[PASS] {name}")
