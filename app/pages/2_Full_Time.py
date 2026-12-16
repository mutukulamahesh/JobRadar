import ui  # noqa: I001
import streamlit as st

ui.page("Full-time jobs", "🏢")
st.caption("Ranked with the full-time profile: skills, H-1B evidence (job text first, employer history second), freshness, "
           "employer fit, location, salary, stability. Employer history is historical, never a guarantee for a current job.")
ui.job_table(ui.load_jobs("fulltime"), "fulltime", track="fulltime")
