"""SQLite knowledge base engine (WAL mode so the worker and the dashboard can share it)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from radar.config import DATA_DIR

_engine: Engine | None = None
_Session: sessionmaker | None = None


def db_url() -> str:
    return os.environ.get("RADAR_DB_URL", f"sqlite:///{(DATA_DIR / 'radar.db').as_posix()}")


def get_engine() -> Engine:
    global _engine, _Session
    if _engine is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(db_url(), connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(_engine, "connect")
        def _pragmas(dbapi_conn, _):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        from radar import models  # noqa: F401  (register tables)

        models.Base.metadata.create_all(_engine)
        _add_missing_columns(_engine, models.Base.metadata)
        _migrate_values(_engine)
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def _add_missing_columns(engine: Engine, metadata) -> list[str]:
    """Additive schema migration: create_all() never alters existing tables, so new nullable/defaulted
    columns are added with ALTER TABLE. Never drops or changes existing columns."""
    added = []
    with engine.begin() as conn:
        for table in metadata.sorted_tables:
            have = {r[1] for r in conn.exec_driver_sql(f'PRAGMA table_info("{table.name}")')}
            if not have:
                continue
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                default = getattr(col.default, "arg", None)
                if isinstance(default, bool):
                    ddl += f" DEFAULT {int(default)}"
                elif isinstance(default, (int, float)):
                    ddl += f" DEFAULT {default}"
                elif isinstance(default, str):
                    ddl += " DEFAULT '" + default.replace("'", "''") + "'"
                conn.exec_driver_sql(ddl)
                added.append(f"{table.name}.{col.name}")
    return added


LEGACY_AVAILABILITY = {  # value before D-17 -> (value, note)
    "live_ats": ("open_confirmed", "in the employer's ATS feed"),
    "link_live": ("link_accessible", "page loaded; not confirmed open"),
    "link_blocked": ("unknown", "site blocks automated checks"),
    "dead": ("closed", "application link no longer works"),
    "unchecked": ("unknown", "not checked yet"),
}


def _migrate_values(engine: Engine) -> None:
    """Idempotent value migrations for databases written by earlier versions."""
    with engine.begin() as conn:
        have = {r[1] for r in conn.exec_driver_sql('PRAGMA table_info("job")')}
        if "availability" not in have:
            return
        for old, (new, note) in LEGACY_AVAILABILITY.items():
            conn.exec_driver_sql("UPDATE job SET availability = ?, availability_note = coalesce(availability_note, ?) "
                                 "WHERE availability = ?", (new, note, old))
        conn.exec_driver_sql("UPDATE job SET availability = 'unknown', availability_note = 'not checked yet' "
                             "WHERE availability IS NULL")
        # a job is verified only with confirmed-open availability (D-17)
        conn.exec_driver_sql("UPDATE job SET verification_status = 'needs_review' "
                             "WHERE verification_status = 'verified' AND availability != 'open_confirmed'")


def reset_engine() -> None:
    """Used by tests to point at a fresh database."""
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _Session is not None
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
