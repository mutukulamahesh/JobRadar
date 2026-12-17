import ui  # noqa: I001
import hashlib
import io

import streamlit as st
import yaml

from radar.config import DATA_DIR, load_config, save_override, secrets
from radar.models import Resume
from radar.tools.gov import INBOX
from radar.tools.text import extract_skills

ui.page("Settings", "⚙️")


def gov_checklist(cfg: dict) -> None:
    """G-01/G-02: the exact files expected, their import progress, rejected rows, validation, and Retry (D-06)."""
    from pathlib import Path

    from radar.agents.common import GOV_MAX_ATTEMPTS
    from radar.models import GovFile
    from radar.tools.gov import expected_files

    with ui.session_scope() as s:
        files = [{"id": g.id, "name": Path(g.path).name, "kind": g.kind, "fy": g.fiscal_year, "status": g.status,
                  "stage": g.stage or "-", "rows": g.rows, "accepted": g.rows_accepted, "rejected": g.rejected or {},
                  "validation": g.validation or {}, "error": g.error, "attempts": g.attempts or 1,
                  "retry": bool(g.retry_requested), "updated": g.updated_at or g.ingested_at}
                 for g in s.query(GovFile).order_by(GovFile.id.desc())]
    by_name = {}
    for f in files:
        by_name.setdefault(f["name"].lower(), f)
    fys = cfg["sources"]["gov_inbox"].get("fiscal_years", [2024, 2025, 2026])
    rows = []
    for e in expected_files(fys):
        f = by_name.get(e["file_name"].lower())
        if e["kind"] == "USCIS":
            f = next((x for x in files if x["kind"] == "USCIS"), None)
        state = ("missing" if not f else {"ingested": "imported", "processing": f"importing ({f['stage']})",
                                           "failed": "failed", "skipped": "skipped"}.get(f["status"], f["status"]))
        rows.append({"file": e["file_name"], "required": "required" if e["required"] else "optional", "status": state,
                     "rows read": f and f["rows"], "rows used": f and f["accepted"],
                     "rejected": f and sum(f["rejected"].values()), "where": e["where"]})
    import pandas as pd

    df = pd.DataFrame(rows)
    st.markdown(f"**Checklist:** {sum(df.status == 'imported')} imported · {sum(df.status == 'failed')} failed · "
                f"{sum((df.status == 'missing') & (df.required == 'required'))} required files missing")
    st.dataframe(df, hide_index=True, width="stretch")
    if not files:
        return
    st.markdown("**Imports** (newest first)")
    for f in files:
        icon = {"ingested": "✅", "failed": "❌", "processing": "⏳"}.get(f["status"], "•")
        with st.expander(f"{icon} {f['name']} · {f['kind']} FY{f['fy'] or '?'} · {f['status']} · stage {f['stage']}"):
            st.caption(f"attempt {f['attempts']} of {GOV_MAX_ATTEMPTS} automatic · last update {f['updated']:%Y-%m-%d %H:%M} UTC")
            c1, c2 = st.columns(2)
            c1.markdown(f"Rows read: **{f['rows'] if f['rows'] is not None else '-'}** · "
                        f"rows used: **{f['accepted'] if f['accepted'] is not None else '-'}**")
            if f["rejected"]:
                c1.markdown("Rejected rows by reason:")
                c1.table({"reason": list(f["rejected"]), "rows": list(f["rejected"].values())})
            if f["validation"]:
                c2.markdown("Validation:")
                c2.table({"check": list(f["validation"]),
                          "result": ["pass" if v.get("ok") else "FAIL" for v in f["validation"].values()],
                          "detail": [str(v.get("detail", "")) for v in f["validation"].values()]})
            if f["error"]:
                st.error(f["error"])
            if f["retry"]:
                st.info("Retry requested: the Sponsor Discovery agent re-imports it on its next run.")
            elif f["status"] in ("failed", "ingested") and st.button(
                    "Retry import" if f["status"] == "failed" else "Re-import", key=f"gov_retry_{f['id']}"):
                with ui.session_scope() as s:
                    s.get(GovFile, f["id"]).retry_requested = True
                st.success("Queued. It will be picked up on the next Sponsor Discovery run.")
