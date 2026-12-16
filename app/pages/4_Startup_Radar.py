import ui  # noqa: I001
import streamlit as st

ui.page("Startup radar", "🚀")
st.caption("Newly discovered startups and growing companies (YC today; SEC Form D and VC portfolios in a later milestone). "
           "Sponsorship evidence appears only when government data links to the company; never assumed.")

days = st.slider("Discovered within (days)", 1, 90, 30)
df = ui.q("""
  SELECT c.id, c.name, c.website, c.team_size, c.funding_stage, c.yc_batch, c.industry, c.hq_location, c.description,
         c.sponsor_status, c.career_status, c.first_discovered_at,
         (SELECT count(*) FROM career_board b WHERE b.company_id = c.id AND b.enabled = 1) boards,
         (SELECT count(*) FROM job j WHERE j.company_id = c.id AND j.status = 'open') relevant_open_jobs
  FROM company c
  WHERE c.discovered_via IN ('yc', 'hn') AND c.first_discovered_at >= datetime('now', :d)
  ORDER BY relevant_open_jobs DESC, c.career_priority DESC""", d=f"-{days} days")
c = st.columns(4)
c[0].metric("Startups", len(df))
c[1].metric("With career board", int((df["boards"] > 0).sum()))
c[2].metric("Hiring for your roles", int((df["relevant_open_jobs"] > 0).sum()))
c[3].metric("Awaiting career discovery", int((df["career_status"] == "pending").sum()))
only = st.checkbox("Only companies with relevant open jobs", value=False)
if only:
    df = df[df["relevant_open_jobs"] > 0]
term = st.text_input("Search name / industry / description")
if term:
    df = df[df.apply(lambda r: term.lower() in f"{r['name']} {r['industry']} {r['description']}".lower(), axis=1)]
st.dataframe(df, hide_index=True, width="stretch", height=560,
             column_config={"website": st.column_config.LinkColumn("Website")})
