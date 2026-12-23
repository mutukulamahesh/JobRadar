import ui  # noqa: I001
import hashlib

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
FAMILIES = {"qa_architect": "QA Architect", "qa_lead": "QA Lead", "qa_engineer": "QA Engineer", "sdet": "SDET",
            "test_automation": "Test Automation Engineer", "ai_qa": "AI QA Engineer"}
LEVELS = ["architect", "lead", "senior", "mid", "junior"]


def _rescore_all() -> None:
    with ui.session_scope() as s:  # re-match, re-select and re-score every open job against the changed resumes
        from radar.models import Job

        s.query(Job).filter(Job.status == "open").update({Job.needs_scoring: True})


def save_resume(cfg: dict, up, profile: str, label: str, families: list[str], level: str, replaces: int | None) -> str:
    """Store the file privately in data/resumes (git-ignored) and only its extracted skills in the database."""
    data = up.getvalue()
    sha = hashlib.sha256(data).hexdigest()
    from radar.config import config_hash
    from radar.tools.resumes import resume_text

    skills = extract_skills(resume_text(up.name, data), cfg)
    with ui.session_scope() as s:
        if s.query(Resume).filter_by(sha256=sha).first():
            return "This exact file is already uploaded."
        old = s.get(Resume, replaces) if replaces else None
        version = (old.version or 1) + 1 if old else 1
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in up.name)
        rel = f"resumes/{profile}_v{version}_{safe}"
        (DATA_DIR / "resumes").mkdir(parents=True, exist_ok=True)
        (DATA_DIR / rel).write_bytes(data)
        new = Resume(profile=profile, filename=up.name, sha256=sha, skills=skills, label=label, role_families=families,
                     seniority=level, active=True, version=version, file_path=rel, skills_key=config_hash(cfg, "skills"))
        s.add(new)
        s.flush()
        if old:
            old.active, old.replaced_by = False, new.id
    _rescore_all()
    return f"Saved v{version}: {len(skills)} skills extracted ({', '.join(skills)})."


def resume_tab(cfg: dict) -> None:
    st.caption("Upload a separate resume per QA role family. Files stay private in `data/resumes` (git-ignored); only the "
               "**skills found in the file** go into the database. Resumes are never modified. The Resume Selection step "
               "picks among **active** resumes by skills, role family and seniority.")
    rows = ui.q("SELECT id, label, profile, filename, role_families, seniority, active, version, replaced_by, uploaded_at, "
                "json_array_length(skills) AS skills FROM resume ORDER BY active DESC, id DESC")
    st.dataframe(rows, hide_index=True, width="stretch")
    with st.form("resume_up"):
        st.markdown("**Upload or replace a resume**")
        c1, c2 = st.columns(2)
        prof = c1.selectbox("Profile (skill template it replaces)", list(cfg["profiles"].keys()),
                            format_func=lambda k: cfg["profiles"][k].get("label", k))
        label = c2.text_input("Profile name shown in the Application Center", "")
        c3, c4 = st.columns(2)
        fams = c3.multiselect("Target role families", list(FAMILIES), format_func=FAMILIES.get)
        level = c4.selectbox("Seniority it presents", LEVELS, index=2)
        active_ids = [int(i) for i in rows[rows["active"] == 1]["id"]] if not rows.empty else []
        replaces = st.selectbox("Replaces (the old version is deactivated, kept for history)", [None, *active_ids],
                                format_func=lambda i: "nothing: new resume" if i is None else f"#{i} {rows.set_index('id').loc[i, 'label']}")
        up = st.file_uploader("Resume (PDF or DOCX)", type=["pdf", "docx"])
        if st.form_submit_button("Save resume", type="primary") and up:
            defaults = cfg["profiles"].get(prof, {})
            msg = save_resume(cfg, up, prof, label or defaults.get("label", prof), fams or list(defaults.get("role_families") or []),
                              level, replaces)
            st.success(msg)
    if not rows.empty:
        st.markdown("**Edit, activate / deactivate, download**")
        pick = st.selectbox("Resume", [int(i) for i in rows["id"]], format_func=lambda i: f"#{i} {rows.set_index('id').loc[i, 'label']}")
        with ui.session_scope() as s:
            r = s.get(Resume, pick)
            cur = {"label": r.label or "", "fams": list(r.role_families or []), "level": r.seniority or "senior",
                   "active": r.active is not False, "path": r.file_path, "name": r.filename}
        e1, e2, e3 = st.columns([2, 2, 1])
        nl = e1.text_input("Profile name", cur["label"], key=f"rl_{pick}")
        nf = e2.multiselect("Role families", list(FAMILIES), default=[f for f in cur["fams"] if f in FAMILIES], format_func=FAMILIES.get, key=f"rf_{pick}")
        nv = e3.selectbox("Seniority", LEVELS, index=LEVELS.index(cur["level"]) if cur["level"] in LEVELS else 2, key=f"rs_{pick}")
        b1, b2, b3 = st.columns(3)
        if b1.button("Save changes", key=f"rsave_{pick}"):
            with ui.session_scope() as s:
                r = s.get(Resume, pick)
                r.label, r.role_families, r.seniority = nl, nf, nv
            _rescore_all()
            st.success("Saved; resume selection is re-run on the next cycle.")
        if b2.button("Deactivate" if cur["active"] else "Activate", key=f"ract_{pick}"):
            with ui.session_scope() as s:
                s.get(Resume, pick).active = not cur["active"]
            _rescore_all()
            st.rerun()
        fp = DATA_DIR / cur["path"] if cur["path"] else DATA_DIR / "resumes" / cur["name"]
        if fp.exists():
            b3.download_button("Download original", fp.read_bytes(), cur["name"], key=f"rdl_{pick}")
        else:
            b3.caption("file not found in data/resumes")
    st.markdown("**Profile skill templates (used for matching until a resume is uploaded for the profile)**")
    ptxt = st.text_area("profiles (YAML)", yaml.safe_dump(cfg["profiles"], sort_keys=False), height=260)
    if st.button("Save profiles"):
        save_override({"profiles": yaml.safe_load(ptxt)})
        st.success("Saved.")


