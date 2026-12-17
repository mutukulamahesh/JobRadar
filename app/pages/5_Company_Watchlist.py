import ui  # noqa: I001
import streamlit as st

from radar.models import Company

ui.page("Company directory & watchlist", "⭐")

pending = ui.scalar("SELECT count(*) FROM merge_candidate WHERE status = 'pending'") or 0
tab1, tab2, tab3 = st.tabs(["Watchlist", "Company directory", f"Identity review ({pending})"])
with tab3:
    st.caption("Possible duplicates the radar would not merge on its own (same name only, or same name and state "
               "from different sources). Merging moves every job, board, event and sponsorship record of B into A and "
               "reconciles sponsorship statistics without double counting; it cannot be undone automatically. "
               "Both decisions are logged.")
    cands = ui.q("""
      SELECT m.id, m.score, m.evidence, a.id a_id, a.name a_name, a.hq_state a_state, a.domain a_domain, a.sources a_sources,
             a.sponsor_status a_sponsor, b.id b_id, b.name b_name, b.hq_state b_state, b.domain b_domain,
             b.sources b_sources, b.sponsor_status b_sponsor,
             (SELECT count(*) FROM job j WHERE j.company_id = a.id) a_jobs, (SELECT count(*) FROM job j WHERE j.company_id = b.id) b_jobs,
             (SELECT coalesce(sum(filings), 0) FROM sponsor_stat x WHERE x.company_id = a.id) a_filings,
             (SELECT coalesce(sum(filings), 0) FROM sponsor_stat x WHERE x.company_id = b.id) b_filings
      FROM merge_candidate m JOIN company a ON a.id = m.company_a JOIN company b ON b.id = m.company_b
      WHERE m.status = 'pending' ORDER BY m.score DESC, m.id LIMIT 100""")
    if cands.empty:
        st.info("Nothing to review.")
    for r in cands.itertuples():
        with st.container(border=True):
            st.markdown(f"**#{r.id}** · similarity {r.score:.0f} · {r.evidence}")
            c1, c2, c3 = st.columns([2, 2, 1])
            for col, side in ((c1, "a"), (c2, "b")):
                g = lambda k: getattr(r, f"{side}_{k}")  # noqa: E731
                col.markdown(f"**{side.upper()}: {g('name')}** (id {g('id')})\n\nstate {g('state') or '-'} · domain {g('domain') or '-'}"
                             f"\n\nsources {g('sources')} · sponsor {g('sponsor')} · {g('filings')} filings · {g('jobs')} jobs")
            if c3.button("Merge B into A", key=f"mc_merge_{r.id}"):
                from radar.tools.kb import resolve_merge_candidate

                res = resolve_merge_candidate(int(r.id), "merge")
                st.success("Merged." if res.get("ok") else f"Not merged: {res.get('reason')}")
                st.rerun()
            if c3.button("Keep separate", key=f"mc_sep_{r.id}"):
                from radar.tools.kb import resolve_merge_candidate

                resolve_merge_candidate(int(r.id), "separate")
                st.rerun()
    log = ui.q("SELECT decided_at, decision, keep_name, drop_name, details FROM company_merge_log ORDER BY id DESC LIMIT 50")
    if not log.empty:
        with st.expander("Decision log"):
            st.dataframe(log, hide_index=True, width="stretch")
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
