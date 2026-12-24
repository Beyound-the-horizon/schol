import contextlib
from datetime import datetime, timedelta, timezone
import io
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:pass@localhost:5432/postgres")

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.tools import db as tools_db


def _rec(rec_id: int, name: str, last_verified_at: datetime | None) -> dict:
    return {
        "id": rec_id,
        "name": name,
        "official_url": f"https://example{rec_id}.org",
        "last_verified_at": last_verified_at,
        "normalized_name": tools_db.normalize_name(name),
    }


# ------------------------------------------------------------ Fix 9: matching

def test_select_daily_batch_matching_rules_and_ordering() -> None:
    t1 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 1, tzinfo=timezone.utc)
    existing = [
        _rec(1, "Erasmus Mundus Joint Masters", t2),
        _rec(2, "Commonwealth Masters Scholarship Global Award", t1),
        _rec(3, "Gates Cambridge Postgraduate Scholarship", None),
        _rec(4, "Fulbright Foreign Student Program", t2),
    ]
    catalog = [
        "Erasmus",                                          # short 1-token -> MUST NOT match
        "Gates Cambridge",                                  # 2-token subset, ratio < 0.9 -> MUST NOT match
        "Commonwealth Masters Scholarship",                 # 3-token subset -> MATCH (#2, t1)
        "Fulbright Foreign Student Programme",              # ratio >= 0.9 -> MATCH (#4, t2)
        "Erasmus Mundus Joint Masters",                     # exact match -> MATCH (#1, t2)
        "Gates Cambridge Postgraduate Scholarship",         # exact match -> MATCH (#3, None)
    ]

    with (
        patch.object(tools_db, "get_existing_scholarships", return_value=existing),
        patch.object(tools_db, "_get_attempt_records", return_value={}),
    ):
        selected = tools_db.select_daily_batch(catalog, limit=6)

    assert [s["target_name"] for s in selected] == [
        "Erasmus",
        "Gates Cambridge",
        "Gates Cambridge Postgraduate Scholarship",
        "Commonwealth Masters Scholarship",
        "Fulbright Foreign Student Programme",
        "Erasmus Mundus Joint Masters",
    ]
    assert [s["is_new"] for s in selected] == [True, True, False, False, False, False]


# ------------------------------------------------------------ Fix 7: cooldown

def test_select_daily_batch_failure_cooldown_and_ordering() -> None:
    now = datetime.now(timezone.utc)
    catalog = [
        "Cooldown Active",       # fail_count=1, failed 1h ago -> skip (cooldown 24h)
        "Fail Count Two",        # fail_count=2, failed 3d ago -> eligible (cooldown 48h)
        "Fresh Item A",          # fail_count=0 -> first
        "Capped Seven Day Skip", # fail_count=10, failed 6d ago -> skip (cooldown capped at 7d)
        "Capped Seven Day Pass", # fail_count=10, failed 8d ago -> eligible
        "Fresh Item B",          # fail_count=0 -> second
    ]
    attempts = {
        tools_db.normalize_name("Cooldown Active"): (1, now - timedelta(hours=1)),
        tools_db.normalize_name("Fail Count Two"): (2, now - timedelta(days=3)),
        tools_db.normalize_name("Capped Seven Day Skip"): (10, now - timedelta(days=6)),
        tools_db.normalize_name("Capped Seven Day Pass"): (10, now - timedelta(days=8)),
    }

    with (
        patch.object(tools_db, "get_existing_scholarships", return_value=[]),
        patch.object(tools_db, "_get_attempt_records", return_value=attempts),
    ):
        selected = tools_db.select_daily_batch(catalog, limit=10)

    assert [s["target_name"] for s in selected] == [
        "Fresh Item A",
        "Fresh Item B",
        "Fail Count Two",
        "Capped Seven Day Pass",
    ]


