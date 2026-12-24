import os
import re
import time
from typing import Any
import requests
from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError
from tavily import TavilyClient
from tavily.errors import (
    ForbiddenError as TavilyForbiddenError,
    InvalidAPIKeyError as TavilyInvalidAPIKeyError,
    MissingAPIKeyError as TavilyMissingAPIKeyError,
    TavilyKeylessLimitError,
    TimeoutError as TavilyTimeoutError,
    UsageLimitExceededError as TavilyUsageLimitExceededError,
)
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

try:
    from core.agents.errors import ModelUnavailable, QuotaExhausted, SearchProviderUnavailable
    from core.agents.models import get_fallback_model, get_primary_model
except ImportError:
    from agents.errors import ModelUnavailable, QuotaExhausted, SearchProviderUnavailable
    from agents.models import get_fallback_model, get_primary_model

load_dotenv(find_dotenv())

# Enforce v1beta globally for the Google GenAI SDK
os.environ["GOOGLE_GENAI_API_VERSION"] = "v1beta"

api_key = os.getenv("GOOGLE_GEMINI_API") or os.getenv("GEMINI_API_KEY")
if not api_key:
    raise ValueError("GOOGLE_GEMINI_API is missing from .env")

tavily_api_key = os.getenv("TAVILY_API_KEY")
if not tavily_api_key:
    raise ValueError("TAVILY_API_KEY is missing from .env")

# Specify v1beta API version explicitly in HttpOptions
client = genai.Client(
    api_key=api_key,
    http_options=types.HttpOptions(api_version="v1beta"),
)

tavily_client = TavilyClient(api_key=tavily_api_key)

DEFAULT_MODEL = get_primary_model()
MAX_RESULT_CONTENT_CHARS = 2000

_SEARCH_PROVIDER_ERROR_TYPES = (
    TavilyInvalidAPIKeyError,
    TavilyMissingAPIKeyError,
    TavilyUsageLimitExceededError,
    TavilyKeylessLimitError,
    TavilyForbiddenError,
)
_SEARCH_BLOCK_STATUS_CODES = ("401", "403", "429", "432", "433")

RESEARCH_SYSTEM_PROMPT = """You are an elite, meticulous academic scholarship research agent.
Your objective is to extract and synthesize verified facts for an official scholarship program using ONLY the provided search results.

For the requested scholarship:
1. Use ONLY the provided search results as your source material. Prefer official scholarship provider or university portal sources over unofficial third-party aggregator blogs.
2. Gather verified details for the current or upcoming application cycle (2026 / 2027 / 2028 intake):
   - Official Scholarship Name and Awarding Provider / Government
   - Host Country and Degree Levels covered (Master's, PhD, Undergraduate, Postdoc)
   - Eligible Countries and Fields of Study
   - Application Opening Date, Final Deadline, and Timezone
   - Minimum CGPA / Academic Requirements, Age Limits, and Other Eligibility Criteria
   - Language Tests Accepted (e.g. IELTS, TOEFL, Duolingo, waivers)
   - Funding Coverage (Full tuition, monthly stipend, flights, visa, health insurance, etc.)
   - Award Duration (e.g., 1 year, 2 years, duration of course)
   - Required Application Documents (transcripts, letters of recommendation, CV, etc.)
   - Essay Requirements and Referee / Recommendation Requirements
   - Application Fee (Free vs fee)
   - Official Application Portal URL (Must be the primary official website)
3. Integrity rules:
   - NEVER guess, invent, or hallucinate dates, GPA thresholds, or funding details.
   - If a specific date, criterion, or detail is not found in the provided search results, mark it clearly as "NOT FOUND" (or "UNKNOWN / NOT YET ANNOUNCED" if the results indicate an upcoming cycle date is pending).
   - Distinguish past application cycles from upcoming cycles.
   - Provide direct URLs from the provided search results where each fact was verified.
"""


