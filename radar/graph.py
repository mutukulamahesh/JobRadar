"""LangGraph orchestration.

discovery_cycle:  supervisor_plan --Send(parallel)--> {sponsor, startup, contract discovery}
                  --> career_monitoring (deferred join) --> data_verification
                  --(conditional)--> resume_matching --> opportunity_ranking --> application_writing
                  --> notification --> finalize

Workflow *state* is small (ids, counts, results). Knowledge lives in radar.db; checkpoints in checkpoints.db.
"""

from __future__ import annotations

import operator
import sqlite3
import time
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send

import radar.tools  # noqa: F401  (register tools)
from radar.agents import AGENT_MODULES
from radar.agents.supervisor import DISCOVERY
from radar.config import DATA_DIR
from radar.db import session_scope
from radar.models import WorkflowRun, utcnow
from radar.runtime import AgentResult, run_agent


class CycleState(TypedDict, total=False):
    workflow_run_id: int
    trigger: str
    forced_agents: list[str]
    plan: list[str]
    agent_results: Annotated[list[dict], operator.add]
    new_company_ids: Annotated[list[int], operator.add]
    changed_job_ids: Annotated[list[int], operator.add]
    errors: Annotated[list[dict], operator.add]


def _to_update(r: AgentResult) -> dict:
    return {
        "agent_results": [r.model_dump(exclude={"new_company_ids", "changed_job_ids"})],
        "new_company_ids": r.new_company_ids,
        "changed_job_ids": r.changed_job_ids,
        "errors": [{"agent": r.agent, "error": e[:300]} for e in r.errors],
    }


def agent_node(name: str):
    mod = AGENT_MODULES[name]

    def node(state: CycleState) -> dict:
        if name not in (state.get("plan") or []):
            return {}
        res = run_agent(name, mod.ALLOWED_TOOLS, lambda ctx: mod.run(ctx, state),
                        workflow_run_id=state.get("workflow_run_id"), task=mod.PURPOSE,
                        input_summary={"trigger": state.get("trigger"), "changed_jobs_in": len(state.get("changed_job_ids") or []),
                                       "new_companies_in": len(state.get("new_company_ids") or [])})
        return _to_update(res)

    node.__name__ = name
    return node


def supervisor_plan(state: CycleState) -> Command:
    mod = AGENT_MODULES["supervisor"]
    res = run_agent("supervisor", mod.ALLOWED_TOOLS, lambda ctx: mod.run(ctx, state),
                    workflow_run_id=state.get("workflow_run_id"), task="plan cycle",
                    input_summary={"trigger": state.get("trigger"), "forced": state.get("forced_agents")})
    plan = res.metrics.get("plan", []) if res.status == "success" else []
    with session_scope() as s:
        wr = s.get(WorkflowRun, state["workflow_run_id"])
        wr.plan, wr.plan_reasons = plan, res.metrics.get("reasons", {})
    update = {**_to_update(res), "plan": plan}
    discovery = [a for a in plan if a in DISCOVERY]
    if discovery:
        # Parallel fan-out: each Send runs the node with the given state, in the same superstep.
        payload = {**state, "plan": plan, "agent_results": [], "new_company_ids": [], "changed_job_ids": [], "errors": []}
        return Command(update=update, goto=[Send(a, payload) for a in discovery])
    return Command(update=update, goto="career_monitoring")


def route_after_verification(state: CycleState) -> str:
    ver = next((r for r in reversed(state.get("agent_results") or []) if r["agent"] == "data_verification"), None)
    to_score = (ver or {}).get("metrics", {}).get("to_score", 0)
    forced = set(state.get("forced_agents") or [])
    if to_score or forced & {"resume_matching", "opportunity_ranking"}:
        return "resume_matching"  # something changed -> match, rank, then notify
    if "notification" in (state.get("plan") or []):
        return "notification"  # nothing new to score, but pending alerts/digest may still be due
    return "supervisor_finalize"


def supervisor_finalize(state: CycleState) -> dict:
    results = state.get("agent_results") or []
    work = [r for r in results if r["agent"] != "supervisor"]
    statuses = {r["status"] for r in work}
    if not work:
        status = "idle"
    elif statuses <= {"failed"}:
        status = "failed"
    elif "failed" in statuses or "partial" in statuses:
        status = "partial"
    else:
        status = "success"
    summary = " | ".join(f"{r['agent']}: {r['summary']}" for r in work)[:4000]
    with session_scope() as s:
        wr = s.get(WorkflowRun, state["workflow_run_id"])
        wr.status, wr.summary, wr.ended_at = status, summary, utcnow()
        wr.duration_ms = int((wr.ended_at - wr.started_at).total_seconds() * 1000)
    return {}


def build_cycle_graph():
    g = StateGraph(CycleState)
    g.add_node("supervisor_plan", supervisor_plan, destinations=tuple(DISCOVERY) + ("career_monitoring",))
    for name in DISCOVERY:
        g.add_node(name, agent_node(name))
        g.add_edge(name, "career_monitoring")
    g.add_node("career_monitoring", agent_node("career_monitoring"), defer=True)  # join: waits for all branches
    for name in ("data_verification", "resume_matching", "opportunity_ranking", "application_writing", "notification"):
        g.add_node(name, agent_node(name))
    g.add_node("supervisor_finalize", supervisor_finalize)
    g.add_edge(START, "supervisor_plan")
    g.add_edge("career_monitoring", "data_verification")
    g.add_conditional_edges("data_verification", route_after_verification, ["resume_matching", "notification", "supervisor_finalize"])
    g.add_edge("resume_matching", "opportunity_ranking")
    g.add_edge("opportunity_ranking", "application_writing")
    g.add_edge("application_writing", "notification")
    g.add_edge("notification", "supervisor_finalize")
    g.add_edge("supervisor_finalize", END)
    return g


def checkpointer() -> SqliteSaver:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATA_DIR / "checkpoints.db"), check_same_thread=False, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    return SqliteSaver(conn)


def run_cycle(trigger: str = "schedule", forced_agents: list[str] | None = None) -> dict:
    with session_scope() as s:
        wr = WorkflowRun(workflow="discovery_cycle", trigger=trigger)
        s.add(wr)
        s.flush()
        wid = wr.id
        # unique even if radar.db is reset while checkpoints.db survives (ids restart at 1)
        thread = f"cycle-{wid}-{wr.started_at:%Y%m%dT%H%M%S%f}"
    app = build_cycle_graph().compile(checkpointer=checkpointer())
    t0 = time.perf_counter()
    cfg = {"configurable": {"thread_id": thread}, "recursion_limit": 50}
    try:
        final = app.invoke({"workflow_run_id": wid, "trigger": trigger, "forced_agents": forced_agents or [],
                            "agent_results": [], "new_company_ids": [], "changed_job_ids": [], "errors": []}, cfg)
    except Exception as exc:
        with session_scope() as s:
            wr = s.get(WorkflowRun, wid)
            wr.status, wr.summary, wr.ended_at = "failed", f"orchestration error: {exc}"[:2000], utcnow()
        raise
    return {"workflow_run_id": wid, "seconds": round(time.perf_counter() - t0, 1),
            "results": [(r["agent"], r["status"], r["summary"]) for r in final.get("agent_results", [])]}
