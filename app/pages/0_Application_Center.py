"""Application Center: the daily view. Why each QA job is (or is not) ready, drafts to approve, progress.

Nothing sends email on its own. An approved draft can be sent yourself (copy the text, attach the resume, then
"Mark as sent"), or, once sending is authorized and turned on in Settings → Sending, with "Send now" after you
confirm it. A dry run checks everything without sending. Mode C (automatic sending) is not available.
"""

import ui  # noqa: I001
import re

import pandas as pd
import streamlit as st
from sqlalchemy import select

from radar.config import DATA_DIR, load_config, save_override
from radar.models import Application, ApplicationEvent, Job, OutreachDraft, Resume, utcnow
from radar.tools.applications import CATEGORIES, center_rows, own_addresses, presend_check, recipient
from radar.tools import gmail_send
from radar.tools.compose import title_status

ui.page("Application Center", "🎯")
cfg = load_config()
acfg = cfg.get("application") or {}


def run_writer() -> dict:
    from radar.agents import application_writing as aw
    from radar.runtime import run_agent

    res = run_agent(aw.NAME, aw.ALLOWED_TOOLS, lambda c: aw.run(c, {}), workflow_run_id=None, task="manual: Application Center")
    return res.metrics


def ensure_app(s, job_id: int) -> Application:
    app = s.scalars(select(Application).where(Application.job_id == job_id)).first()
    if app is None:
        job = s.get(Job, job_id)
        app = Application(job_id=job_id, status="shortlisted", profile=job.best_profile, mode=acfg.get("mode"),
                          requirement_key=job.requirement_key)
        s.add(app)
        s.flush()
        s.add(ApplicationEvent(application_id=app.id, from_status=None, to_status="shortlisted", note="Application Center"))
    return app


def set_status(app_id: int, to: str, note: str | None = None, **fields) -> None:
    with ui.session_scope() as s:
        a = s.get(Application, app_id)
        s.add(ApplicationEvent(application_id=a.id, from_status=a.status, to_status=to, note=note))
        a.status = to
        for k, v in fields.items():
            setattr(a, k, v)


def add_to_list(key: str, value: str) -> None:
    cur = list((cfg.get("exclusions") or {}).get(key) or [])
    if value and value.lower() not in {x.lower() for x in cur}:
        save_override({"exclusions": {key: cur + [value]}})
    from radar.tools import exclusions

    exclusions.apply_all(load_config())


# ---------------------------------------------------------------- header: mode + automation controls
mode = acfg.get("mode", "approval")
paused = bool(acfg.get("paused"))
h1, h2, h3 = st.columns([3, 1, 1])
h1.markdown(f"**Mode:** {'B: approval (drafts wait for you)' if mode == 'approval' else 'A: manual (no automatic drafts)'}"
            f" · automatic drafting **{'paused' if paused else 'on'}** · sending: **never automatic** (you send approved drafts yourself)"
            f" · language model: **{(cfg.get('llm') or {}).get('provider', 'none')}** (deterministic templates)")
if h2.button("Resume automation" if paused else "Pause automation"):
    save_override({"application": {"paused": not paused}})
    st.rerun()
if h3.button("Generate drafts now", type="primary", disabled=mode != "approval" or paused):
    m = run_writer()
    st.success(f"{m.get('drafted', 0)} drafts created" + (f", {m['refused']} refused ({m.get('refused_reasons')})" if m.get("refused") else "")
               + (f" · {m['skipped']}" if m.get("skipped") else ""))

# ---------------------------------------------------------------- sending status + emergency stop
snd = gmail_send.status(cfg)
g1, g2 = st.columns([5, 1])
g1.markdown(f"**Sending:** {snd['mode']} · {snd['authorization']} · sent or pending in the last 24 h: "
            f"**{snd['used_24h']}/{snd['daily_limit']}**" + (f" · :red[**STOPPED**: {snd['stop']}]" if snd["stop"] else ""))
if snd["stop"]:
    if g2.button("Release emergency stop"):
        gmail_send.set_emergency_stop(False)
        st.rerun()
