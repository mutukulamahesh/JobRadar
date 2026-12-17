import ui  # noqa: I001
import pandas as pd
import streamlit as st

from radar.config import load_config
from radar.coverage import health, source_coverage
from radar.tools.mail import mail_status

ui.page("Source coverage", "🧭")
st.caption("Is every source being read, and is it producing actionable jobs? Computed from stored sync state and "
           "jobs only (no network, no email content). Counts are real values from this database; an empty cell "
           "means the measure does not apply to that source.")

cfg = load_config()
rows = source_coverage(cfg)
ICON = {"ok": "✅ ok", "warning": "⚠️ check", "failing": "❌ failing", "idle": "⏸️ disabled"}

# mailbox readiness first: the most common reason for missing jobs is a mailbox that is not connected
cols = st.columns(2)
for col, provider in zip(cols, ("gmail", "outlook")):
    s = mail_status(None, provider)
    with col.container(border=True):
        st.markdown(f"**{provider.title()}**: `{s['state']}`  \n<small>{s['detail']}</small>", unsafe_allow_html=True)

df = pd.DataFrame([{
    "Source": r["source"], "Health": ICON[health(r)],
    "Last successful sync": ui.fmt_ago(r["last_success_at"]) if r["last_success_at"] else "never",
    "Scope": r.get("scope", ""),
    "Listed (last sync)": r["messages_listed"], "Read (7 d)": r["messages_read_7d"],
    "Jobs found (7 d)": r.get("discovered_7d"), "Relevant open (unique)": r.get("relevant_open"),
    "Confirmed open": r.get("open_confirmed"), "C2C confirmed": r.get("c2c_confirmed"),
    "Pending": r["backlog"], "Failures": r["consecutive_failures"] or None,
    "Last error": (r["last_error"] or "")[:160],
} for r in rows])
st.dataframe(df, hide_index=True, use_container_width=True, column_config={
    "Pending": st.column_config.NumberColumn(help="Mailboxes: messages listed but not yet read (drained on the next runs). "
                                                  "Career boards: boards due for polling."),
    "Relevant open (unique)": st.column_config.NumberColumn(help="Open, primary (duplicates counted once), role-relevant."),
    "Confirmed open": st.column_config.NumberColumn(help="Availability confirmed by a fresh ATS feed or the posting page."),
})

problems = [r for r in rows if health(r) in ("failing", "warning") and r["enabled"]]
if problems:
    st.subheader("Needs attention")
    for r in problems:
        why = (f"{r['consecutive_failures']} consecutive failures: {r['last_error'] or 'no message'}" if r["consecutive_failures"]
               else "never synced successfully" if not r["last_success_at"]
               else f"{r['backlog']} messages still pending (drains automatically)" if r.get("backlog") and r["key"] in ("gmail", "outlook")
               else "no successful sync in the last 2 days")
        st.markdown(f"- **{r['source']}**: {why}")
st.caption("Relevant = a target role family was recognized. C2C confirmed = the posting explicitly allows corp-to-corp; "
           "conditional and unknown are not counted.")