cfg = load_config()
st.caption("Changes are saved to `data/settings.override.yaml` (merged over config/radar.yaml) and picked up by the worker "
           "on its next cycle; no restart or code change needed. Changing weights/preferences triggers re-scoring.")

tabs = st.tabs(["Preferences", "Ranking weights", "Roles & keywords", "Resumes", "Sources & schedules",
                "Notifications", "Government data", "Credentials"])

with tabs[0]:
    s, ft, ct = cfg["search"], cfg["tracks"]["fulltime"], cfg["tracks"]["contract"]
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("**Location**")
        cities = st.text_input("Local cities (comma separated)", ", ".join(s["local_cities"]))
        relocate = st.checkbox("Open to relocation (onsite outside DFW scores higher)", s.get("relocation_ok", False))
        fresh = st.number_input("Preferred freshness (hours)", 6, 720, int(s.get("freshness_hours_preferred", 48)))
        st.markdown("**Full-time**")
        smin = st.number_input("Salary minimum (soft)", 50000, 500000, int(ft["salary_min"]), 5000)
        st1, st2 = st.columns(2)
        smin_t = st1.number_input("Target from", 50000, 500000, int(ft["salary_target_min"]), 5000)
        smax_t = st2.number_input("Target to", 50000, 600000, int(ft["salary_target_max"]), 5000)
        size = st.slider("Preferred company size", 1, 10000, tuple(ft["preferred_company_size"]))
    with c2:
        st.markdown("**Contract / C2C**")
        rmin = st.number_input("Hourly minimum (soft)", 20, 400, int(ct["rate_min_hourly"]))
        r1, r2 = st.columns(2)
        rt1 = r1.number_input("Target from ($/hr)", 20, 400, int(ct["rate_target_min"]))
        rt2 = r2.number_input("Target to ($/hr)", 20, 400, int(ct["rate_target_max"]))
        st.markdown("Arrangement acceptability (0-1)")
        arr = {k: st.slider(k, 0.0, 1.0, float(v), 0.05, key=f"arr_{k}") for k, v in ct["arrangement_scores"].items()}
        allow_1099 = st.checkbox("Allow personal 1099 contracts", bool(ct.get("allow_1099", False)),
                                 help="Off: 1099-only posts are shown as ineligible and never alerted. Posts that also "
                                      "offer C2C are treated as C2C either way.")
    if st.button("Save preferences", type="primary"):
        save_override({"search": {"local_cities": [c.strip() for c in cities.split(",") if c.strip()], "relocation_ok": relocate,
                                  "freshness_hours_preferred": int(fresh)},
                       "tracks": {"fulltime": {"salary_min": smin, "salary_target_min": smin_t, "salary_target_max": smax_t,
                                               "preferred_company_size": list(size)},
                                  "contract": {"rate_min_hourly": rmin, "rate_target_min": rt1, "rate_target_max": rt2, "arrangement_scores": arr,
                                               "allow_1099": allow_1099}}})
        st.success("Saved.")

with tabs[1]:
    new = {}
    for track in ("fulltime", "contract"):
        st.markdown(f"**{track}**")
        cols = st.columns(len(cfg["ranking"][track]))
        new[track] = {k: cols[i].number_input(k, 0, 100, int(v), key=f"w_{track}_{k}") for i, (k, v) in enumerate(cfg["ranking"][track].items())}
        st.caption(f"Sum: {sum(new[track].values())} (normalized automatically)")
    hp = st.number_input("High-priority threshold", 0, 100, int(cfg["ranking"].get("high_priority_threshold", 70)))
    if st.button("Save weights", type="primary"):
        save_override({"ranking": {**new, "high_priority_threshold": hp}})
        st.success("Saved; all open jobs will be re-scored on the next cycle.")