elif g2.button("🛑 Emergency stop", help="Blocks every send immediately, including one being checked right now."):
    gmail_send.set_emergency_stop(True)
    st.rerun()


def uncertain_attempts() -> list[dict]:
    from radar.models import SendAttempt

    with ui.session_scope() as s:
        q = select(SendAttempt).where(SendAttempt.dry_run.is_(False), SendAttempt.status.in_(("uncertain", "claimed")))
        return [{"id": x.id, "application_id": x.application_id, "recipient": x.recipient, "subject": x.subject,
                 "created_at": x.created_at, "error": x.error} for x in s.scalars(q.order_by(SendAttempt.id))]


for ua in uncertain_attempts():
    with st.container(border=True):
        st.warning(f"Send result unknown (attempt {ua['id']}, {ua['created_at']:%Y-%m-%d %H:%M}): to `{ua['recipient']}` · "
                   f"**{ua['subject']}** · {ua['error'] or 'in progress or interrupted'}. It is never retried automatically; "
                   "a new send for this application is blocked until you resolve it.")
        u1, u2, u3, _ = st.columns([1, 1, 1, 3])
        if u1.button("Check Gmail", key=f"rec_{ua['id']}"):
            try:
                res = gmail_send.reconcile(ua["id"], cfg)
                (st.success if res == "sent" else st.info)("Found in Gmail: recorded as sent." if res == "sent" else
                                                           "Not found in the thread yet. Check your Sent folder.")
            except Exception as e:  # noqa: BLE001
                st.error(f"Could not check Gmail: {e}")
        if u2.button("It was sent", key=f"yes_{ua['id']}"):
            gmail_send.resolve(ua["id"], True)
            st.rerun()
        if u3.button("It was not sent", key=f"no_{ua['id']}"):
            gmail_send.resolve(ua["id"], False)
            st.rerun()

rows = center_rows(cfg)
df = pd.DataFrame(rows)
if df.empty:
    st.info("No QA opportunities yet. They appear here after the next discovery cycle.")
    st.stop()
counts = df["category"].value_counts()
mc = st.columns(len(CATEGORIES))
for c, (k, label) in zip(mc, CATEGORIES.items()):
    c.metric(label, int(counts.get(k, 0)))

resumes = {r["id"]: r for r in ui.q("SELECT id, label, filename, profile, active, version, file_path, sha256 FROM resume").to_dict("records")}
active_resumes = {i: r for i, r in resumes.items() if r["active"] != 0}
if not active_resumes:
    st.warning("No active resume: upload your resumes in Settings → Resumes.")

tabs = st.tabs([f"{label} ({int(counts.get(k, 0))})" for k, label in CATEGORIES.items()])
selected: int | None = None
for tab, (cat, label) in zip(tabs, CATEGORIES.items()):
    with tab:
        part = df[df["category"] == cat].sort_values("score", ascending=False, na_position="last")
        if part.empty:
            st.caption("Nothing here.")
            continue
        view = part.assign(why=part["reasons"].map(lambda r: " · ".join(r)),
                           resume_label=part["resume"].fillna("-"),
                           recipient=part["recipient"].fillna(part["channel"].map({"portal": "(employer portal)"})))
        ev = st.dataframe(
            view[["score", "title", "company", "track", "resume_label", "resume_confidence", "recipient", "draft_status", "why"]],
            hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key=f"cat_{cat}", height=330,
            column_config={"score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f"),
                           "resume_label": "Resume", "resume_confidence": "Confidence", "draft_status": "Draft",
                           "why": st.column_config.TextColumn("Why", width="large")})
        if ev and ev.selection and ev.selection.rows:
            selected = int(view.iloc[ev.selection.rows[0]]["job_id"])

if selected is None:
    st.caption("Select a row to see why it is (not) ready and to act on it.")
    st.stop()