def search_tab(cfg: dict) -> None:
    sp = cfg.get("search_profiles") or {}
    profs = sp.get("profiles") or {}
    st.markdown("**Search profile** (which roles appear in the feeds, alerts and the Application Center). Other jobs are "
                "kept, never deleted, and reappear when you switch profile.")
    keys = list(profs)
    act = st.radio("Active profile", keys, index=keys.index(sp.get("active")) if sp.get("active") in keys else 0,
                   format_func=lambda k: profs[k].get("label", k), horizontal=True)
    if st.button("Activate profile"):
        save_override({"search_profiles": {"active": act}})
        st.success("Saved.")
    counts = ui.q("SELECT coalesce(qa_class,'unclassified') AS qa_class, count(*) AS open_jobs FROM job "
                  "WHERE status='open' AND is_primary=1 GROUP BY 1 ORDER BY 2 DESC")
    st.dataframe(counts, hide_index=True)
    st.divider()
    st.markdown("**Excluded employers / recruiters**: never drafted, contacted or alerted; hidden from the feeds and listed "
                "under *Blocked and excluded*. Only identity fields count (company, sender / reply-to address and domain, "
                "Vendor / Client / Employer lines, forwarded From lines, signature); a passing mention never excludes a job. "
                "Enter only domains and addresses you know: nothing is guessed. Stored in `data/settings.override.yaml` (git-ignored).")
    ex = cfg.get("exclusions") or {}
    emps = ex.get("employers") or []
    edited = []
    for i, e in enumerate([*emps, {"name": "", "aliases": [], "domains": [], "emails": []}]):
        with st.container(border=True):
            c1, c2 = st.columns(2)
            name = c1.text_input("Employer name" + (" (new)" if i == len(emps) else ""), e.get("name", ""), key=f"exn_{i}")
            aliases = c2.text_input("Aliases (comma separated)", ", ".join(e.get("aliases") or []), key=f"exa_{i}")
            c3, c4 = st.columns(2)
            doms = c3.text_input("Email domains (comma separated)", ", ".join(e.get("domains") or []), key=f"exd_{i}")
            mails = c4.text_input("Recruiter addresses (comma separated)", ", ".join(e.get("emails") or []), key=f"exe_{i}")
            if name.strip():
                split = lambda v: [x.strip() for x in v.split(",") if x.strip()]  # noqa: E731
                edited.append({"name": name.strip(), "aliases": split(aliases), "domains": [d.lstrip("@").lower() for d in split(doms)],
                               "emails": [m.lower() for m in split(mails)]})
    bs = st.text_area("Blocked senders (one address per line)", "\n".join(ex.get("blocked_senders") or []), height=90)
    bc = st.text_area("Blocked companies (one name per line)", "\n".join(ex.get("blocked_companies") or []), height=90)
    if st.button("Save exclusions", type="primary"):
        import yaml as _y

        from radar.config import OVERRIDE_FILE
        from radar.tools import exclusions

        # lists are replaced, not merged, so removing an entry really removes it
        cur = _y.safe_load(OVERRIDE_FILE.read_text(encoding="utf-8")) if OVERRIDE_FILE.exists() else {}
        cur = cur or {}
        cur["exclusions"] = {"employers": edited, "blocked_senders": [x.strip().lower() for x in bs.splitlines() if x.strip()],
                             "blocked_companies": [x.strip() for x in bc.splitlines() if x.strip()]}
        OVERRIDE_FILE.write_text(_y.safe_dump(cur, sort_keys=False), encoding="utf-8")
        res = exclusions.apply_all(load_config())
        st.success(f"Saved and applied: {res['excluded']} jobs excluded, {res['review']} need review.")
    flagged = ui.q("SELECT id, title, company_name, exclusion_status, exclusion_reason FROM job "
                   "WHERE exclusion_status IN ('excluded','review') ORDER BY exclusion_status, id DESC")
    st.markdown(f"**Excluded opportunities view** ({len(flagged)})")
    st.dataframe(flagged, hide_index=True, width="stretch")


