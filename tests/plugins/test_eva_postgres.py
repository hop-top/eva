"""Unit tests for eva-postgres adapter (no live DB required)."""
import json
import sys
import types
import pytest
from datetime import datetime
from unittest.mock import MagicMock, patch

# Stub psycopg2 so import doesn't fail without the C extension
try:
    import psycopg2  # noqa: F401  (real driver wins; other test modules need it)
except ImportError:
    sys.modules.setdefault("psycopg2", types.ModuleType("psycopg2"))


def test_adapter_imports():
    from eva_postgres.adapter import PostgresStorageAdapter
    assert PostgresStorageAdapter is not None


def test_adapter_init_stores_url():
    with patch("eva_postgres.adapter.create_engine") as mock_eng:
        mock_eng.return_value = MagicMock()
        from eva_postgres.adapter import PostgresStorageAdapter
        PostgresStorageAdapter(url="postgresql://fake/db")
        mock_eng.assert_called_once()
        (engine_url,), _ = mock_eng.call_args
        assert str(engine_url) == "postgresql+psycopg2://fake/db"


def test_run_record_model_exists():
    from eva_postgres.adapter import RunRecord
    assert RunRecord.__tablename__ == "eva_runs"