with tabs[2]:
    st.caption("Role families: case-insensitive regex title patterns. Add, edit or remove families/keywords here.")
    txt = st.text_area("roles (YAML)", yaml.safe_dump(cfg["roles"], sort_keys=False), height=420)
    exc = st.text_area("title_excludes (YAML list)", yaml.safe_dump(cfg["title_excludes"], sort_keys=False), height=120)
    if st.button("Save roles", type="primary"):
        try:
            roles, excludes = yaml.safe_load(txt), yaml.safe_load(exc)
            import re

            for fam in roles.values():
                for p in fam["titles"]:
                    re.compile(p)
            save_override({"roles": roles, "title_excludes": excludes})
            st.success("Saved. Applies to newly fetched jobs (and to re-polled boards).")
        except Exception as e:  # noqa: BLE001
            st.error(f"Invalid: {e}")

with tabs[3]:
    st.caption("Upload PDF/DOCX resumes and assign each to a profile. Only extracted **skills** are stored in the database; "
               "the file stays in data/resumes (git-ignored). Matching uses only skills actually found in your resume.")
    prof = st.selectbox("Profile", list(cfg["profiles"].keys()), format_func=lambda k: cfg["profiles"][k].get("label", k))
    up = st.file_uploader("Resume (PDF or DOCX)", type=["pdf", "docx"])
    if up and st.button("Add resume"):
        data = up.getvalue()
        if up.name.lower().endswith(".pdf"):
            from pypdf import PdfReader

            text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
        else:
            import docx

            text = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
        skills = extract_skills(text, cfg)
        (DATA_DIR / "resumes").mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "resumes" / up.name).write_bytes(data)
        with ui.session_scope() as s:
            sha = hashlib.sha256(data).hexdigest()
            if not s.query(Resume).filter_by(sha256=sha).first():
                s.add(Resume(profile=prof, filename=up.name, sha256=sha, skills=skills))
        with ui.session_scope() as s:  # re-match and re-score every open job against the new resume
            from radar.models import Job

            s.query(Job).filter(Job.status == "open").update({Job.needs_scoring: True})
        st.success(f"Extracted {len(skills)} skills: {', '.join(skills)}")
    st.dataframe(ui.q("SELECT id, profile, filename, skills, uploaded_at FROM resume ORDER BY id DESC"), hide_index=True, width="stretch")
    st.markdown("**Profile skill lists (used until a resume is uploaded for the profile)**")
    ptxt = st.text_area("profiles (YAML)", yaml.safe_dump(cfg["profiles"], sort_keys=False), height=300)
    if st.button("Save profiles"):
        save_override({"profiles": yaml.safe_load(ptxt)})
        st.success("Saved.")

with tabs[4]:
    src = cfg["sources"]
    upd = {}
    for key in ("yc", "hn_hiring", "email_inbox", "gov_inbox"):
        c1, c2 = st.columns([1, 2])
        en = c1.checkbox(f"{key} enabled", src[key].get("enabled", True), key=f"en_{key}")
        iv = c2.number_input(f"{key} interval (minutes)", 5, 10080, int(src[key]["interval_minutes"]), key=f"iv_{key}")
        upd[key] = {"enabled": en, "interval_minutes": int(iv)}
    cm = src["career_monitoring"]
    c1, c2, c3 = st.columns(3)
    biv = c1.number_input("Board poll interval (min)", 10, 1440, int(cm["board_interval_minutes"]))
    db = c2.number_input("Career discovery budget / run", 0, 500, int(cm["discovery_budget_per_run"]))
    pb = c3.number_input("Board poll budget / run", 10, 2000, int(cm["poll_budget_per_run"]))
    if st.button("Save sources", type="primary"):
        upd["career_monitoring"] = {"board_interval_minutes": int(biv), "discovery_budget_per_run": int(db), "poll_budget_per_run": int(pb)}
        save_override({"sources": upd})
        st.success("Saved.")