# ---------------------------------------------------------------- detail panel
row = df[df["job_id"] == selected].iloc[0]
st.divider()
st.subheader(f"{row['title']} · {row['company']}")
st.markdown(f"**{CATEGORIES[row['category']]}**")
for r in row["reasons"]:
    st.markdown(f"- {r}")

with ui.session_scope() as s:
    job = s.get(Job, selected)
    app = s.scalars(select(Application).where(Application.job_id == selected)).first()
    draft = s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == app.id).order_by(OutreachDraft.id.desc())).first() if app else None
    j = {k: getattr(job, k) for k in ("resume_reason", "resume_matched", "resume_missing", "resume_recommendation", "resume_confidence",
                                       "resume_score", "contact_email", "track", "company_name", "title")}
    a = {k: getattr(app, k) for k in ("id", "status", "resume_id", "reject_reason")} if app else None
    d = {k: getattr(draft, k) for k in ("id", "status", "body", "subject", "recipient", "checks", "resume_id",
                                         "attach_resume")} if draft else None
    sender = (job.mail_meta or {}).get("from_email")
    rec = recipient(job, cfg, own_addresses(cfg, s), app)
    title_now, title_problem = title_status(job.title or "", (job.mail_meta or {}).get("subject"), app.confirmed_title if app else None)


def redraft_if_pending() -> None:
    if d and d["status"] == "pending_approval" and a:
        from radar.outreach import DraftRefused, start_outreach

        try:
            start_outreach(a["id"], "email")
        except DraftRefused as e:
            st.error(str(e))

c1, c2 = st.columns(2)
with c1:
    st.markdown("**Resume selection**")
    st.markdown(f"{j['resume_recommendation'] or '-'} · confidence {j['resume_confidence'] or '-'} · score "
                f"{j['resume_score'] if j['resume_score'] is not None else '-'}\n\n{j['resume_reason'] or ''}")
    st.caption("Matched: " + (", ".join(j["resume_matched"] or []) or "-") + " · Missing: " + (", ".join(j["resume_missing"] or []) or "-"))
    if active_resumes:
        cur = (a or {}).get("resume_id") or row["resume_id"]
        ids = list(active_resumes)
        pick = st.selectbox("Change resume", ids, index=ids.index(cur) if cur in ids else 0,
                            format_func=lambda i: f"{active_resumes[i]['label'] or active_resumes[i]['filename']} (v{active_resumes[i]['version'] or 1})")
        if st.button("Use this resume"):
            with ui.session_scope() as s:
                ensure_app(s, selected).resume_id = int(pick)
            if d and d["status"] == "pending_approval":
                from radar.outreach import DraftRefused, start_outreach

                try:
                    start_outreach(a["id"], "email")
                except DraftRefused as e:
                    st.error(str(e))
            st.rerun()