def _is_search_provider_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, _SEARCH_PROVIDER_ERROR_TYPES):
        return True
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) in (401, 403, 429, 432, 433):
        return True
    msg = str(exc)
    msg_lower = msg.lower()
    if "cloudfront" in msg_lower or "<html" in msg_lower or "<!doctype html" in msg_lower:
        return True
    if any(re.search(rf"\b{code}\b", msg) for code in _SEARCH_BLOCK_STATUS_CODES):
        return True
    return False


def _is_transient_search_error(exc: BaseException) -> bool:
    if isinstance(exc, (TavilyTimeoutError, requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", 0) >= 500:
            return True
    return False


def _search_tavily(query: str) -> list[dict[str, Any]]:
    """Run a single Tavily search (with one retry on transient errors only)."""
    for attempt in range(2):
        try:
            search_response = tavily_client.search(
                query=query,
                search_depth="basic",
                max_results=30,
            )
            return (search_response or {}).get("results") or []
        except SearchProviderUnavailable:
            raise
        except Exception as e:
            if _is_search_provider_unavailable(e):
                raise SearchProviderUnavailable(str(e)) from e
            if attempt == 0 and _is_transient_search_error(e):
                time.sleep(2)
                continue
            raise
    return []  # pragma: no cover


def _build_context_block(raw_results: list[dict[str, Any]]) -> tuple[str, list[str]]:
    sources: list[str] = []
    context_entries: list[str] = []
    for idx, item in enumerate(raw_results, 1):
        title = (item.get("title") or "").strip() or "Untitled"
        url = (item.get("url") or "").strip()
        content = (item.get("content") or "").strip()[:MAX_RESULT_CONTENT_CHARS]
        if url:
            sources.append(url)
        context_entries.append(
            f"{idx}. Title: {title}\n"
            f"   URL: {url or 'NOT FOUND'}\n"
            f"   Content: {content}"
        )

    if context_entries:
        context_block = "\n\n".join(context_entries)
    else:
        context_block = "No search results were found for this query. State clearly in the report that nothing was found."
    return context_block, list(dict.fromkeys(sources))


def _generate_report(model_name: str, user_query: str):
    """Single Gemini report-generation call with no retries."""
    return client.models.generate_content(
        model=model_name,
        contents=user_query,
        config=types.GenerateContentConfig(
            system_instruction=RESEARCH_SYSTEM_PROMPT,
            temperature=0.0,
        ),
    )


@retry(
    retry=retry_if_exception_type(ServerError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=3, min=5, max=60),
    reraise=True,
)
def _generate_primary(model_name: str, user_query: str):
    return _generate_report(model_name, user_query)


def research_scholarship(target_name: str) -> dict[str, Any]:
    """
    Research a single target scholarship by fetching web results via Tavily
    and passing them to Gemini Flash as plain prompt context.
    """
    query = f"{target_name} scholarship official site eligibility deadline funding how to apply"
    raw_results = _search_tavily(query)
    context_block, sources = _build_context_block(raw_results)

    user_query = f"""Analyze the following scholarship using ONLY the provided search results below.
Target: {target_name}

Search Query: {query}

=== PROVIDED SEARCH RESULTS (ONLY SOURCE MATERIAL) ===
{context_block}
=== END OF PROVIDED SEARCH RESULTS ===

Using ONLY the source material above, provide a comprehensive, factual research report covering the official portal, upcoming deadlines, funding terms, eligibility criteria, and application requirements. Mark anything not found in the results as NOT FOUND and cite the source URLs."""

    primary_model = get_primary_model()
    fallback_model = get_fallback_model()
    use_fallback = False

    try:
        response = _generate_primary(primary_model, user_query)
    except ServerError:
        use_fallback = True
    except ClientError as e:
        if e.code == 429:
            use_fallback = True
        else:
            raise

    if use_fallback:
        print(f"  [FALLBACK] {primary_model} unavailable, retrying with {fallback_model}")
        try:
            response = _generate_report(fallback_model, user_query)
        except ClientError as fb_err:
            if fb_err.code == 429:
                raise QuotaExhausted(str(fb_err)) from fb_err
            raise
        except ServerError as fb_err:
            raise ModelUnavailable(str(fb_err)) from fb_err

    return {
        "target_name": target_name,
        "report": response.text,
        "sources": sources,
        "queries": [query],
    }
