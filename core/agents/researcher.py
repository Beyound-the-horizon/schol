import os
import time
from typing import Any
from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types
from google.genai.errors import ClientError, ServerError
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

# Specify v1beta API version explicitly in HttpOptions
client = genai.Client(
    api_key=api_key,
    http_options=types.HttpOptions(api_version="v1beta"),
)

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

RESEARCH_SYSTEM_PROMPT = """You are an elite, meticulous academic scholarship research agent.
Your objective is to perform real-time web research using Google Search to gather verified facts for an official scholarship program.

For the requested scholarship:
1. Search specifically for the OFFICIAL scholarship provider or university portal (avoid unofficial third-party aggregator blogs).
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
   - NEVER hallucinate dates, GPA thresholds, or funding details.
   - If a specific date or criteria for the upcoming intake is not yet announced, state clearly: "UNKNOWN / NOT YET ANNOUNCED".
   - Distinguish past application cycles from upcoming cycles.
   - Provide direct URLs to official pages where each fact was verified.
"""


@retry(
    retry=retry_if_exception_type(ServerError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=2, min=2, max=10),
    reraise=True,
)
def research_scholarship(target_name: str) -> dict[str, Any]:
    """
    Autonomously research a single target scholarship using Gemini Flash
    with native Google Search grounding.
    """
    user_query = f"""Please perform deep web research on the following scholarship:
Target: {target_name}

Search for the official portal, upcoming deadlines, funding terms, eligibility criteria, and application requirements.
Provide a comprehensive, factual research report citing the official sources."""

    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    try:
        response = client.models.generate_content(
            model=model_name,
            contents=user_query,
            config=types.GenerateContentConfig(
                system_instruction=RESEARCH_SYSTEM_PROMPT,
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
            ),
        )
    except ClientError as e:
        if e.code == 429:
            raise QuotaExhausted(str(e)) from e
        raise

    # Extract source URLs and search queries from grounding metadata
    sources = []
    queries = []
    candidates = getattr(response, "candidates", [])
    if candidates and len(candidates) > 0:
        candidate = candidates[0]
        grounding_meta = getattr(candidate, "grounding_metadata", None)
        if grounding_meta:
            queries = list(getattr(grounding_meta, "web_search_queries", []) or [])
            chunks = getattr(grounding_meta, "grounding_chunks", []) or []
            for chunk in chunks:
                web = getattr(chunk, "web", None)
                if web and getattr(web, "uri", None):
                    sources.append(web.uri)

    return {
        "target_name": target_name,
        "report": response.text,
        "sources": list(dict.fromkeys(sources)),  
        "queries": queries,
    }