with c2:
    st.markdown("**Actions**")
    b1, b2, b3 = st.columns(3)
    if b1.button("Block company"):
        add_to_list("blocked_companies", j["company_name"])
        st.success(f"Blocked “{j['company_name']}”: it is now hidden and never drafted.")
    if b2.button("Block sender", disabled=not (sender or j["contact_email"])):
        add_to_list("blocked_senders", sender or j["contact_email"])
        st.success(f"Blocked {sender or j['contact_email']}.")
    if b3.button("Generate draft", disabled=row["channel"] != "email" or bool(d and d["status"] == "pending_approval")):
        from radar.outreach import DraftRefused, start_outreach

        with ui.session_scope() as s:
            app_id = ensure_app(s, selected).id
        try:
            start_outreach(app_id, "email")
            st.rerun()
        except DraftRefused as e:
            st.error(f"No draft: {e}")
    with st.expander("Reject this opportunity (with a reason)"):
        reason = st.selectbox("Reason", ["not a QA role", "pay too low", "location / onsite", "W-2 only / arrangement",
                                         "duplicate requirement", "company", "seniority mismatch", "other"])
        note = st.text_input("Note (optional)")
        hide_similar = st.checkbox("Also hide similar titles in future", help="Adds this title (without seniority words) to "
                                   "Settings → Roles & keywords → title_excludes. Reversible there.")
        block_co = st.checkbox("Also block this company")
        if st.button("Reject", type="primary"):
            with ui.session_scope() as s:
                ap = ensure_app(s, selected)
                s.add(ApplicationEvent(application_id=ap.id, from_status=ap.status, to_status="rejected", note=f"{reason}: {note}"))
                ap.status, ap.reject_reason = "rejected", f"{reason}" + (f": {note}" if note else "")
                for dr in s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == ap.id, OutreachDraft.status == "pending_approval")):
                    dr.status, dr.decided_at = "rejected", utcnow()
            if hide_similar:
                from radar.tools.scoring import core_title

                pat = r"\b" + r"\s+".join(re.escape(w) for w in core_title(j["title"]).split()) + r"\b"
                if pat != r"\b\b":
                    save_override({"title_excludes": list(cfg.get("title_excludes") or []) + [pat]})
            if block_co:
                add_to_list("blocked_companies", j["company_name"])
            st.success("Rejected; your reason is recorded" + (" and the preference saved." if hide_similar or block_co else "."))
    if a and a["status"] in ("applied", "recruiter_contacted", "recruiter_responded", "screening"):
        r1, r2 = st.columns(2)
        if r1.button("Recruiter responded"):
            set_status(a["id"], "recruiter_responded", responded_at=utcnow())
            st.rerun()
        when = r2.date_input("Interview date", value=None)
        if r2.button("Interview scheduled") and when:
            set_status(a["id"], "interview", interview_at=pd.Timestamp(when).to_pydatetime())
            st.rerun()

if row["channel"] == "email":
    st.markdown("**Recipient and title** (uncertain or conflicting values need your confirmation)")
    k1, k2 = st.columns(2)
    with k1:
        st.caption(f"{'OK' if rec['ok'] else 'Needs confirmation'}: {rec['reason']}")
        cands = rec.get("candidates") or []
        if cands:
            cur = rec.get("email") if rec.get("email") in cands else cands[0]
            to_pick = st.selectbox("Send to", cands, index=cands.index(cur), key=f"rcpt_{selected}")
            if st.button("Confirm recipient"):
                with ui.session_scope() as s:
                    ap = ensure_app(s, selected)
                    ap.recipient_email, ap.recipient_source = to_pick, "confirmed"
                redraft_if_pending()
                st.rerun()
    with k2:
        st.caption(f"{'OK' if not title_problem else 'Needs confirmation'}: {title_problem or 'title used in the email'}")
        new_title = st.text_input("Job title for the email", title_now or "", key=f"title_{selected}")
        if st.button("Confirm title", disabled=not new_title.strip()):
            with ui.session_scope() as s:
                ensure_app(s, selected).confirmed_title = new_title.strip()[:300]
            redraft_if_pending()
            st.rerun()

st.markdown("**Draft**")
if d is None:
    st.caption("No draft yet." if row["channel"] == "email" else "Employer portal: apply on the website with the selected resume, "
               "then mark it applied in Applications.")
