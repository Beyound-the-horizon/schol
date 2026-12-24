import os
from dotenv import find_dotenv, load_dotenv
from tavily import TavilyClient

load_dotenv(find_dotenv())

api_key = os.getenv("TAVILY_API_KEY")
if not api_key:
    raise ValueError("TAVILY_API_KEY is missing from .env")

client = TavilyClient(api_key=api_key)

try:
    result = client.search(
        query="official Erasmus Mundus Joint Masters scholarship 2027",
        search_depth="basic",
        max_results=3,
        topic="general",
    )
    print(result)
except Exception as e:
    print(f"Search failed: {type(e).__name__}: {e}")
