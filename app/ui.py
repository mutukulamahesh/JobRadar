"""Shared dashboard helpers: data access + the reusable job table (filters, CSV, shortlist, details)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from radar.db import get_engine, session_scope  # noqa: E402
from radar.models import Application, ApplicationEvent, Job, JobMatch, utcnow  # noqa: E402

APP_STATUSES = ["discovered", "shortlisted", "application_prepared", "applied", "recruiter_contacted", "recruiter_responded",
                "screening", "interview", "offer", "rejected", "withdrawn"]


def page(title: str, icon: str = "📡") -> None:
    st.set_page_config(page_title=f"{title} · Opportunity Radar", page_icon=icon, layout="wide")
    st.title(title)


def q(sql: str, **params) -> pd.DataFrame:
    with get_engine().connect() as c:
        return pd.read_sql(text(sql), c, params=params)


def scalar(sql: str, **params):
    with get_engine().connect() as c:
        return c.execute(text(sql), params).scalar()


def active_profile() -> tuple[str, list[str]]:
    from radar.config import load_config
    from radar.tools.qa_relevance import active_classes

    cfg = load_config()
    sp = cfg.get("search_profiles") or {}
    key = sp.get("active") or "qa_focus"
    return (sp.get("profiles") or {}).get(key, {}).get("label", key), active_classes(cfg)


@st.cache_data(ttl=20)
def load_jobs(track: str | None = None) -> pd.DataFrame:
    """Open primary jobs of the active search profile (Settings → Search profile); excluded employers are hidden
    here and listed in the Application Center under "Blocked and excluded"."""
    _, classes = active_profile()
    cls = ", ".join("'" + c.replace("'", "") + "'" for c in classes) or "''"
    where = (f"WHERE j.status = 'open' AND j.is_primary = 1 AND (j.qa_class IS NULL OR j.qa_class IN ({cls})) "
             "AND coalesce(j.exclusion_status, 'none') != 'excluded'" + (" AND j.track = :track" if track else ""))
    df = q(f"""
        SELECT j.id, j.score, j.title, j.company_name AS company, j.track, j.arrangement, j.location, j.workplace,
               j.is_us, j.is_dfw, j.salary_min, j.salary_max, j.rate_min, j.rate_max, j.comp_text, j.duration,
               j.sponsorship_status AS h1b_job, c.sponsor_status AS h1b_employer, c.perm_history AS perm,
               c.team_size, c.funding_stage, j.role_family, j.best_profile, j.match_score, j.posted_at,
               j.first_seen_at, j.apply_url, j.source, j.eligibility_blocker AS blocker, j.verification_status AS verified,
               j.contact_email, a.status AS app_status, j.c2c_status AS c2c, j.availability, j.match_basis,
               j.message_ref, j.dup_candidates, j.qa_class, j.exclusion_status
        FROM job j LEFT JOIN company c ON c.id = j.company_id LEFT JOIN application a ON a.job_id = j.id
        {where} ORDER BY j.score DESC NULLS LAST""", **({"track": track} if track else {}))
    for col in ("posted_at", "first_seen_at"):
        df[col] = pd.to_datetime(df[col])
    df["comp"] = df.apply(_comp_label, axis=1)
    df["posted"] = df["posted_at"].fillna(df["first_seen_at"])
    df["date_basis"] = df["posted_at"].notna().map({True: "posted", False: "first seen"})
    df["availability"] = df["availability"].fillna("unknown").map(lambda a: AVAILABILITY.get(a, a))
    df["possible_dup"] = df["dup_candidates"].map(lambda v: "possible duplicate" if v not in (None, "", "[]") else "")
    df["match_basis"] = df["match_basis"].map(lambda b: BASIS.get(b, "-") if isinstance(b, str) else "-")
    df["c2c"] = df["c2c"].map(lambda v: C2C.get(v, "") if isinstance(v, str) else "")
    df["qa_fit"] = df["qa_class"].map(lambda v: QA_FIT.get(v, "-") if isinstance(v, str) else "-")
    return df


# Plain-language labels (D-05 availability, R-03 C2C, resume vs template)
AVAILABILITY = {"open_confirmed": "open (confirmed)", "link_accessible": "link works (not confirmed open)",
                "unknown": "unknown", "closed": "closed"}
BASIS = {"resume": "your resume", "template": "profile template (no resume uploaded)"}
QA_FIT = {"qa": "QA", "ai_quality": "AI QA", "uncertain": "uncertain (review)", "non_qa": "not QA"}
C2C = {"confirmed": "C2C ✓", "conditional": "C2C conditional", "excluded": "no C2C", "unknown": "C2C unknown"}


def _comp_label(r) -> str:
    if pd.notna(r.get("rate_min")):
        hi = r["rate_max"] if pd.notna(r["rate_max"]) else r["rate_min"]
        return f"${r['rate_min']:.0f}-{hi:.0f}/hr"
    if pd.notna(r.get("salary_min")):
        hi = r["salary_max"] if pd.notna(r["salary_max"]) else r["salary_min"]
        return f"${r['salary_min'] / 1000:.0f}K-{hi / 1000:.0f}K"
    return ""


def filters(df: pd.DataFrame, key: str) -> pd.DataFrame:
    c1, c2, c3, c4, c5 = st.columns([3, 1, 2, 2, 2])
    term = c1.text_input("Search title / company / location", key=f"{key}_q")
    min_score = c2.number_input("Min score", 0, 100, 0, 5, key=f"{key}_min")
    where = c3.multiselect("Workplace", ["remote", "hybrid", "onsite", "unknown"], key=f"{key}_wp")
    within = c4.selectbox("Posted / seen within", ["any", "24h", "48h", "7d", "30d"], index=0, key=f"{key}_age")
    show_blocked = c5.checkbox("Show ineligible (blocked)", value=False, key=f"{key}_blk")
    c6, c7, c8, c9, c10 = st.columns([1, 1, 3, 2, 2])
    dfw = c6.checkbox("DFW only", key=f"{key}_dfw")
    us_only = c7.checkbox("Exclude non-US", value=True, key=f"{key}_us")
    fams = c8.multiselect("Role family", sorted(df["role_family"].dropna().unique()), key=f"{key}_fam")
    strong = c9.checkbox("Strong skill match (60%+)", key=f"{key}_strong",
                         help="Skill match of at least 0.60 against your resume (or the profile template if no resume is uploaded)")
    c2c = c10.multiselect("C2C", list(C2C.values()), key=f"{key}_c2c") if (df["track"] == "contract").any() else []
    out = df
    if term:
        m = out["title"].str.contains(term, case=False, na=False) | out["company"].str.contains(term, case=False, na=False) \
            | out["location"].fillna("").str.contains(term, case=False)
        out = out[m]
    out = out[out["score"].fillna(0) >= min_score]
    if where:
        out = out[out["workplace"].isin(where)]
    if within != "any":
        hours = {"24h": 24, "48h": 48, "7d": 168, "30d": 720}[within]
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
        out = out[out["posted"] >= cutoff]
    if not show_blocked:
        out = out[out["blocker"].isna()]
    if dfw:
        out = out[out["is_dfw"] == 1]
    if us_only:
        out = out[out["is_us"] != 0]
    if fams:
        out = out[out["role_family"].isin(fams)]
    if strong:
        out = out[out["match_score"].fillna(0) >= 0.6]
    if c2c:
        out = out[out["c2c"].isin(c2c)]
    return out


def job_table(df: pd.DataFrame, key: str, track: str | None = None) -> None:
    view = filters(df, key)
    label, _ = active_profile()
    st.caption(f"{len(view)} of {len(df)} open opportunities · search profile: **{label}** (change in Settings) · "
               "dates are UTC · 'first seen' means the posting date is unverified")
    cols = ["score", "title", "qa_fit", "company", "comp", "location", "workplace", "arrangement" if track != "fulltime" else "h1b_job",
            "c2c" if track != "fulltime" else "h1b_employer", "h1b_employer" if track != "contract" else "duration",
            "posted", "date_basis", "match_score", "best_profile", "match_basis", "source", "verified", "availability",
            "possible_dup", "app_status", "blocker", "apply_url"]
    if track is None:
        cols.insert(3, "track")
    cols = list(dict.fromkeys(cols))
    event = st.dataframe(
        view[cols], key=f"{key}_table", hide_index=True, width="stretch", on_select="rerun",
        selection_mode="multi-row", height=520,
        column_config={
            "score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%.0f"),
            "apply_url": st.column_config.LinkColumn("Apply", display_text="open ↗"),
            "posted": st.column_config.DatetimeColumn("Posted/seen", format="MMM D HH:mm"),
            "match_score": st.column_config.NumberColumn("Skill match", format="%.2f"),
            "h1b_job": "H-1B (job text)", "h1b_employer": "H-1B (employer history)", "best_profile": "Best profile",
            "match_basis": "Matched against", "c2c": "C2C", "availability": "Availability", "possible_dup": "Duplicate?",
            "qa_fit": "QA fit",
        })
    sel = [int(view.iloc[i]["id"]) for i in event.selection.rows] if event and event.selection else []
    b1, b2, _ = st.columns([1, 1, 4])
    b2.download_button("Export CSV", view[cols].to_csv(index=False).encode(), f"{key}_jobs.csv", "text/csv", key=f"{key}_csv")
    if sel and b1.button(f"Shortlist {len(sel)} selected", key=f"{key}_short", type="primary"):
        added = shortlist(sel)
        st.success(f"Added {added} to the application tracker ({len(sel) - added} already tracked).")
        load_jobs.clear()
    if len(sel) == 1:
        job_detail(sel[0])


def shortlist(job_ids: list[int]) -> int:
    added = 0
    with session_scope() as s:
        for jid in job_ids:
            if s.scalars(select(Application).where(Application.job_id == jid)).first():
                continue  # duplicate-application guard
            job = s.get(Job, jid)
            app = Application(job_id=jid, status="shortlisted", profile=job.best_profile)
            s.add(app)
            s.flush()
            s.add(ApplicationEvent(application_id=app.id, from_status=None, to_status="shortlisted"))
            added += 1
    return added


def job_detail(job_id: int) -> None:
    with session_scope() as s:
        j = s.get(Job, job_id)
        matches = list(s.scalars(select(JobMatch).where(JobMatch.job_id == job_id).order_by(JobMatch.total.desc())))
        st.subheader(f"{j.title} · {j.company_name}")
        st.markdown(f"**Why this score:** {j.score_explanation}")
        c1, c2, c3 = st.columns(3)
        c2c = f" · **C2C:** {C2C.get(j.c2c_status, '-')}" if j.track == "contract" else ""
        c1.markdown(f"**Track:** {j.track} · **Arrangement:** {j.arrangement}{c2c}\n\n**Location:** {j.location or '-'} ({j.workplace})"
                    f"\n\n**Comp:** {j.comp_text or 'not stated'} · **Duration:** {j.duration or '-'}")
        c2.markdown(f"**Job sponsorship status:** `{j.sponsorship_status}`\n\n**Flags:** {j.sponsorship_flags or '-'}"
                    f"\n\n**Verification:** {j.verification_status} ({j.confidence}) {'; '.join(j.verification_notes or [])}"
                    f"\n\n**Availability:** {AVAILABILITY.get(j.availability or 'unknown', j.availability)}"
                    + (f" ({j.availability_note})" if j.availability_note else "")
                    + (f" (checked {j.availability_checked_at:%Y-%m-%d %H:%M} UTC)" if j.availability_checked_at else ""))
        link = (f"[Open email]({j.source_url})" if j.message_ref and j.source_url else
                f"email `{j.message_ref}`" if j.message_ref else f"[posting]({j.source_url or j.apply_url})")
        c3.markdown(f"**Source:** {j.source} · {link}\n\n**Contact:** {j.contact_name or ''} {j.contact_email or ''} {j.contact_phone or ''}"
                    f"\n\n**Posted:** {j.posted_at or 'unverified'} · **First seen:** {j.first_seen_at:%Y-%m-%d %H:%M} UTC")
        if j.track == "contract":
            cond = f" (condition: {j.c2c_condition})" if j.c2c_condition else ""
            st.markdown(f"**C2C: {C2C.get(j.c2c_status, '-')}**{cond}. Evidence (exact text):" if j.c2c_evidence else
                        f"**C2C: {C2C.get(j.c2c_status, '-')}**: the posting does not mention C2C; ask the recruiter.")
            for e in j.c2c_evidence or []:
                st.markdown(f"- “{e}”")
        if j.qa_class:
            st.markdown(f"**QA fit:** {QA_FIT.get(j.qa_class, j.qa_class)}: " + "; ".join(j.qa_reasons or []))
        if j.exclusion_status in ("excluded", "review"):
            st.error(f"**Exclusion ({j.exclusion_status}):** {j.exclusion_reason}")
        elif j.exclusion_reason:
            st.caption(j.exclusion_reason)
        if j.resume_recommendation:
            st.markdown(f"**Resume selection:** {j.resume_recommendation} ({j.resume_confidence or '-'} confidence): {j.resume_reason}")
        if j.dup_candidates:
            st.warning("Possible duplicate of job " + ", ".join(f"#{i}" for i in j.dup_candidates) +
                       ": it matches more than one distinct opening, so it is shown separately.")
        if j.sponsorship_evidence:
            st.markdown("**Sponsorship evidence (exact text):**")
            for e in j.sponsorship_evidence:
                st.markdown(f"- `{e['rule']}`: “{e['text']}”")
        if matches:
            st.markdown("**Skill match by profile** (\"your resume\" = skills extracted from your uploaded resume; "
                        "\"profile template\" = the default skill list, used until you upload a resume for that profile):")
            st.dataframe(pd.DataFrame([{"profile": m.profile, "matched against": BASIS.get(m.basis or "", "-"), "score": round(m.total, 2), "matched": ", ".join(m.matched_skills),
                                        "missing": ", ".join(m.missing_skills)} for m in matches]), hide_index=True, width="stretch")
        with st.expander("Job description"):
            st.text((j.description_text or "")[:12000])


def fmt_ago(ts) -> str:
    if ts is None or (isinstance(ts, float) and pd.isna(ts)) or ts is pd.NaT:
        return "never"
    ts = pd.to_datetime(ts)
    d = utcnow() - ts.to_pydatetime()
    if d.total_seconds() < 0:
        return f"in {int(-d.total_seconds() // 60)}m"
    if d < timedelta(hours=1):
        return f"{int(d.total_seconds() // 60)}m ago"
    if d < timedelta(days=2):
        return f"{d.total_seconds() / 3600:.1f}h ago"
    return f"{d.days}d ago"