def applications_tab(cfg: dict) -> None:
    a = cfg.get("application") or {}
    sent = a.get("sentences") or {}
    st.markdown("**Mode**: A manual (no automatic drafts) · B approval (drafts wait for your approval). Mode C (automatic "
                "sending) is not available. The radar never sends email: you send approved drafts yourself.")
    c1, c2, c3 = st.columns(3)
    mode = c1.selectbox("Mode", ["approval", "manual"], index=0 if a.get("mode", "approval") == "approval" else 1,
                        format_func={"approval": "B: approval", "manual": "A: manual"}.get)
    paused = c2.checkbox("Pause automatic drafting", bool(a.get("paused")))
    per_run = c3.number_input("Drafts per run", 0, 50, int(a.get("drafts_per_run", 10)))
    st.markdown("**Your details** (stored only in the git-ignored override file)")
    d1, d2 = st.columns(2)
    name = d1.text_input("Name for the signature", a.get("sender_name", ""))
    phone = d2.text_input("Phone (optional)", a.get("phone", ""))
    own = st.text_input("Your own email addresses (comma separated; never used as a recipient)", ", ".join(a.get("own_addresses") or []))
    st.markdown("**Approved sentences**, used only when relevant")
    from radar.tools.compose import DEFAULT_SENTENCES

    st.caption("Variant lists: one sentence per line; each job always gets the same variant. {title} and {skills} are filled in "
               "(skills only from the selected resume).")
    single = {"c2c": "C2C confirmed", "c2c_unknown": "Contract, C2C not stated (question)", "h1b": "Full-time (H-1B transfer)",
              "payroll_question": "Full-time via a staffing firm, employer not stated (question)",
              "location": "Location (only for onsite / hybrid roles near you)", "signature": "Sign-off line"}
    multi = {"opening": "Opening (variants)", "experience": "Experience (variants)",
             "closing": "Closing when the resume is attached (variants)",
             "clarification_closing": "Closing for a C2C question, no resume attached (variants)"}
    new = {k: st.text_input(v, sent.get(k, DEFAULT_SENTENCES.get(k, "")), key=f"sent_{k}") for k, v in single.items()}
    for k, v in multi.items():
        cur = sent.get(k, DEFAULT_SENTENCES[k])
        cur = [cur] if isinstance(cur, str) else list(cur)
        txt = st.text_area(v, "\n".join(cur), height=90, key=f"sent_{k}")
        new[k] = [x.strip() for x in txt.splitlines() if x.strip()]
    r1, r2, r3 = st.columns(3)
    mx = r1.number_input("Maximum words", 40, 300, int(a.get("max_words", 120)))
    lo = r2.number_input("Minimum resume score (below = resume missing)", 0.0, 1.0, float(a.get("min_resume_score", 0.35)), 0.05)
    hi = r3.number_input("Auto resume score (at or above = use as-is)", 0.0, 1.0, float(a.get("auto_resume_score", 0.55)), 0.05)
    banned = st.text_area("Phrases never used (one per line)", "\n".join(a.get("banned_phrases") or []), height=100)
    if st.button("Save application settings", type="primary"):
        save_override({"application": {
            "mode": mode, "paused": paused, "drafts_per_run": int(per_run), "sender_name": name.strip(), "phone": phone.strip(),
            "own_addresses": [x.strip().lower() for x in own.split(",") if x.strip()], "sentences": new, "max_words": int(mx),
            "min_resume_score": float(lo), "auto_resume_score": float(hi),
            "banned_phrases": [x.strip() for x in banned.splitlines() if x.strip()]}})
        st.success("Saved. New drafts use these settings; pending drafts can be regenerated in the Application Center.")


