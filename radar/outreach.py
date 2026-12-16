"""Application & Outreach Agent: a human-in-the-loop LangGraph workflow.

draft_outreach -> await_approval (interrupt) -> save_decision
The graph pauses at interrupt(); the dashboard later resumes it with Command(resume={...}).
Nothing is ever sent automatically: 'approved' means ready for *you* to send.
Drafts only use facts from the job record and your profile's matched skills (no invented experience).
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select

from radar.config import load_config
from radar.db import session_scope
from radar.graph import checkpointer
from radar.models import Application, ApplicationEvent, Job, JobMatch, OutreachDraft, utcnow


class OutreachState(TypedDict, total=False):
    application_id: int
    channel: str
    draft_id: int
    draft_text: str
    decision: str
    final_text: str


def _facts(application_id: int) -> dict:
    cfg = load_config()
    with session_scope() as s:
        app = s.get(Application, application_id)
        job = s.get(Job, app.job_id)
        profile = app.profile or job.best_profile
        m = s.scalars(select(JobMatch).where(JobMatch.job_id == job.id, JobMatch.profile == profile)).first()
        return {"title": job.title, "company": job.company_name, "track": job.track, "arrangement": job.arrangement,
                "contact": job.contact_name, "matched": (m.matched_skills if m else [])[:5],
                "profile_label": cfg.get("profiles", {}).get(profile, {}).get("label", profile or "my background"),
                "apply_url": job.apply_url}


def render_template(f: dict, channel: str) -> str:
    skills = ", ".join(s.replace("_", " ") for s in f["matched"]) or "the core requirements"
    hello = f"Hi {f['contact'].split()[0]}," if f.get("contact") else "Hello,"
    if channel == "linkedin":
        return (f"{hello} I saw the {f['title']} role at {f['company']}. My background as a {f['profile_label']} "
                f"lines up well ({skills}). Would you be open to a quick chat about the role?")
    if f["track"] == "contract":
        arr = {"c2c": "on a C2C basis", "c2h": "contract-to-hire"}.get(f["arrangement"], "")
        return (f"{hello}\n\nI'm interested in the {f['title']} requirement {arr}. I bring hands-on experience in {skills}.\n\n"
                f"Could you share the rate, duration and end-client details? I'm available for a call at your convenience.\n\n"
                f"Resume attached.\n\nThanks,\n[Your name]\n[Phone]")
    return (f"{hello}\n\nI'm writing about the {f['title']} position at {f['company']}. As a {f['profile_label']}, "
            f"I have direct experience with {skills}, which the role emphasizes.\n\n"
            f"I'm currently on an H-1B (transfer of an existing, cap-counted visa; no lottery needed). "
            f"I'd welcome a conversation about how I can contribute.\n\nBest regards,\n[Your name]\n[Phone] | [LinkedIn]")


def draft_outreach(state: OutreachState) -> dict:
    f = _facts(state["application_id"])
    text = render_template(f, state.get("channel", "email"))
    with session_scope() as s:
        d = OutreachDraft(application_id=state["application_id"], channel=state.get("channel", "email"), body=text,
                          status="pending_approval", thread_id=thread_id(state["application_id"], state.get("channel", "email")))
        s.add(d)
        s.flush()
        return {"draft_id": d.id, "draft_text": text}


def await_approval(state: OutreachState) -> dict:
    # Execution stops here; the checkpoint is saved; the UI shows the draft and resumes with the decision.
    decision = interrupt({"draft_id": state["draft_id"], "draft_text": state["draft_text"],
                          "question": "Approve, edit, or reject this draft?"})
    return {"decision": decision.get("decision", "reject"), "final_text": decision.get("text") or state["draft_text"]}


def save_decision(state: OutreachState) -> dict:
    with session_scope() as s:
        d = s.get(OutreachDraft, state["draft_id"])
        d.status = "approved" if state["decision"] == "approve" else "rejected"
        d.body, d.decided_at = state["final_text"], utcnow()
        if d.status == "approved":
            app = s.get(Application, state["application_id"])
            if app.status in ("shortlisted", "discovered"):
                s.add(ApplicationEvent(application_id=app.id, from_status=app.status, to_status="application_prepared",
                                       note=f"{d.channel} draft approved"))
                app.status = "application_prepared"
    return {}


def build_outreach_graph():
    g = StateGraph(OutreachState)
    g.add_node("draft_outreach", draft_outreach)
    g.add_node("await_approval", await_approval)
    g.add_node("save_decision", save_decision)
    g.add_edge(START, "draft_outreach")
    g.add_edge("draft_outreach", "await_approval")
    g.add_edge("await_approval", "save_decision")
    g.add_edge("save_decision", END)
    return g.compile(checkpointer=checkpointer())


def thread_id(application_id: int, channel: str) -> str:
    """Includes the application's creation time so a reset knowledge base never resumes an old checkpoint."""
    with session_scope() as s:
        app = s.get(Application, application_id)
        stamp = f"{app.created_at:%Y%m%dT%H%M%S%f}" if app and app.created_at else "0"
    return f"outreach-{application_id}-{channel}-{stamp}"


def start_outreach(application_id: int, channel: str = "email") -> dict:
    app = build_outreach_graph()
    cfg = {"configurable": {"thread_id": thread_id(application_id, channel)}}
    result = app.invoke({"application_id": application_id, "channel": channel}, cfg)
    return {"interrupt": [i.value for i in result.get("__interrupt__", [])]}


def resume_outreach(application_id: int, channel: str, decision: str, text: str | None = None) -> dict:
    app = build_outreach_graph()
    cfg = {"configurable": {"thread_id": thread_id(application_id, channel)}}
    app.invoke(Command(resume={"decision": decision, "text": text}), cfg)
    return {"ok": True}
