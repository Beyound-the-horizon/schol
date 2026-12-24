"""
Small smoke test comparing direct API calls to gemini-3.8-flash and gemini-2.5-flash.

Usage:
    .\\venv\\Scripts\\python.exe tests\\test_gemini_models.py
"""

import os
import sys
import time

from dotenv import find_dotenv, load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

load_dotenv(find_dotenv())

MODELS = [
    "gemini-3.8-flash",
    "gemini-2.5-flash",
]
PROMPT = "Reply with a single short sentence confirming you are reachable."


def create_client() -> genai.Client:
    api_key = os.getenv("GOOGLE_GEMINI_API") or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Missing GOOGLE_GEMINI_API (or GEMINI_API_KEY) in environment / .env")
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta"),
    )


def run_model_check(client: genai.Client, model: str) -> bool:
    print(f"\n--- Testing model: {model} ---")
    start = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=model,
            contents=PROMPT,
            config=types.GenerateContentConfig(temperature=0.0),
        )
        elapsed = time.perf_counter() - start
        text = (response.text or "").strip()
        print(f"Status  : OK ({elapsed:.2f}s)")
        print(f"Response: {text!r}")

        usage = getattr(response, "usage_metadata", None)
        if usage:
            print(
                f"Tokens  : prompt={getattr(usage, 'prompt_token_count', None)}, "
                f"output={getattr(usage, 'candidates_token_count', None)}, "
                f"total={getattr(usage, 'total_token_count', None)}"
            )
        return True
    except APIError as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - HTTP {e.code} {e.status}: {e.message}")
        return False
    except Exception as e:
        elapsed = time.perf_counter() - start
        print(f"Status  : FAILED ({elapsed:.2f}s) - {type(e).__name__}: {e}")
        return False


def main() -> int:
    try:
        client = create_client()
    except ValueError as e:
        print(f"[Error] {e}")
        return 1

    results = {model: run_model_check(client, model) for model in MODELS}

    print("\n=== Summary ===")
    for model, passed in results.items():
        print(f"  {model}: {'PASS' if passed else 'FAIL'}")

    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