cfg = load_config()
st.caption("Changes are saved to `data/settings.override.yaml` (merged over config/radar.yaml) and picked up by the worker "
           "on its next cycle; no restart or code change needed. Changing weights/preferences triggers re-scoring.")

tabs = st.tabs(["Preferences", "Ranking weights", "Roles & keywords", "Resumes", "Sources & schedules",
                "Notifications", "Government data", "Credentials", "Search profile & exclusions", "Applications",
                "Sending"])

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
    resume_tab(cfg)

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

with tabs[8]:
    search_tab(cfg)

with tabs[9]:
    applications_tab(cfg)


def sending_tab(cfg: dict) -> None:
    from radar.tools import gmail_send

    s, stt = gmail_send.settings(cfg), gmail_send.status(cfg)
    st.markdown("Sending uses a **separate** Gmail authorization (`gmail.send` plus your address). The read-only "
                "connector never sends. Every send needs your click in the Application Center; nothing is sent "
                "automatically and Mode C (automatic sending) is not available.")
    st.table({"Mode": [stt["mode"]], "Authorization": [stt["authorization"]],
              "Last 24 h": [f"{stt['used_24h']} of {stt['daily_limit']}"], "Emergency stop": [stt["stop"] or "off"]})
    st.caption("Authorize in a terminal: `python -m radar.cli email-send-auth` (see docs/EMAIL_SETUP.md). "
               "`python -m radar.cli email-send-forget` deletes the send token; `send-stop` stops sending from a terminal.")
    with st.form("sending"):
        en = st.checkbox("Allow sending from the Application Center", bool(s["enabled"]))
        dry = st.checkbox("Dry run only (check everything, send nothing)", bool(s["dry_run"]),
                          help="While on, \"Send now\" is hidden and every attempt is a dry run.")
        lim = st.number_input("Daily limit (sent, uncertain and in-progress attempts count)", 1, 50, int(s["daily_limit"]))
        frm = st.text_input("Send from (blank = the authorized account; an alias must be a verified Gmail send-as address)",
                            s["from_address"] or "")
        mb = st.number_input("Largest resume attachment (MB)", 1, 20, int(s["max_attachment_mb"]))
        if st.form_submit_button("Save sending settings"):
            save_override({"sending": {"enabled": en, "dry_run": dry, "daily_limit": int(lim),
                                       "from_address": frm.strip().lower(), "max_attachment_mb": int(mb)}})
            st.success("Saved.")
            st.rerun()
    if stt["stop"]:
        if st.button("Release emergency stop"):
            gmail_send.set_emergency_stop(False)
            st.rerun()
    elif st.button("🛑 Emergency stop"):
        gmail_send.set_emergency_stop(True)
        st.rerun()


with tabs[10]:
    sending_tab(cfg)
