"""Shared helpers for agents: due-checks and small KB tools used by several agents."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from radar.db import session_scope
from radar.models import Company, GovFile, utcnow
from radar.runtime import tool


def is_due(last_success: datetime | None, interval_minutes: int, failures: int = 0) -> tuple[bool, str]:
    if last_success is None:
        return True, "never run"
    # failed sources back off exponentially (max 6h) so a broken source can't hog every tick
    backoff = min(360, interval_minutes * (2 ** min(failures, 4))) if failures else interval_minutes
    due_at = last_success + timedelta(minutes=backoff)
    if utcnow() >= due_at:
        return True, f"interval {backoff}m elapsed"
    return False, f"next in {int((due_at - utcnow()).total_seconds() // 60)}m"


@tool("kb.update_company", category="kb", description="Set fields on a company", log_calls=False)
def update_company(ctx, company_id: int, fields: dict) -> None:
    with session_scope() as s:
        c = s.get(Company, company_id)
        for k, v in fields.items():
            if hasattr(c, k):
                setattr(c, k, v)


@tool("kb.gov_known_hashes", category="kb", description="Hashes of already processed government files", log_calls=False)
def gov_known_hashes(ctx) -> list[str]:
    with session_scope() as s:
        return [h for (h,) in s.execute(select(GovFile.sha256))]


@tool("kb.record_gov_file", category="kb", description="Record a government file ingestion outcome", log_calls=False)
def record_gov_file(ctx, **fields) -> None:
    with session_scope() as s:
        s.add(GovFile(**fields))
