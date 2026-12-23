"""Application & Outreach Agent: a human-in-the-loop LangGraph workflow.

draft_outreach -> await_approval (interrupt) -> save_decision
The graph pauses at interrupt(); the dashboard later resumes it with Command(resume={...}).
Nothing is ever sent automatically: 'approved' means ready for *you* to send.
Drafts come from radar/tools/compose.py: the job title, the arrangement / sponsorship situation and skills that
are in both the job and the selected resume (no invented experience). Excluded employers, ineligible jobs and
jobs without an active resume never get a draft (DraftRefused).
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select

from radar.config import load_config
from radar.db import session_scope
from radar.graph import checkpointer
from radar.models import Application, ApplicationEvent, Job, OutreachDraft, Resume, utcnow


class OutreachState(TypedDict, total=False):
    application_id: int
    thread_id: str
    channel: str
    draft_id: int
    draft_text: str
    decision: str
    final_text: str


class DraftRefused(ValueError):
    """Raised when a draft must not be created (excluded employer, no resume, unsafe recipient, ...)."""


def draft_inputs(application_id: int, cfg: dict) -> dict:
    """Facts for the composer, after the deterministic gates. Raises DraftRefused with the reason."""
    from radar.tools import exclusions
    from radar.tools.applications import own_addresses, recipient

    with session_scope() as s:
        app = s.get(Application, application_id)
        job = s.get(Job, app.job_id)
        ex = exclusions.check(exclusions.job_dict(job), cfg)
        if ex.status == "excluded":
            raise DraftRefused(f"excluded: {ex.reason}")
        if ex.status == "review":
            raise DraftRefused(f"possible excluded employer, review first: {ex.reason}")
        if job.eligibility_blocker:
            raise DraftRefused(f"ineligible: {job.eligibility_blocker}")
        if job.track == "contract" and job.c2c_status == "excluded":
            raise DraftRefused("C2C not accepted (W-2 only)")
        rid = app.resume_id or job.resume_id
        r = s.get(Resume, rid) if rid else None
        if r is None or r.active is False:
            raise DraftRefused("no active resume selected for this job")
        rec = recipient(job, cfg, own_addresses(cfg, s), app)
        if rec["channel"] == "portal":
            raise DraftRefused(rec["reason"])
        matched = sorted(set(job.skills or []) & set(r.skills or []))
        return {"job": {"id": job.id, "title": job.title, "track": job.track, "arrangement": job.arrangement,
                        "c2c_status": job.c2c_status, "sponsorship_status": job.sponsorship_status, "workplace": job.workplace,
                        "is_dfw": job.is_dfw, "mail_meta": dict(job.mail_meta or {}), "matched": matched,
                        "confirmed_title": app.confirmed_title, "text": job.description_text or ""},
                "resume": {"id": r.id, "label": r.label or r.filename, "skills": list(r.skills or [])},
                "recipient": rec}


def draft_outreach(state: OutreachState) -> dict:
    from radar.tools.compose import compose

    cfg = load_config()
    f = draft_inputs(state["application_id"], cfg)
    out = compose(f["job"], f["resume"], {"email": f["recipient"].get("email"), "name": f["recipient"].get("name")}, cfg)
    checks = {**out["checks"], "recipient": {"ok": bool(f["recipient"]["ok"]), "detail": f["recipient"]["reason"]}}
    with session_scope() as s:
        d = OutreachDraft(application_id=state["application_id"], channel=state.get("channel", "email"), body=out["body"],
                          status="pending_approval", thread_id=state.get("thread_id") or thread_id(state["application_id"], state.get("channel", "email")),
                          method="compose_v1", subject=out["subject"], recipient=f["recipient"].get("email"),
                          resume_id=f["resume"]["id"], checks=checks, attach_resume=bool(out["attach_resume"]))
        s.add(d)
        app = s.get(Application, state["application_id"])
        app.subject, app.recipient_email = out["subject"], f["recipient"].get("email")
        app.recipient_name, app.recipient_source = f["recipient"].get("name"), f["recipient"].get("source")
        # app.resume_id stays as is: it records only *your* choice (the draft keeps the resume it used)
        s.flush()
        return {"draft_id": d.id, "draft_text": out["body"]}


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


def thread_id(application_id: int, channel: str, attempt: int | None = None) -> str:
    """Includes the application's creation time so a reset knowledge base never resumes an old checkpoint, and
    the draft attempt so a re-draft (other resume, edited sentences) starts a fresh approval thread."""
    with session_scope() as s:
        app = s.get(Application, application_id)
        stamp = f"{app.created_at:%Y%m%dT%H%M%S%f}" if app and app.created_at else "0"
        if attempt is None:
            attempt = len(s.scalars(select(OutreachDraft.id).where(OutreachDraft.application_id == application_id,
                                                                   OutreachDraft.channel == channel)).all())
    return f"outreach-{application_id}-{channel}-{stamp}" + (f"-{attempt}" if attempt else "")


def start_outreach(application_id: int, channel: str = "email") -> dict:
    """Draft (pending approval) for an application. A still-pending draft is superseded (marked rejected)."""
    with session_scope() as s:
        for d in s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == application_id,
                                                        OutreachDraft.channel == channel,
                                                        OutreachDraft.status == "pending_approval")):
            d.status, d.decided_at = "superseded", utcnow()
    app = build_outreach_graph()
    cfg = {"configurable": {"thread_id": thread_id(application_id, channel)}}
    result = app.invoke({"application_id": application_id, "channel": channel, "thread_id": cfg["configurable"]["thread_id"]}, cfg)
    return {"interrupt": [i.value for i in result.get("__interrupt__", [])]}


def resume_outreach(application_id: int, channel: str, decision: str, text: str | None = None) -> dict:
    with session_scope() as s:
        d = s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == application_id, OutreachDraft.channel == channel,
                                                  OutreachDraft.status == "pending_approval").order_by(OutreachDraft.id.desc())).first()
        tid = d.thread_id if d else thread_id(application_id, channel)
    app = build_outreach_graph()
    app.invoke(Command(resume={"decision": decision, "text": text}), {"configurable": {"thread_id": tid}})
    return {"ok": True}
