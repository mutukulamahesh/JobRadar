"""Opportunity Radar: Overview + All Opportunities.  Run: streamlit run app/Home.py"""

import ui  # noqa: I001
import streamlit as st

ui.page("Opportunity Radar")
st.page_link("pages/0_Application_Center.py", label="Application Center: your daily view (ready to apply, drafts, follow-ups)", icon="🎯")

m = ui.q("""
SELECT
 (SELECT count(*) FROM company) companies,
 (SELECT count(*) FROM company WHERE sponsor_status IN ('h1b_approvals','recent_lca','lca_history')) h1b_companies,
 (SELECT count(*) FROM company WHERE perm_history = 1) perm_companies,
 (SELECT count(*) FROM career_board WHERE enabled = 1) boards,
 (SELECT count(*) FROM company WHERE first_discovered_at >= datetime('now','-1 day')) new_companies,
 (SELECT count(*) FROM job WHERE status='open' AND is_primary=1 AND first_seen_at >= datetime('now','-1 day')) new_jobs,
 (SELECT count(*) FROM job WHERE status='open' AND is_primary=1 AND eligibility_blocker IS NULL AND score >= 70) high_priority,
 (SELECT count(*) FROM job WHERE status='open' AND is_primary=1 AND track='contract' AND eligibility_blocker IS NULL) contract_open,
 (SELECT count(*) FROM job WHERE status='open' AND is_primary=1 AND track='fulltime' AND eligibility_blocker IS NULL) fulltime_open,
 (SELECT count(*) FROM application WHERE status IN ('applied','recruiter_contacted','screening','interview','offer')) applied,
 (SELECT count(*) FROM application WHERE status = 'interview') interviews,
 (SELECT max(ended_at) FROM workflow_run WHERE status IN ('success','partial')) last_sync,
 (SELECT count(*) FROM source_state WHERE consecutive_failures > 0) failing_sources
""").iloc[0]

c = st.columns(6)
c[0].metric("Companies discovered", f"{m.companies:,}", f"+{m.new_companies} today")
c[1].metric("Verified H-1B history", f"{m.h1b_companies:,}", help="Employers with DOL LCA / USCIS records (historical, not a guarantee)")
c[2].metric("PERM history", f"{m.perm_companies:,}")
c[3].metric("Monitored career boards", f"{m.boards:,}")
c[4].metric("New jobs (24h)", f"{m.new_jobs:,}")
c[5].metric("High priority (≥70)", f"{m.high_priority:,}")
c = st.columns(6)
c[0].metric("Open contract/C2C", f"{m.contract_open:,}")
c[1].metric("Open full-time", f"{m.fulltime_open:,}")
c[2].metric("Applications in progress", f"{m.applied:,}")
c[3].metric("Interviews", f"{m.interviews:,}")
c[4].metric("Last successful sync", ui.fmt_ago(m.last_sync))
c[5].metric("Sources failing", f"{m.failing_sources}")

if m.h1b_companies == 0:
    st.info("Government sponsorship data not loaded yet: download the DOL LCA/PERM files into `data/gov/inbox/` "
            "(see Settings → Government data). Full-time sponsorship scores use 'unknown' until then.")

st.header("All opportunities")
ui.job_table(ui.load_jobs(), "all")
