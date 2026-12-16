"""Agent runtime: allowlist enforcement, handoff validation, telemetry."""

from __future__ import annotations

import pytest

from radar.db import session_scope
from radar.models import AgentRun, ToolCall
from radar.runtime import TOOL_REGISTRY, AgentContext, AgentResult, ToolNotPermitted, run_agent, tool


@tool("test.echo", category="test", description="echo for tests")
def _echo(ctx, x):
    return {"x": x}


@tool("test.boom", category="test", description="always fails")
def _boom(ctx):
    raise RuntimeError("source down")


@tool("test.quiet", category="test", description="aggregated only", log_calls=False)
def _quiet(ctx):
    return 1


def test_allowlist_blocks_unlisted_tool():
    ctx = AgentContext(agent="a", allowed_tools=["test.echo"])
    assert ctx.call("test.echo", 1) == {"x": 1}
    with pytest.raises(ToolNotPermitted):
        ctx.call("test.boom")


def test_allowlist_wildcards():
    ctx = AgentContext(agent="a", allowed_tools=["test.*"])
    assert ctx.is_allowed("test.boom")
    assert not ctx.is_allowed("kb.upsert_job")


def test_unknown_tool_is_an_error():
    ctx = AgentContext(agent="a", allowed_tools=["*"])
    with pytest.raises(KeyError):
        ctx.call("does.not.exist")


def test_registry_has_core_tools():
    import radar.tools  # noqa: F401 - registers tools
    import radar.agents  # noqa: F401

    for name in ("kb.upsert_job", "kb.upsert_company", "yc.fetch_hiring", "hn.fetch_thread", "email.parse_file",
                 "careers.scan_website", "gov.convert_file", "verify.process", "match.score_pending", "rank.score_pending",
                 "ats.greenhouse.fetch_jobs", "ats.lever.fetch_jobs", "ats.ashby.fetch_jobs"):
        assert name in TOOL_REGISTRY, name


def test_run_agent_records_telemetry_and_tool_rows():
    def body(ctx):
        ctx.call("test.echo", 5)
        for _ in range(3):
            ctx.call("test.quiet")
        try:
            ctx.call("test.boom")
        except RuntimeError:
            pass
        return AgentResult(agent="t", status="partial", summary="one tool failed", errors=["boom"], jobs_discovered=2)

    res = run_agent("t", ["test.*"], body, workflow_run_id=None, task="test")
    assert res.status == "partial"
    with session_scope() as s:
        run = s.query(AgentRun).one()
        assert run.status == "partial" and run.jobs_discovered == 2 and run.tool_calls == 5
        assert run.ended_at is not None and run.duration_ms is not None
        stats = run.output_summary["tool_stats"]
        assert stats["test.quiet"]["calls"] == 3 and stats["test.boom"]["failures"] == 1
        rows = s.query(ToolCall).order_by(ToolCall.id).all()
        # log_calls=False tools are aggregated, not written row by row
        assert [r.tool for r in rows] == ["test.echo", "test.boom"]
        assert rows[1].status == "failed" and "source down" in rows[1].error


def test_run_agent_never_raises_and_marks_failed():
    def body(ctx):
        raise ValueError("bad input")

    res = run_agent("t", [], body, workflow_run_id=None, task="test")
    assert res.status == "failed" and "bad input" in res.summary
    with session_scope() as s:
        assert s.query(AgentRun).one().status == "failed"


def test_invalid_handoff_is_rejected():
    class Bogus(AgentResult):
        pass

    def body(ctx):
        r = Bogus(agent="t", status="success", summary="x")
        r.status = "great"  # bypasses validation on assignment; run_agent re-validates at handoff
        return r

    res = run_agent("t", [], body, workflow_run_id=None, task="test")
    assert res.status == "failed"


def test_permission_violation_inside_agent_fails_the_run():
    res = run_agent("t", ["test.echo"], lambda ctx: ctx.call("test.boom"), workflow_run_id=None, task="test")
    assert res.status == "failed" and "ToolNotPermitted" in res.summary
