"""Worker robustness: interrupted runs are closed at startup; busy worker re-queues manual requests."""

from __future__ import annotations

from radar import worker
from radar.db import session_scope
from radar.models import AgentRun, RunRequest, WorkflowRun


def test_recover_interrupted_closes_running_rows():
    with session_scope() as s:
        wr = WorkflowRun(workflow="discovery_cycle", trigger="schedule")
        s.add(wr)
        s.flush()
        s.add(AgentRun(workflow_run_id=wr.id, agent="career_monitoring", task="t"))
        s.add(RunRequest(agents=[], status="running"))
    assert worker.recover_interrupted() == 1
    with session_scope() as s:
        assert s.query(WorkflowRun).one().status == "failed"
        ar = s.query(AgentRun).one()
        assert ar.status == "failed" and ar.ended_at is not None and "interrupted" in ar.errors[-1]
        assert s.query(RunRequest).one().status == "pending"


def test_manual_request_requeued_when_cycle_busy():
    with session_scope() as s:
        s.add(RunRequest(agents=[]))
    worker._run_lock.acquire()
    try:
        worker.poll_requests()
    finally:
        worker._run_lock.release()
    with session_scope() as s:
        assert s.query(RunRequest).one().status == "pending"
