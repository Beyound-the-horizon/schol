class QuotaExhausted(Exception):
    """Raised when the Gemini API reports quota exhaustion (HTTP 429 / RESOURCE_EXHAUSTED)."""


class ModelUnavailable(Exception):
    """Raised when Gemini 5xx / UNAVAILABLE persists after retries and fallback."""


class SearchProviderUnavailable(Exception):
    """Raised when the search provider cannot serve the batch (auth, quota, forbidden, CDN block)."""