with tabs[5]:
    n = cfg["notifications"]
    d = st.checkbox("Desktop alerts", n.get("desktop", True))
    e = st.checkbox("Email digest (needs SMTP in .env)", n.get("email", False))
    th = st.number_input("Instant alert threshold", 0, 100, int(n.get("instant_threshold", 70)))
    dt = st.text_input("Daily digest time (HH:MM)", n.get("digest_time", "07:30"))
    qh = st.text_input("Quiet hours (start,end)", ",".join(n.get("quiet_hours", ["22:00", "07:00"])))
    mx = st.number_input("Max alerts per run", 1, 50, int(n.get("max_alerts_per_run", 5)))
    if st.button("Save notifications", type="primary"):
        save_override({"notifications": {"desktop": d, "email": e, "instant_threshold": th, "digest_time": dt,
                                         "quiet_hours": [x.strip() for x in qh.split(",")][:2], "max_alerts_per_run": mx}})
        st.success("Saved.")
    st.caption(f"Digest files are written to {DATA_DIR / 'digests'} on every cycle.")

with tabs[6]:
    st.markdown(f"""dol.gov and uscis.gov block automated downloads, so download these **in your browser** into
`{INBOX}`. The Sponsor Discovery agent detects new files (by hash) and ingests them.

1. https://www.dol.gov/agencies/eta/foreign-labor/performance (Disclosure Data section)
   - `LCA_Disclosure_Data_FY2026_Q1..Q4.xlsx`, `FY2025_Q1..Q4`, `FY2024_Q1..Q4`
   - `PERM_Disclosure_Data_FY2026_Q4.xlsx`, `FY2025_Q4`, `FY2024_Q4` (+ `PERM_Disclosure_Data_New_Form_FY2024_Q4.xlsx`)
2. Optional: https://www.uscis.gov/tools/reports-and-studies/h-1b-employer-data-hub → *Crosstab View* → Download → CSV
   (name the file e.g. `uscis_datahub_FY2025.csv`).

Keep the original DOL file names: the fiscal year is read from them. Start with the newest LCA file to get results fastest.""")
    gov_checklist(cfg)

with tabs[7]:
    sec = secrets()
    st.markdown("Credentials live only in `.env` (git-ignored). Status only, never values:")
    st.table({"SMTP email": ["configured" if sec.smtp_configured else "not set"],
              "SEC User-Agent (M3)": ["set" if sec.radar_sec_user_agent else "not set"],
              "Anthropic API key (optional, M4)": ["set" if sec.anthropic_api_key else "not set"],
              "OpenAI API key (optional, M4)": ["set" if sec.openai_api_key else "not set"]})
    from radar.tools.mail import mail_status

    st.markdown("**Email connectors** (read-only; see docs/EMAIL_SETUP.md):")
    st.table({p: [mail_status(None, p)["state"].replace("_", " "), mail_status(None, p)["detail"]] for p in ("gmail", "outlook")})
    st.caption("Safe default: the radar reads only the labels/folders you list here (e.g. a Gmail filter that labels "
               "job alerts and recruiter mail as `Jobs`). `python -m radar.cli email-labels gmail` lists your labels; "
               "`python -m radar.cli email-preview gmail` shows what would be imported, without saving anything.")
    gsrc, osrc = cfg["sources"].get("gmail", {}), cfg["sources"].get("outlook", {})
    m1, m2 = st.columns(2)
    glabels = m1.text_input("Gmail labels to read (comma separated)", ", ".join(gsrc.get("labels") or []))
    gall = m1.checkbox("Search my whole Gmail with the job query instead (not recommended)", bool(gsrc.get("search_all_mail")))
    ofolders = m2.text_input("Outlook folders to read (comma separated)", ", ".join(osrc.get("folders") or []))
    if st.button("Save mailbox selection"):
        save_override({"sources": {"gmail": {"labels": [x.strip() for x in glabels.split(",") if x.strip()], "search_all_mail": gall},
                                   "outlook": {"folders": [x.strip() for x in ofolders.split(",") if x.strip()]}}})
        st.success("Saved.")