def test_select_daily_batch_attempts_query_failure_falls_back() -> None:
    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    mock_session.__exit__.return_value = False
    mock_session.execute.side_effect = RuntimeError("table scholarship_attempts does not exist")

    with (
        patch.object(tools_db, "SessionLocal", return_value=mock_session),
        patch.object(tools_db, "get_existing_scholarships", return_value=[]),
    ):
        selected = tools_db.select_daily_batch(["Alpha", "Beta"], limit=5)

    assert [s["target_name"] for s in selected] == ["Alpha", "Beta"]


def test_record_and_clear_failure_never_raise() -> None:
    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    mock_session.__exit__.return_value = False
    mock_session.execute.side_effect = RuntimeError("db offline")

    with patch.object(tools_db, "SessionLocal", return_value=mock_session):
        tools_db.record_failure("Some Scholarship")
        tools_db.clear_failure("Some Scholarship")


# ------------------------------------------------------------ Fix 6: run lock

def test_acquire_run_lock_propagates_body_exception_and_unlocks() -> None:
    conn = MagicMock()
    conn.execute.return_value.scalar.return_value = True
    fake_engine = MagicMock()
    fake_engine.url = SimpleNamespace(port=5432, host="aws-0-eu-west-1.pooler.supabase.com")
    fake_engine.connect.return_value = conn

    boom = KeyError("body boom")
    stdout = io.StringIO()
    with (
        patch.object(tools_db, "engine", fake_engine),
        contextlib.redirect_stdout(stdout),
    ):
        try:
            with tools_db.acquire_run_lock() as acquired:
                assert acquired is True
                raise boom
        except KeyError as exc:
            assert exc is boom
        else:
            raise AssertionError("Expected original exception to propagate")

    assert "Advisory lock check encountered an error" not in stdout.getvalue()
    assert "WARNING" not in stdout.getvalue()
    sql_calls = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert any("pg_try_advisory_lock" in s for s in sql_calls)
    assert any("pg_advisory_unlock" in s for s in sql_calls)
    conn.close.assert_called_once()


def test_acquire_run_lock_fail_open_on_acquisition_error() -> None:
    fake_engine = MagicMock()
    fake_engine.url = SimpleNamespace(port=5432, host="localhost")
    fake_engine.connect.side_effect = RuntimeError("connection refused")
    stdout = io.StringIO()
    with (
        patch.object(tools_db, "engine", fake_engine),
        contextlib.redirect_stdout(stdout),
    ):
        with tools_db.acquire_run_lock() as acquired:
            assert acquired is True

    assert "Advisory lock check encountered an error" in stdout.getvalue()


def test_acquire_run_lock_busy_does_not_unlock_and_closes() -> None:
    conn = MagicMock()
    conn.execute.return_value.scalar.return_value = False
    fake_engine = MagicMock()
    fake_engine.url = SimpleNamespace(port=5432, host="localhost")
    fake_engine.connect.return_value = conn

    with patch.object(tools_db, "engine", fake_engine):
        with tools_db.acquire_run_lock() as acquired:
            assert acquired is False

    sql_calls = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert any("pg_try_advisory_lock" in s for s in sql_calls)
    assert not any("pg_advisory_unlock" in s for s in sql_calls)
    conn.close.assert_called_once()


def test_acquire_run_lock_warns_on_transaction_pooler_port_6543() -> None:
    conn = MagicMock()
    conn.execute.return_value.scalar.return_value = True
    fake_engine = MagicMock()
    fake_engine.url = SimpleNamespace(port=6543, host="aws-0-eu-west-1.pooler.supabase.com")
    fake_engine.connect.return_value = conn
    stdout = io.StringIO()

    with (
        patch.object(tools_db, "engine", fake_engine),
        contextlib.redirect_stdout(stdout),
    ):
        with tools_db.acquire_run_lock() as acquired:
            assert acquired is True

    out = stdout.getvalue()
    assert "[Lock] WARNING" in out
    assert "6543" in out


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"[PASS] {name}")
