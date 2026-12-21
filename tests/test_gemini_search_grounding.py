"""
Small smoke test for gemini-2.5-flash with native Google Search grounding.

Usage:
    .\\venv\\Scripts\\python.exe tests\\test_gemini_search_grounding.py
"""

import os
import sys
import time

from dotenv import find_dotenv, load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

load_dotenv(find_dotenv())

MODEL = "gemini-2.5-flash"
PROMPT = (
    "What is the official website for Chevening Scholarships? "
    "Answer in one concise sentence."
)


def create_client() -> genai.Client:
    api_key = os.getenv("GOOGLE_GEMINI_API") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Missing GOOGLE_GEMINI_API (or GEMINI_API_KEY) in environment / .env")
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta"),
    )


def extract_grounding(response: types.GenerateContentResponse) -> tuple[list[str], list[tuple[str, str]]]:
    queries: list[str] = []
    sources: list[tuple[str, str]] = []
    seen_uris: set[str] = set()

    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return queries, sources

    grounding_meta = getattr(candidates[0], "grounding_metadata", None)
    if not grounding_meta:
        return queries, sources

    queries = list(getattr(grounding_meta, "web_search_queries", None) or [])
    for chunk in getattr(grounding_meta, "grounding_chunks", None) or []:
        web = getattr(chunk, "web", None)
        uri = getattr(web, "uri", None) if web else None
        if uri and uri not in seen_uris:
            seen_uris.add(uri)
            title = getattr(web, "title", None) or ""
            sources.append((title, uri))

    return queries, sources


def main() -> int:
    try:
        client = create_client()
    except ValueError as e:
        print(f"[Error] {e}")
        return 1

    print(f"--- Testing model: {MODEL} (with Google Search grounding) ---")
    start = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=MODEL,
            contents=PROMPT,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
            ),
        )
    except APIError as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - HTTP {e.code} {e.status}: {e.message}")
        return 1
    except Exception as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - {type(e).__name__}: {e}")
        return 1

    elapsed = time.perf_counter() - start
    text = (response.text or "").strip()
    queries, sources = extract_grounding(response)

    print(f"Status  : OK ({elapsed:.2f}s)")
    print(f"Response: {text}")

    usage = getattr(response, "usage_metadata", None)
    if usage:
        print(
            f"Tokens  : prompt={getattr(usage, 'prompt_token_count', None)}, "
            f"output={getattr(usage, 'candidates_token_count', None)}, "
            f"total={getattr(usage, 'total_token_count', None)}"
        )

    print(f"\nSearch Queries ({len(queries)}):")
    for q in queries:
        print(f"  - {q}")

    print(f"\nGrounding Sources ({len(sources)}):")
    for title, uri in sources:
        label = f"{title} -> " if title else ""
        print(f"  - {label}{uri}")

    if not queries and not sources:
        print("\n[Warning] Call succeeded, but no grounding metadata was returned.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
