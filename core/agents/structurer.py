import os
from typing import Any
from urllib.parse import urlparse
from dotenv import load_dotenv, find_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import HttpUrl, ValidationError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

try:
    from core.agents.errors import ModelUnavailable, QuotaExhausted
    from core.agents.models import get_fallback_model, get_primary_model
    from core.schemas import ScholarshipCreate
except ImportError:
    from agents.errors import ModelUnavailable, QuotaExhausted
    from agents.models import get_fallback_model, get_primary_model
    from schemas import ScholarshipCreate

_QUOTA_ERROR_TYPES: tuple[type[BaseException], ...] = (QuotaExhausted,)
_UNAVAILABLE_ERROR_TYPES: tuple[type[BaseException], ...] = (ModelUnavailable,)

try:
    from google.api_core.exceptions import ResourceExhausted as _ResourceExhausted

    _QUOTA_ERROR_TYPES = (*_QUOTA_ERROR_TYPES, _ResourceExhausted)
except ImportError:
    pass

try:
    from google.api_core.exceptions import (
        DeadlineExceeded as _DeadlineExceeded,
        InternalServerError as _InternalServerError,
        ServiceUnavailable as _ServiceUnavailable,
    )

    _UNAVAILABLE_ERROR_TYPES = (
        *_UNAVAILABLE_ERROR_TYPES,
        _ServiceUnavailable,
        _InternalServerError,
        _DeadlineExceeded,
    )
except ImportError:
    pass

try:
    from langchain_core.exceptions import ModelRateLimitError as _ModelRateLimitError

    _QUOTA_ERROR_TYPES = (*_QUOTA_ERROR_TYPES, _ModelRateLimitError)
except ImportError:
    pass

try:
    from google.genai.errors import ClientError as _GenAIClientError
except ImportError:
    _GenAIClientError = None  # type: ignore[assignment]

try:
    from google.genai.errors import ServerError as _GenAIServerError
except ImportError:
    _GenAIServerError = None  # type: ignore[assignment]

_EXCLUDED_HOSTS = frozenset({
    "wikipedia.org",
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "reddit.com",
    "quora.com",
    "medium.com",
})


def _is_quota_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _QUOTA_ERROR_TYPES):
            return True
        if _GenAIClientError is not None and isinstance(current, _GenAIClientError) and current.code == 429:
            return True
        msg = str(current)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg.upper():
            return True
        current = current.__cause__
    return False


def _is_unavailable_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _UNAVAILABLE_ERROR_TYPES):
            return True
        if _GenAIServerError is not None and isinstance(current, _GenAIServerError):
            return True
        msg = str(current)
        msg_upper = msg.upper()
        if (
            "503" in msg
            or "UNAVAILABLE" in msg_upper
            or ("500" in msg and "INTERNAL" in msg_upper)
            or "high demand" in msg.lower()
        ):
            return True
        current = current.__cause__
    return False


def _is_excluded_host(host: str) -> bool:
    return any(host == bad or host.endswith("." + bad) for bad in _EXCLUDED_HOSTS)


def _pick_official_source(sources: list[str] | None) -> str | None:
    """Return the first trustworthy official source URL, or None if none qualify."""
    for source in sources or []:
        if not isinstance(source, str):
            continue
        candidate = source.strip()
        if not candidate:
            continue
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https"):
            continue
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or _is_excluded_host(host):
            continue
        if host.endswith((".edu", ".gov", ".org")) or any(
            marker in host for marker in (".ac.", ".edu.", ".gov.")
        ):
            return candidate
    return None


load_dotenv(find_dotenv())

api_key = os.getenv("GOOGLE_GEMINI_API") or os.getenv("GEMINI_API_KEY")
if not api_key:
    raise ValueError("GOOGLE_GEMINI_API is missing from .env")


def _build_llm(target_model: str) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=target_model,
        google_api_key=api_key,
        temperature=0.0,
        max_retries=1,
    )


def _build_structured_llm(target_model: str):
    return _build_llm(target_model).with_structured_output(ScholarshipCreate)


model_name = get_primary_model()
llm = _build_llm(model_name)
structured_llm = llm.with_structured_output(ScholarshipCreate)

_fallback_structured_llm: Any | None = None
_fallback_model_built: str | None = None


