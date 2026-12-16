import ui  # noqa: I001
import duckdb
import streamlit as st

from radar.tools.gov import INBOX, SPONSOR_DB

ui.page("H-1B sponsor companies", "🛂")
st.caption("Source: DOL OFLC LCA & PERM disclosure data, USCIS H-1B Employer Data Hub. "
           "**LCA certified ≠ H-1B approved**; **USCIS approvals** are actual petitions; **PERM** = green-card sponsorship. "
           "All of this is historical and never a guarantee about a current job.")

if not SPONSOR_DB.exists():
    st.warning(f"No government data ingested yet. Download the files listed in Settings → Government data into `{INBOX}`; "
               "the Sponsor Discovery agent ingests them automatically (hourly, or press Run now in Agent Operations).")
else:
    tab1, tab2 = st.tabs(["Target sponsors (relevant titles, linked to career monitoring)", "Full sponsor directory (search)"])
    with tab1:
        df = ui.q("""
          SELECT c.id, c.name, c.hq_state AS state, c.sponsor_status, c.sponsor_summary, c.perm_history AS perm,
                 c.is_staffing_likely AS staffing, c.career_status, c.sponsor_link_confidence AS link_conf,
                 (SELECT count(*) FROM career_board b WHERE b.company_id = c.id) boards,
                 (SELECT count(*) FROM job j WHERE j.company_id = c.id AND j.status='open') open_jobs
          FROM company c WHERE c.sponsor_status != 'unknown' ORDER BY c.career_priority DESC""")
        hide_staff = st.checkbox("Hide likely staffing/consulting", value=False)
        term = st.text_input("Search employer")
        if hide_staff:
            df = df[df["staffing"] == 0]
        if term:
            df = df[df["name"].str.contains(term, case=False, na=False)]
        st.dataframe(df, hide_index=True, width="stretch", height=480)
        cid = st.number_input("Show evidence for company id", min_value=0, value=0)
        if cid:
            st.dataframe(ui.q("SELECT program, fiscal_year, filings, certified_or_approved, denied, withdrawn, relevant_title_count, "
                              "median_relevant_wage, initial_approvals, continuing_approvals FROM sponsor_stat WHERE company_id=:c ORDER BY fiscal_year", c=cid),
                         hide_index=True, width="stretch")
            st.dataframe(ui.q("SELECT program, case_number, job_title, soc_code, wage_annual, worksite, decision_date, case_status, source_file "
                              "FROM sponsor_evidence WHERE company_id=:c ORDER BY decision_date DESC", c=cid), hide_index=True, width="stretch")
    with tab2:
        con = duckdb.connect(str(SPONSOR_DB), read_only=True)
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        term = st.text_input("Employer name contains", key="dir_q")
        min_rel = st.number_input("Min relevant-title LCAs", 0, 1000, 0)
        if "lca_employer" in tables:
            sql = ("SELECT employer_name, employer_state, fiscal_year, filings, certified, relevant, round(median_relevant_wage) median_wage, "
                   "worksite_states, round(h1b_dependent_share, 2) h1b_dep FROM lca_employer WHERE relevant >= ? "
                   + ("AND employer_name ILIKE ? " if term else "") + "ORDER BY relevant DESC, certified DESC LIMIT 1000")
            params = [min_rel] + ([f"%{term}%"] if term else [])
            st.dataframe(con.execute(sql, params).df(), hide_index=True, width="stretch", height=520)
        con.close()
