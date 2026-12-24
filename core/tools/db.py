from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
import difflib
import re
from typing import Any
from sqlalchemy import select, text


try:
    from core.db import SessionLocal, engine
    from core.model import Scholarship
    from core.schemas import ScholarshipCreate
except ImportError:
    from db import SessionLocal, engine
    from model import Scholarship
    from schemas import ScholarshipCreate

# Unique 64-bit integer identifier for the scholarship agent pipeline advisory lock
SCHOLARSHIP_RUNNER_LOCK_ID = 884729103


def _warn_if_transaction_pooler() -> None:
    try:
        url = getattr(engine, "url", None)
        if url is None:
            return
        port = getattr(url, "port", None)
        host = (getattr(url, "host", None) or "").lower()
        if port == 6543 or ("pooler" in host and port == 6543):
            print(
                "[Lock] WARNING: Database connection uses port 6543 (Supabase transaction-pooling mode). "
                "Session advisory locks are unreliable in transaction-pooling mode; "
                "use the session-mode pooler (port 5432) or a direct connection instead."
            )
    except Exception:
        pass


@contextmanager
def acquire_run_lock():
    """
    Acquire a PostgreSQL session-level advisory lock to guarantee only one
    autonomous agent cycle runs at any given moment across all deployment targets
    (GitHub Actions, Cloud Run Jobs, or manual invocations).

    If the lock cannot be acquired immediately (another process is currently running),
    it yields False. If acquired, yields True and automatically unlocks on exit.
    """
    _warn_if_transaction_pooler()
    conn = None
    has_lock = False
    yield_value = True
    try:
        conn = engine.connect()
        lock_acquired = conn.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": SCHOLARSHIP_RUNNER_LOCK_ID},
        ).scalar()
        conn.commit()
        has_lock = bool(lock_acquired)
        yield_value = has_lock
    except Exception as e:
        print(f"[Lock] Advisory lock check encountered an error: {e}. Proceeding with fail-open safety.")
        yield_value = True

    try:
        yield yield_value
    finally:
        if conn is not None:
            if has_lock:
                try:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": SCHOLARSHIP_RUNNER_LOCK_ID},
                    )
                    conn.commit()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass


def ensure_schema_compatibility():
    """Ensure Supabase columns are widened to TEXT, ai_guidance exists, and scholarship_attempts exists."""
    with SessionLocal() as session:
        try:
            session.execute(text("""
                ALTER TABLE scholarships
                  ALTER COLUMN host_country TYPE TEXT,
                  ALTER COLUMN minimum_cgpa TYPE TEXT,
                  ALTER COLUMN age_limit TYPE TEXT,
                  ALTER COLUMN award_duration TYPE TEXT,
                  ALTER COLUMN deadline_timezone TYPE TEXT,
                  ALTER COLUMN name TYPE TEXT,
                  ALTER COLUMN provider TYPE TEXT;
                ALTER TABLE scholarships
                  ADD COLUMN IF NOT EXISTS ai_guidance JSONB;
            """))
            session.commit()
        except Exception:
            session.rollback()

        try:
            session.execute(text("""
                CREATE TABLE IF NOT EXISTS scholarship_attempts (
                  normalized_name TEXT PRIMARY KEY,
                  fail_count INTEGER NOT NULL DEFAULT 0,
                  last_failed_at TIMESTAMPTZ
                );
            """))
            session.commit()
        except Exception:
            session.rollback()


def normalize_name(name: str) -> str:
    """Normalize a scholarship name for deduplication matching."""
    cleaned = re.sub(r"\(.*?\)", "", name)  # Remove parentheticals like (United Kingdom)
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", "", cleaned)  # Remove punctuation
    return " ".join(cleaned.lower().split())


def record_failure(name: str) -> None:
    """Best-effort upsert incrementing fail_count and updating last_failed_at."""
    norm = normalize_name(name)
    if not norm:
        return
    try:
        with SessionLocal() as session:
            session.execute(
                text("""
                    INSERT INTO scholarship_attempts (normalized_name, fail_count, last_failed_at)
                    VALUES (:norm, 1, :now)
                    ON CONFLICT (normalized_name) DO UPDATE SET
                      fail_count = scholarship_attempts.fail_count + 1,
                      last_failed_at = EXCLUDED.last_failed_at
                """),
                {"norm": norm, "now": datetime.now(timezone.utc)},
            )
            session.commit()
    except Exception as e:
        print(f"[DB] Warning: could not record failure for '{name}': {type(e).__name__}: {e}")


def clear_failure(name: str) -> None:
    """Best-effort delete of a scholarship's failure tracking row after success."""
    norm = normalize_name(name)
    if not norm:
        return
    try:
        with SessionLocal() as session:
            session.execute(
                text("DELETE FROM scholarship_attempts WHERE normalized_name = :norm"),
                {"norm": norm},
            )
            session.commit()
    except Exception as e:
        print(f"[DB] Warning: could not clear failure for '{name}': {type(e).__name__}: {e}")


def _get_attempt_records() -> dict[str, tuple[int, datetime | None]]:
    """Best-effort fetch of persisted per-item failure counts and timestamps."""
    try:
        with SessionLocal() as session:
            rows = session.execute(
                text("SELECT normalized_name, fail_count, last_failed_at FROM scholarship_attempts")
            ).all()
            records: dict[str, tuple[int, datetime | None]] = {}
            for row in rows:
                norm = row[0]
                fail_count = int(row[1] or 0)
                last_failed_at = row[2]
                if last_failed_at is not None and last_failed_at.tzinfo is None:
                    last_failed_at = last_failed_at.replace(tzinfo=timezone.utc)
                records[norm] = (fail_count, last_failed_at)
            return records
    except Exception as e:
        print(f"[DB] Warning: could not read scholarship_attempts: {type(e).__name__}: {e}")
        return {}