else:
    st.markdown(f"To: `{d['recipient'] or '-'}` · Subject: **{d['subject'] or '-'}** · status `{d['status']}`")
    fails = [f"{k}: {v['detail']}" for k, v in (d["checks"] or {}).items() if not v.get("ok")]
    if fails:
        st.warning("Checks to fix: " + "; ".join(fails))
    else:
        st.caption("All checks passed: " + ", ".join((d["checks"] or {}).keys()))
    if d["status"] == "pending_approval":
        from radar.outreach import resume_outreach

        txt = st.text_area("Edit before approving", d["body"], height=240, key=f"draft_{d['id']}")
        x1, x2, _ = st.columns([1, 1, 4])
        if x1.button("Approve", type="primary"):
            resume_outreach(a["id"], "email", "approve", txt)
            st.rerun()
        if x2.button("Reject draft"):
            resume_outreach(a["id"], "email", "reject", None)
            st.rerun()
    else:
        st.code(d["body"], language=None)
    rid = d["resume_id"] or (a or {}).get("resume_id")
    rf = resumes.get(rid)
    attach = d["attach_resume"] is not False
    st.markdown("**Attachment:** " + (f"resume `{rf['filename']}`" if attach and rf else
                                      "none: this is a clarification email (C2C not stated). You can attach the resume yourself."))
    if d["status"] == "pending_approval":
        want = st.checkbox("Attach the resume to this email", value=attach, key=f"attach_{d['id']}",
                           help="Clarification emails go without a resume by default. If you attach it, adjust the text.")
        if want != attach:
            from radar.tools.compose import P_ATTACHED

            with ui.session_scope() as s:
                dr = s.get(OutreachDraft, d["id"])
                body = dr.body.split("\n", 1)[1] if dr.body.lower().startswith(("hi ", "hello")) else dr.body
                ok = bool(P_ATTACHED.search(body)) == want
                dr.attach_resume = want
                dr.checks = {**(dr.checks or {}), "attachment_matches_text": {
                    "ok": ok, "detail": "ok" if ok else ("a resume will be attached but the text does not say so" if want
                                                         else "the text says a resume is attached but none will be")}}
            st.rerun()
    if rf and rf.get("file_path") and (DATA_DIR / rf["file_path"]).exists():
        st.download_button(f"Download resume to attach: {rf['filename']}", (DATA_DIR / rf["file_path"]).read_bytes(),
                           rf["filename"], key=f"att_{selected}")
    elif rid:
        st.error("The selected resume's file is missing from data/resumes: re-upload it in Settings → Resumes.")
    if d["status"] == "approved" and a and a["status"] not in ("applied", "recruiter_responded", "interview"):
        st.markdown("**Send**")
        live_ok = snd["mode"].startswith("live") and not snd["stop"]
        if st.button("Dry run (check everything, send nothing)", key=f"dry_{d['id']}"):
            try:
                out = gmail_send.send_application(a["id"], load_config(), dry_run=True)
                pv = out["preview"]
                st.code(f"From: {pv['from']}\nTo: {pv['to']}\nSubject: {pv['subject']}\nIn-Reply-To: {pv['in_reply_to'] or '-'}"
                        f"\nGmail thread: {pv['thread_id'] or '-'}\nAttachment: {pv['attachment'] or 'none'} ({pv['kind']})",
                        language=None)
                if out["would_send"]:
                    st.success("Dry run passed: this email could be sent. Nothing was sent.")
                else:
                    st.warning("Dry run found problems (nothing was sent): " + "; ".join(out["problems"]))
            except gmail_send.SendRefused as e:
                st.error("; ".join(e.problems))
        if live_ok:
            ok = st.checkbox("I reviewed the recipient, subject, text and attachment", key=f"conf_{d['id']}")
            if st.button("Send now", type="primary", disabled=not ok, key=f"send_{d['id']}"):
                try:
                    out = gmail_send.send_application(a["id"], load_config(), dry_run=False, confirmed_by_user=ok)
                    if out["status"] == "sent":
                        st.success("Sent. Recorded on the application.")
                    elif out["status"] == "uncertain":
                        st.warning("; ".join(out["problems"]))
                    else:
                        st.error("; ".join(out["problems"]))
                except gmail_send.SendRefused as e:
                    st.error("Not sent: " + "; ".join(e.problems))
        else:
            st.caption("Sending from the app is " + (snd["stop"] or snd["mode"]) + ". Turn it on in Settings → Sending "
                       "after authorizing; until then send it yourself and mark it below.")
        if st.button("Mark as sent (I sent it myself)", type="primary" if not live_ok else "secondary"):
            problems = presend_check(a["id"], load_config())
            if problems:
                st.error("Not recorded: " + "; ".join(problems))
            else:
                set_status(a["id"], "applied", note="sent manually from an approved draft", applied_at=utcnow())
                st.success("Recorded as applied.")
                st.rerun()

with st.expander("Full job details"):
    ui.job_detail(selected)
