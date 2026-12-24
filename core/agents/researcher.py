import os
import time
from typing import Any
from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError
from tavily import TavilyClient
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

try:
    from core.agents.errors import QuotaExhausted
except ImportError:
    from agents.errors import QuotaExhausted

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

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
MAX_RESULT_CONTENT_CHARS = 2000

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


@retry(
    retry=retry_if_exception_type(ServerError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=10),
    reraise=True,
)
def research_scholarship(target_name: str) -> dict[str, Any]:
    """
    Research a single target scholarship by fetching web results via Tavily
    and passing them to Gemini Flash as plain prompt context.
    """
    query = f"{target_name} scholarship official site eligibility deadline funding how to apply"
    search_response = tavily_client.search(
        query=query,
        search_depth="basic",
        max_results=10,
    )
    raw_results = (search_response or {}).get("results") or []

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

    user_query = f"""Analyze the following scholarship using ONLY the provided search results below.
Target: {target_name}

Search Query: {query}

=== PROVIDED SEARCH RESULTS (ONLY SOURCE MATERIAL) ===
{context_block}
=== END OF PROVIDED SEARCH RESULTS ===

Using ONLY the source material above, provide a comprehensive, factual research report covering the official portal, upcoming deadlines, funding terms, eligibility criteria, and application requirements. Mark anything not found in the results as NOT FOUND and cite the source URLs."""

    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    try:
        response = client.models.generate_content(
            model=model_name,
            contents=user_query,
            config=types.GenerateContentConfig(
                system_instruction=RESEARCH_SYSTEM_PROMPT,
                temperature=0.0,
            ),
        )
    except ClientError as e:
        if e.code == 429:
            raise QuotaExhausted(str(e)) from e
        raise

    return {
        "target_name": target_name,
        "report": response.text,
        "sources": list(dict.fromkeys(sources)),
        "queries": [query],
    }
