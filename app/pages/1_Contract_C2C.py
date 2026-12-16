import ui  # noqa: I001
import streamlit as st
from datetime import datetime

from radar.tools.sources import inbox_dir

ui.page("Contract / C2C jobs", "🤝")
st.caption("Ranked with the contract profile: skills, freshness, location, hourly rate, arrangement (C2C preferred). "
           "Full-time sponsorship criteria are not applied here.")
ui.job_table(ui.load_jobs("contract"), "contract", track="contract")

st.divider()
st.subheader("Add requirements from email / recruiters / job alerts")
st.caption("Paste a recruiter requirement or alert email, or drop .eml/.txt files into "
           f"`{inbox_dir()}`. The Contract Discovery agent parses rate, duration, C2C/W-2, location and contact.")
with st.form("paste"):
    subject = st.text_input("Subject (optional)")
    body = st.text_area("Email / requirement text", height=220)
    if st.form_submit_button("Add to inbox") and body.strip():
        p = inbox_dir() / f"pasted_{datetime.now():%Y%m%d_%H%M%S}.txt"
        p.write_text(f"Subject: {subject}\n{body}", encoding="utf-8")
        with ui.session_scope() as s:
            from radar.models import RunRequest

            s.add(RunRequest(agents=["contract_discovery", "data_verification", "resume_matching", "opportunity_ranking"]))
        st.success("Saved. A contract-discovery run was requested; refresh in a few seconds.")
