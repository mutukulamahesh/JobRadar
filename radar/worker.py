"""Background worker: ticks the supervisor workflow and serves manual run requests from the dashboard.

python -m radar.worker
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from datetime import timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import delete, select

from radar.config import DATA_DIR, load_config
from radar.db import session_scope
from radar.models import AgentRun, RunRequest, ToolCall, WorkflowRun, utcnow

log = logging.getLogger("radar.worker")
_run_lock = threading.Lock()  # never run two cycles at once


def _cycle(trigger: str, forced: list[str] | None = None, request_id: int | None = None) -> None:
    from radar.graph import run_cycle

    if not _run_lock.acquire(blocking=False):
        log.info("cycle already running; skipping %s tick", trigger)
        if request_id:  # put the manual request back in the queue instead of losing it
            with session_scope() as s:
                s.get(RunRequest, request_id).status = "pending"
        return
    try:
        out = run_cycle(trigger=trigger, forced_agents=forced)
        log.info("workflow #%s done in %ss", out["workflow_run_id"], out["seconds"])
        if request_id:
            with session_scope() as s:
                rr = s.get(RunRequest, request_id)
                rr.status, rr.workflow_run_id = "done", out["workflow_run_id"]
    except Exception:  # noqa: BLE001 - keep the worker alive
        log.exception("cycle failed")
        if request_id:
            with session_scope() as s:
                s.get(RunRequest, request_id).status = "failed"
    finally:
        _run_lock.release()


def tick() -> None:
    _cycle("schedule")


def poll_requests() -> None:
    with session_scope() as s:
        rr = s.scalars(select(RunRequest).where(RunRequest.status == "pending").order_by(RunRequest.id)).first()
        if rr is None:
            return
        rr.status = "running"
        rid, agents = rr.id, list(rr.agents or [])
    _cycle("manual", agents, rid)


def recover_interrupted() -> int:
    """At startup nothing can be running: close runs left 'running' by a stopped/crashed worker."""
    now = utcnow()
    n = 0
    with session_scope() as s:
        for wr in s.scalars(select(WorkflowRun).where(WorkflowRun.status == "running")):
            wr.status, wr.ended_at = "failed", now
            wr.summary = ((wr.summary or "") + " | interrupted: worker stopped before the cycle finished")[:4000]
            n += 1
        for ar in s.scalars(select(AgentRun).where(AgentRun.status == "running")):
            ar.status, ar.ended_at = "failed", now
            ar.errors = (ar.errors or []) + ["interrupted: worker stopped"]
            ar.summary = ar.summary or "interrupted: worker stopped"
        for rr in s.scalars(select(RunRequest).where(RunRequest.status == "running")):
            rr.status = "pending"
    return n


def housekeeping() -> None:
    """Keep telemetry small: drop tool calls > 7 days, agent runs > 30 days, idle workflows > 2 days."""
    now = utcnow()
    with session_scope() as s:
        s.execute(delete(ToolCall).where(ToolCall.started_at < now - timedelta(days=7)))
        s.execute(delete(AgentRun).where(AgentRun.started_at < now - timedelta(days=30)))
        s.execute(delete(WorkflowRun).where(WorkflowRun.status == "idle", WorkflowRun.started_at < now - timedelta(days=2)))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(DATA_DIR / "worker.log", encoding="utf-8")])
    pid_dir = DATA_DIR / "pids"
    pid_dir.mkdir(parents=True, exist_ok=True)
    (pid_dir / "worker.pid").write_text(str(os.getpid()))
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is noise; failures still logged
    if (n := recover_interrupted()):
        log.warning("marked %s interrupted workflow run(s) as failed", n)
    cfg = load_config()
    sched = BlockingScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300})
    sched.add_job(tick, "interval", minutes=int(cfg["worker"].get("tick_minutes", 5)), next_run_time=utcnow_local())
    sched.add_job(poll_requests, "interval", seconds=int(cfg["worker"].get("run_request_poll_seconds", 10)))
    sched.add_job(housekeeping, "interval", hours=6)
    log.info("worker started (pid %s); tick every %s min", os.getpid(), cfg["worker"].get("tick_minutes", 5))
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("worker stopping")


def utcnow_local():
    from datetime import datetime

    return datetime.now() + timedelta(seconds=5)


if __name__ == "__main__":
    main()
