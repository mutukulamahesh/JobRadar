"""Shared helpers for agents: due-checks and small KB tools used by several agents."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select

from radar.db import session_scope
from radar.models import Company, GovFile, utcnow
from radar.runtime import tool


BREAKER_THRESHOLD = 5          # consecutive failures that open the circuit
BREAKER_BASE_COOLDOWN_MIN = 120  # first open period; doubles per further failure
BREAKER_MAX_COOLDOWN_MIN = 24 * 60


def circuit_state(failures: int, last_run: datetime | None, now: datetime | None = None) -> tuple[str, datetime | None]:
    """closed (healthy or few failures) | open (cooling down) | half_open (cooldown over: one trial allowed)."""
    if failures < BREAKER_THRESHOLD or last_run is None:
        return "closed", None
    cooldown = min(BREAKER_MAX_COOLDOWN_MIN, BREAKER_BASE_COOLDOWN_MIN * 2 ** (failures - BREAKER_THRESHOLD))
    retry_at = last_run + timedelta(minutes=cooldown)
    return ("half_open" if (now or utcnow()) >= retry_at else "open"), retry_at


def is_due(last_success: datetime | None, interval_minutes: int, failures: int = 0,
           last_run: datetime | None = None) -> tuple[bool, str]:
    """Due-check for a source. Failures back off from the *last attempt* (not the last success), so a
    source that has never succeeded is not retried on every tick; repeated failures open a circuit."""
    now = utcnow()
    if failures:
        state, retry_at = circuit_state(failures, last_run, now)
        if state == "open":
            return False, f"circuit open after {failures} failures; trial in {int((retry_at - now).total_seconds() // 60)}m"
        if state == "half_open":
            return True, f"circuit half-open: trial run after {failures} failures"
        if last_run is not None:
            backoff = min(360, interval_minutes * (2 ** min(failures, 4)))
            due_at = last_run + timedelta(minutes=backoff)
            if now < due_at:
                return False, f"retry in {int((due_at - now).total_seconds() // 60)}m (failure {failures})"
            return True, f"retry after {backoff}m backoff (failure {failures})"
    if last_success is None:
        return True, "never run"
    due_at = last_success + timedelta(minutes=interval_minutes)
    if now >= due_at:
        return True, f"interval {interval_minutes}m elapsed"
    return False, f"next in {int((due_at - now).total_seconds() // 60)}m"


def source_due(st: dict, interval_minutes: int) -> tuple[bool, str]:
    return is_due(st.get("last_success_at"), interval_minutes, st.get("consecutive_failures") or 0, st.get("last_run_at"))


@tool("kb.update_company", category="kb", description="Set fields on a company; rescore its jobs if ranking inputs changed", log_calls=False)
def update_company(ctx, company_id: int, fields: dict) -> dict:
    from radar.tools.kb import RANKING_FIELDS, mark_company_jobs_for_rescoring

    with session_scope() as s:
        c = s.get(Company, company_id)
        changed = [k for k, v in fields.items() if hasattr(c, k) and getattr(c, k) != v]
        for k in changed:
            setattr(c, k, fields[k])
        n = mark_company_jobs_for_rescoring(s, [company_id]) if set(changed) & RANKING_FIELDS else 0
    return {"changed": changed, "jobs_marked": n}


GOV_MAX_ATTEMPTS = 3


@tool("kb.gov_known_hashes", category="kb", description="Hashes of government files that need no (re)processing", log_calls=False)
def gov_known_hashes(ctx) -> list[str]:
    """Ingested/skipped files are done. Failed files are retried automatically up to GOV_MAX_ATTEMPTS,
    and again whenever the user clicks Retry (retry_requested)."""
    with session_scope() as s:
        out = []
        for g in s.scalars(select(GovFile)):
            if g.status == "failed" and (g.retry_requested or (g.attempts or 1) < GOV_MAX_ATTEMPTS):
                continue
            if g.status == "processing" and (g.updated_at is None or utcnow() - g.updated_at > timedelta(hours=1)):
                continue  # interrupted import (worker stopped mid-file): safe to redo
            if g.status == "ingested" and g.retry_requested:
                continue  # user asked to re-import
            out.append(g.sha256)
        return out


@tool("kb.record_gov_file", category="kb", description="Create/update a government file's import record", log_calls=False)
def record_gov_file(ctx, *, sha256: str, **fields) -> dict:
    with session_scope() as s:
        g = s.scalars(select(GovFile).where(GovFile.sha256 == sha256)).first()
        if g is None:
            g = GovFile(sha256=sha256, attempts=1, **fields)
            s.add(g)
        else:
            if fields.get("status") == "processing" and fields.get("stage") == "converting":
                g.attempts = (g.attempts or 1) + (1 if g.status in ("failed", "processing") else 0)
                g.retry_requested = False
            for k, v in fields.items():
                setattr(g, k, v)
        g.updated_at = utcnow()
        s.flush()
        return {"id": g.id, "attempts": g.attempts}
