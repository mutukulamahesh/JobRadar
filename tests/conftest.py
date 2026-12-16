"""Test isolation: every test session gets its own data dir; every test gets a fresh SQLite DB.

RADAR_DATA_DIR must be set *before* radar is imported, because several modules bind paths
(gov inbox, email inbox, digests) at import time.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_SESSION_DIR = Path(tempfile.mkdtemp(prefix="radar_test_"))
os.environ["RADAR_DATA_DIR"] = str(_SESSION_DIR)
# deterministic config for tests: no desktop toasts, no email
(_SESSION_DIR / "settings.override.yaml").write_text(
    "notifications:\n  desktop: false\n  email: false\n", encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from radar import db  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_URL", f"sqlite:///{(tmp_path / 'radar.db').as_posix()}")
    db.reset_engine()
    yield tmp_path
    db.reset_engine()


@pytest.fixture
def data_dir() -> Path:
    return _SESSION_DIR
