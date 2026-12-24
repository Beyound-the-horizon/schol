"""
Small smoke test calling the Tavily Search REST API directly (no extra SDK required).

Usage:
    .\\venv\\Scripts\\python.exe tests\\test_tavily_search.py
"""

import os
import sys
import time

import requests
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv())

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
QUERY = "official Erasmus Mundus Joint Masters scholarship 2027"
MAX_RESULTS = 10
TIMEOUT_SECONDS = 30


def main() -> int:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        print("[Error] Missing TAVILY_API_KEY in environment / .env")
        return 1

    print("--- Testing Tavily Search API ---")
    print(f"Query: {QUERY}")

    payload = {
        "query": QUERY,
        "topic": "general",
        "search_depth": "basic",
        "max_results": MAX_RESULTS,
        "include_answer": True,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    start = time.perf_counter()
    try:
        response = requests.post(
            TAVILY_SEARCH_URL,
            headers=headers,
            json=payload,
            timeout=TIMEOUT_SECONDS,
        )
        elapsed = time.perf_counter() - start
        if not response.ok:
            print(f"Status  : FAILED ({elapsed:.2f}s) - HTTP {response.status_code}: {response.text}")
            return 1
        data = response.json()
    except requests.RequestException as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - {type(e).__name__}: {e}")
        return 1
    except ValueError as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - Invalid JSON response: {e}")
        return 1

    print(f"Status  : OK ({elapsed:.2f}s)")

    answer = data.get("answer")
    if answer:
        print(f"\nAnswer:\n  {answer}")

    results = data.get("results") or []
    print(f"\nResults ({len(results)}):")
    for idx, item in enumerate(results, start=1):
        title = item.get("title") or "(no title)"
        url = item.get("url") or ""
        score = item.get("score")
        content = (item.get("content") or "").replace("\n", " ").strip()
        snippet = content[:200] + ("..." if len(content) > 200 else "")
        print(f"  {idx}. {title} (score={score})")
        print(f"     {url}")
        if snippet:
            print(f"     {snippet}")

    if not results:
        print("\n[Warning] Call succeeded, but no search results were returned.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
