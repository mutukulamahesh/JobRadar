import ui  # noqa: I001
import pandas as pd
import streamlit as st
from sqlalchemy import select

from radar.models import Application, ApplicationEvent, OutreachDraft, utcnow
from radar.outreach import resume_outreach, start_outreach

ui.page("Applications & follow-ups", "📋")
st.caption("The **Application Center** is the daily view (readiness, drafts, resume choice). This page is the full tracker.")

apps = ui.q("""
  SELECT a.id, a.status, j.title, j.company_name AS company, j.track, a.profile AS resume, j.apply_url,
         a.applied_at, a.next_followup_at, a.notes, j.score, j.contact_email
  FROM application a JOIN job j ON j.id = a.job_id ORDER BY a.updated_at DESC""")
if apps.empty:
    st.info("No applications yet. Select jobs in any opportunities table and press **Shortlist**.")
    st.stop()

counts = apps["status"].value_counts()
cols = st.columns(len(ui.APP_STATUSES))
for c, stt in zip(cols, ui.APP_STATUSES):
    c.metric(stt.replace("_", " "), int(counts.get(stt, 0)))

due = apps[pd.to_datetime(apps["next_followup_at"]).fillna(pd.Timestamp.max) <= pd.Timestamp.now("UTC").tz_localize(None)]
if not due.empty:
    st.warning(f"{len(due)} follow-up(s) due: " + "; ".join(f"{r.company} ({r.title})" for r in due.itertuples()))

st.subheader("Tracker (edit status, follow-up date, notes)")
apps["next_followup_at"] = pd.to_datetime(apps["next_followup_at"])
edited = st.data_editor(
    apps, hide_index=True, width="stretch", key="apps",
    disabled=["id", "title", "company", "track", "resume", "apply_url", "applied_at", "score", "contact_email"],
    column_config={"status": st.column_config.SelectboxColumn("Status", options=ui.APP_STATUSES, required=True),
                   "apply_url": st.column_config.LinkColumn("Apply", display_text="open ↗"),
                   "next_followup_at": st.column_config.DateColumn("Next follow-up")})
if st.button("Save changes", type="primary"):
    changed = 0
    with ui.session_scope() as s:
        for r in edited.itertuples():
            a = s.get(Application, int(r.id))
            fu = None if pd.isna(r.next_followup_at) else pd.to_datetime(r.next_followup_at).to_pydatetime()
            if a.status != r.status:
                s.add(ApplicationEvent(application_id=a.id, from_status=a.status, to_status=r.status))
                if r.status == "applied" and not a.applied_at:
                    a.applied_at = utcnow()
                a.status = r.status
                changed += 1
            a.next_followup_at, a.notes = fu, (r.notes if isinstance(r.notes, str) else None)
    st.success(f"Saved ({changed} status changes).")
    st.rerun()

st.divider()
st.subheader("Outreach drafts: human-in-the-loop")
st.caption("Generating a draft starts a LangGraph workflow that pauses at `interrupt()`. Your Approve/Reject resumes it from its "
           "SQLite checkpoint. Nothing is sent automatically, and drafts only use facts from the job and your matched skills.")
c1, c2, c3 = st.columns([3, 1, 1])
pick = c1.selectbox("Application", apps["id"].tolist(), format_func=lambda i: f"#{i} {apps.set_index('id').loc[i, 'company']} · {apps.set_index('id').loc[i, 'title']}")
channel = c2.selectbox("Channel", ["email", "linkedin"])
if c3.button("Generate draft"):
    with ui.session_scope() as s:
        exists = s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == int(pick), OutreachDraft.channel == channel,
                                                       OutreachDraft.status == "pending_approval")).first()
    if exists:
        st.info("A draft for this application/channel is already awaiting approval below.")
    else:
        from radar.outreach import DraftRefused

        try:
            out = start_outreach(int(pick), channel)
            st.success("Draft created; workflow paused awaiting your approval.")
        except DraftRefused as e:
            st.error(f"No draft: {e}")

drafts = ui.q("""SELECT d.id, d.application_id, d.channel, d.status, d.body, j.company_name, j.title
                 FROM outreach_draft d JOIN application a ON a.id = d.application_id JOIN job j ON j.id = a.job_id
                 ORDER BY d.id DESC LIMIT 30""")
for d in drafts.itertuples():
    with st.container(border=True):
        st.markdown(f"**{d.company_name} · {d.title}** · {d.channel} · `{d.status}`")
        if d.status == "pending_approval":
            txt = st.text_area("Edit before approving", d.body, height=200, key=f"d_{d.id}")
            a1, a2, _ = st.columns([1, 1, 4])
            if a1.button("Approve", key=f"ap_{d.id}", type="primary"):
                resume_outreach(int(d.application_id), d.channel, "approve", txt)
                st.rerun()
            if a2.button("Reject", key=f"rj_{d.id}"):
                resume_outreach(int(d.application_id), d.channel, "reject", None)
                st.rerun()
        else:
            st.code(d.body, language=None)