def _find_existing_match(norm: str, existing_norm_map: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """
    Match a normalized catalog name against existing records in strict priority order:
    (a) exact normalized equality
    (b) whole-token subset where the smaller name has at least 3 tokens
    (c) difflib SequenceMatcher ratio >= 0.9
    """
    if not norm:
        return None

    # (a) Exact normalized equality
    if norm in existing_norm_map:
        return existing_norm_map[norm]

    # (b) Whole-token subset where the smaller name has at least 3 tokens
    norm_tokens = set(norm.split())
    for ex_norm, ex_rec in existing_norm_map.items():
        ex_tokens = set(ex_norm.split())
        smaller, larger = (
            (norm_tokens, ex_tokens) if len(norm_tokens) <= len(ex_tokens) else (ex_tokens, norm_tokens)
        )
        if len(smaller) >= 3 and smaller.issubset(larger):
            return ex_rec

    # (c) Near-duplicate fuzzy match (ratio >= 0.9)
    for ex_norm, ex_rec in existing_norm_map.items():
        if difflib.SequenceMatcher(None, norm, ex_norm).ratio() >= 0.9:
            return ex_rec

    return None


def get_existing_scholarships() -> list[dict[str, Any]]:
    """Retrieve all existing scholarships from Supabase."""
    ensure_schema_compatibility()
    with SessionLocal() as session:
        query = select(
            Scholarship.id,
            Scholarship.name,
            Scholarship.official_url,
            Scholarship.last_verified_at,
        )
        results = session.execute(query).all()
        return [
            {
                "id": row.id,
                "name": row.name,
                "official_url": row.official_url,
                "last_verified_at": row.last_verified_at,
                "normalized_name": normalize_name(row.name),
            }
            for row in results
        ]


def select_daily_batch(catalog_items: list[str], limit: int = 5) -> list[dict[str, Any]]:
    """
    Given a list of scholarships from the online Google Doc, select today's batch:
    1. Unindexed scholarships (not in DB) get highest priority, skipping items in failure cooldown
       and ordering remaining new items by fail_count ascending (preserving catalog order on ties).
    2. If fewer than `limit` new items exist, the oldest verified records are selected to refresh.
    """
    existing_records = get_existing_scholarships()
    existing_norm_map = {r["normalized_name"]: r for r in existing_records}
    attempts = _get_attempt_records()
    now_utc = datetime.now(timezone.utc)

    new_candidates: list[tuple[int, int, dict[str, Any]]] = []
    old_items: list[dict[str, Any]] = []

    for catalog_idx, item in enumerate(catalog_items):
        norm = normalize_name(item)
        match = _find_existing_match(norm, existing_norm_map)

        if match is None:
            fail_count = 0
            attempt = attempts.get(norm)
            if attempt is not None:
                fail_count, last_failed_at = attempt
                if fail_count > 0 and last_failed_at is not None:
                    cooldown = min(timedelta(hours=24 * fail_count), timedelta(days=7))
                    if now_utc - last_failed_at < cooldown:
                        continue
            new_candidates.append((
                fail_count,
                catalog_idx,
                {
                    "target_name": item,
                    "is_new": True,
                    "last_verified_at": None,
                    "official_url": None,
                },
            ))
        else:
            old_items.append({
                "target_name": item,
                "is_new": False,
                "last_verified_at": match["last_verified_at"],
                "official_url": match["official_url"],
            })

    new_candidates.sort(key=lambda entry: (entry[0], entry[1]))
    new_items = [entry[2] for entry in new_candidates]

    # Sort existing by oldest last_verified_at (None first, then oldest datetime)
    old_items.sort(key=lambda x: x["last_verified_at"] or datetime.min.replace(tzinfo=timezone.utc))

    selected = new_items[:limit]
    remaining = limit - len(selected)

    if remaining > 0:
        selected.extend(old_items[:remaining])

    return selected


def save_or_update_scholarship(data: ScholarshipCreate) -> dict[str, Any]:
    """
    Safely insert or update a validated Scholarship record in Supabase.
    - If official_url matches an existing record: updates fields and refreshes last_verified_at.
    - If new: creates a new row with last_verified_at = now().
    """
    with SessionLocal() as session:
        target_url = str(data.official_url) if data.official_url else None
        existing: Scholarship | None = None

        if target_url:
            query = select(Scholarship).where(Scholarship.official_url == target_url)
            existing = session.execute(query).scalars().first()

        now_utc = datetime.now(timezone.utc)

        # Dump Pydantic schema to dict
        dumped = data.model_dump()
        dumped["last_verified_at"] = now_utc
        if target_url:
            dumped["official_url"] = target_url

        if existing:
            # Update existing record
            for key, val in dumped.items():
                if val is not None:
                    setattr(existing, key, val)
            session.commit()
            session.refresh(existing)
            return {
                "status": "updated",
                "id": existing.id,
                "name": existing.name,
                "official_url": existing.official_url,
                "last_verified_at": existing.last_verified_at,
            }
        else:
            # Insert new record
            new_scholarship = Scholarship(**dumped)
            session.add(new_scholarship)
            session.commit()
            session.refresh(new_scholarship)
            return {
                "status": "created",
                "id": new_scholarship.id,
                "name": new_scholarship.name,
                "official_url": new_scholarship.official_url,
                "last_verified_at": new_scholarship.last_verified_at,
            }
