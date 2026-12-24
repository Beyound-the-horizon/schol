class QuotaExhausted(Exception):
    """Raised when the Gemini API reports quota exhaustion (HTTP 429 / RESOURCE_EXHAUSTED)."""
