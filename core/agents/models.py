import os

DEFAULT_PRIMARY_MODEL = "gemini-2.5-flash"
DEFAULT_FALLBACK_MODEL = "gemini-2.5-flash-lite"


def get_primary_model() -> str:
    value = (os.getenv("GEMINI_MODEL") or "").strip()
    return value or DEFAULT_PRIMARY_MODEL


def get_fallback_model() -> str:
    value = (os.getenv("GEMINI_FALLBACK_MODEL") or "").strip()
    return value or DEFAULT_FALLBACK_MODEL


def describe_models() -> str:
    primary_env = (os.getenv("GEMINI_MODEL") or "").strip()
    fallback_env = (os.getenv("GEMINI_FALLBACK_MODEL") or "").strip()
    primary = primary_env or DEFAULT_PRIMARY_MODEL
    fallback = fallback_env or DEFAULT_FALLBACK_MODEL
    primary_src = "env" if primary_env else "default"
    fallback_src = "env" if fallback_env else "default"
    return f"primary={primary} ({primary_src}), fallback={fallback} ({fallback_src})"