def _get_fallback_structured_llm(target_model: str):
    global _fallback_structured_llm, _fallback_model_built
    if _fallback_structured_llm is None or _fallback_model_built != target_model:
        _fallback_structured_llm = _build_structured_llm(target_model)
        _fallback_model_built = target_model
    return _fallback_structured_llm


@retry(
    retry=retry_if_exception(_is_unavailable_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=3, min=5, max=60),
    reraise=True,
)
def _invoke_primary(prompt: str):
    return structured_llm.invoke(prompt)


STRUCTURER_SYSTEM_PROMPT = """You are a rigorous academic data extraction and structuring agent.
Your task is to take an unstructured scholarship research report and map it strictly into the ScholarshipCreate schema.

Strict Schema Rules:
1. Only populate fields with facts explicitly supported by the research evidence.
2. If any field (e.g. minimum_cgpa, age_limit, application_open_date, deadline) is unknown or not yet announced for the upcoming cycle, leave it as null / None. Do NOT invent dates or requirements.
3. Dates must be in ISO format: YYYY-MM-DD.
4. Lists: Ensure degree_level, eligible_countries, fields_of_study, and required_documents are clean lists of strings.
5. Official URL: Must be the primary official website or official application portal of the scholarship. If multiple URLs exist, prioritize the official .org/.gov/.edu/.ac domain over news or third-party links.
6. Language tests: Structure as a dictionary (e.g., {"ielts": "6.5 minimum", "toefl": "not required"}) or list, or null if unspecified.
7. Funding coverage: Structure as a dictionary detailing tuition, stipend, flights, health insurance, etc.
"""


def structure_scholarship(research_data: dict[str, Any]) -> ScholarshipCreate | None:
    """
    Converts unstructured research report and search sources into a validated
    ScholarshipCreate Pydantic schema.
    """
    target_name = research_data.get("target_name", "Unknown Scholarship")
    report = research_data.get("report", "")
    sources = research_data.get("sources", [])

    prompt = f"""{STRUCTURER_SYSTEM_PROMPT}

Target Scholarship: {target_name}

Research Evidence:
{report}

Verified Source Links:
{chr(10).join(f"- {s}" for s in sources)}

Extract the scholarship information and return the structured ScholarshipCreate record."""

    primary_model = get_primary_model()
    fallback_model = get_fallback_model()

    try:
        result: ScholarshipCreate = _invoke_primary(prompt)
    except Exception as primary_exc:
        if _is_quota_error(primary_exc) or _is_unavailable_error(primary_exc):
            print(f"  [FALLBACK] {primary_model} unavailable, retrying with {fallback_model}")
            try:
                fallback_runnable = _get_fallback_structured_llm(fallback_model)
                result = fallback_runnable.invoke(prompt)
            except QuotaExhausted:
                raise
            except ModelUnavailable:
                raise
            except Exception as fb_exc:
                if _is_quota_error(fb_exc):
                    raise QuotaExhausted(str(fb_exc)) from fb_exc
                if _is_unavailable_error(fb_exc):
                    raise ModelUnavailable(str(fb_exc)) from fb_exc
                if isinstance(fb_exc, ValidationError) or (
                    _GenAIClientError is None or not isinstance(fb_exc, _GenAIClientError)
                ):
                    print(f"[Structurer] Validation failed for '{target_name}': {type(fb_exc).__name__}: {fb_exc}")
                else:
                    print(f"[Structurer] API error for '{target_name}': {type(fb_exc).__name__}: {fb_exc}")
                return None
        elif isinstance(primary_exc, ValidationError) or (
            _GenAIClientError is None or not isinstance(primary_exc, _GenAIClientError)
        ):
            print(f"[Structurer] Validation failed for '{target_name}': {type(primary_exc).__name__}: {primary_exc}")
            return None
        else:
            print(f"[Structurer] API error for '{target_name}': {type(primary_exc).__name__}: {primary_exc}")
            return None

    try:
        validated = ScholarshipCreate.model_validate(result)
    except Exception as val_exc:
        print(f"[Structurer] Validation failed for '{target_name}': {type(val_exc).__name__}: {val_exc}")
        return None

    if not validated.official_url and sources:
        picked = _pick_official_source(sources)
        if picked:
            try:
                validated.official_url = HttpUrl(picked)
            except Exception:
                pass

    return validated
