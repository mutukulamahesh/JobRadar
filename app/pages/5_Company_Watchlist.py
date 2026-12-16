import ui  # noqa: I001
import streamlit as st

from radar.models import Company

ui.page("Company directory & watchlist", "⭐")

tab1, tab2 = st.tabs(["Watchlist", "Company directory"])
with tab2:
    term = st.text_input("Search companies")
    df = ui.q("""
      SELECT c.id, c.name, c.website, c.industry, c.team_size, c.funding_stage, c.sponsor_status, c.perm_history AS perm,
             c.career_status, c.watch_status, c.sources,
             (SELECT group_concat(b.ats || ':' || b.board_id) FROM career_board b WHERE b.company_id = c.id) boards,
             (SELECT count(*) FROM job j WHERE j.company_id = c.id AND j.status='open') open_jobs
      FROM company c WHERE (:t = '' OR c.name LIKE :like) ORDER BY open_jobs DESC, c.career_priority DESC LIMIT 2000""",
              t=term, like=f"%{term}%")
    st.dataframe(df, hide_index=True, width="stretch", height=480,
                 column_config={"website": st.column_config.LinkColumn("Website")})
    c1, c2 = st.columns([1, 3])
    cid = c1.number_input("Company id", min_value=0, value=0)
    action = c2.radio("Set status", ["watch", "none", "ignore"], horizontal=True,
                      help="watch: highlight; ignore: stop career discovery and hide")
    if cid and st.button("Apply"):
        with ui.session_scope() as s:
            c = s.get(Company, int(cid))
            if c:
                c.watch_status = action
                st.success(f"{c.name} -> {action}")
with tab1:
    w = ui.q("""SELECT c.id, c.name, c.website, c.sponsor_summary, c.career_status,
                (SELECT count(*) FROM job j WHERE j.company_id = c.id AND j.status='open') open_jobs
                FROM company c WHERE c.watch_status = 'watch' ORDER BY c.name""")
    if w.empty:
        st.info("No companies on the watchlist yet. Use the Company directory tab to add some.")
    else:
        st.dataframe(w, hide_index=True, width="stretch", column_config={"website": st.column_config.LinkColumn()})
        jobs = ui.load_jobs()
        jobs = jobs[jobs["company"].isin(w["name"])]
        st.subheader(f"Open jobs at watched companies ({len(jobs)})")
        ui.job_table(jobs, "watch")
