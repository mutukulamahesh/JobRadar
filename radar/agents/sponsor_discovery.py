"""Sponsor Discovery Agent: government LCA / PERM / USCIS data -> sponsor employers + evidence."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import delete

from radar.db import session_scope
from radar.models import SponsorEvidence, SponsorStat
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.gov import INBOX

NAME = "sponsor_discovery"
PURPOSE = "Ingest DOL LCA/PERM and USCIS files; maintain employer sponsorship history and evidence"
ALLOWED_TOOLS = ["gov.*", "kb.gov_known_hashes", "kb.record_gov_file", "kb.upsert_company", "kb.update_company",
                 "kb.write_sponsor_records", "kb.update_source_state"]


@tool("kb.write_sponsor_records", category="kb", description="Replace sponsorship stats/evidence for a company", log_calls=False)
def write_sponsor_records(ctx, company_id: int, stats: list[dict], evidence: list[dict]) -> None:
    with session_scope() as s:
        s.execute(delete(SponsorStat).where(SponsorStat.company_id == company_id))
        for st in stats:
            s.add(SponsorStat(
                company_id=company_id, program=st["program"], fiscal_year=st.get("fiscal_year") or 0,
                filings=st.get("filings") or 0, certified_or_approved=st.get("certified") or 0,
                denied=st.get("denied") or 0, withdrawn=st.get("withdrawn") or 0,
                initial_approvals=st.get("initial"), continuing_approvals=st.get("continuing"),
                relevant_title_count=st.get("relevant") or 0, median_relevant_wage=st.get("median"),
                max_relevant_wage=st.get("max"), worksite_states=st.get("worksite_states"),
                h1b_dependent_share=st.get("dep_share"), latest_decision_date=str(st.get("latest") or "")[:20] or None,
                source_file="aggregated"))
        s.flush()
        existing = {c for (c,) in s.query(SponsorEvidence.case_number).filter(SponsorEvidence.company_id == company_id)}
        for ev in evidence:
            if ev["case_number"] in existing:
                continue
            s.merge(SponsorEvidence(company_id=company_id, **{k: (str(v)[:300] if isinstance(v, str) else v) for k, v in ev.items()}))


def sponsor_status(stats: list[dict], latest_fy: int) -> tuple[str, str]:
    lca = [s for s in stats if s["program"] == "LCA"]
    perm = [s for s in stats if s["program"] == "PERM"]
    uscis = [s for s in stats if s["program"] == "USCIS"]
    approvals = sum(s.get("certified") or 0 for s in uscis)
    lca_cert = sum(s.get("certified") or 0 for s in lca)
    recent = sum(s.get("certified") or 0 for s in lca if s.get("fiscal_year") == latest_fy)
    rel = sum(s.get("relevant") or 0 for s in lca)
    meds = [s["median"] for s in lca if s.get("median")]
    perm_cert = sum(s.get("certified") or 0 for s in perm)
    if approvals:
        status = "h1b_approvals"
    elif recent:
        status = "recent_lca"
    elif lca_cert:
        status = "lca_history"
    elif perm_cert:
        status = "perm_only"
    else:
        status = "unknown"
    fys = sorted({s["fiscal_year"] for s in stats if s.get("fiscal_year")})
    span = f"FY{str(fys[0])[2:]}-{str(fys[-1])[2:]}" if fys else ""
    parts = [f"LCA {span}: {lca_cert} certified ({rel} relevant titles" + (f", median ${max(meds) / 1000:.0f}K" if meds else "") + ")"]
    if approvals:
        parts.append(f"USCIS: {approvals} petitions approved")
    if perm:
        parts.append(f"PERM: {perm_cert} certified")
    return status, "; ".join(parts)


def run(ctx: AgentContext, state: dict) -> AgentResult:
    try:
        result = _run(ctx)
    except Exception as exc:
        ctx.call("kb.update_source_state", "gov_inbox", success=False, error=str(exc))
        raise
    ctx.call("kb.update_source_state", "gov_inbox", success=result.status != "failed", error="; ".join(result.errors)[:500] or None)
    return result


def _run(ctx: AgentContext) -> AgentResult:
    known = ctx.call("kb.gov_known_hashes")
    files = ctx.call("gov.scan_inbox", known)
    if not files:
        msg = "no new government files" if known else f"awaiting files: download DOL/USCIS data into {INBOX}"
        return AgentResult(agent=NAME, status="success", summary=msg, metrics={"files_known": len(known), "awaiting_files": not known})
    ingested, errors, done = 0, [], []
    for f in files:
        name = Path(f["path"]).name
        base = {"path": f["path"], "kind": f["kind"] or "UNKNOWN", "fiscal_year": f["fiscal_year"]}
        if not f["kind"]:
            ctx.call("kb.record_gov_file", sha256=f["sha256"], **base, rows=None, status="skipped", stage="detected",
                     error="unrecognized file name (expect LCA_Disclosure_Data_FYxxxx_Qn, PERM_Disclosure_Data_FYxxxx_Qn, or a USCIS hub export)")
            continue
        try:
            ctx.call("kb.record_gov_file", sha256=f["sha256"], **base, status="processing", stage="converting", error=None)
            res = ctx.call("gov.convert_file", f["path"], f["kind"], f["fiscal_year"], f["sha256"])
            failed_checks = [k for k, v in res["validation"].items() if not v["ok"] and k != "fiscal year detected from file name"]
            if failed_checks:
                raise ValueError(f"validation failed: {', '.join(failed_checks)}")
            ctx.call("kb.record_gov_file", sha256=f["sha256"], status="processing", stage="validated", rows=res["rows"],
                     rows_accepted=res["rows_accepted"], rejected=res["rejected"], validation=res["validation"])
            ingested += 1
            done.append(f["sha256"])
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the others
            errors.append(f"{name}: {exc}"[:500])
            ctx.call("kb.record_gov_file", sha256=f["sha256"], status="failed", error=str(exc)[:2000])
    if not ingested:
        return AgentResult(agent=NAME, status="failed" if errors else "success", summary=f"0 files ingested, {len(errors)} failed", errors=errors)
    fys = ctx.cfg["sources"]["gov_inbox"].get("fiscal_years", [2024, 2025, 2026])
    for h in done:
        ctx.call("kb.record_gov_file", sha256=h, status="processing", stage="aggregating")
    try:
        directory = ctx.call("gov.rebuild_directory", fys)
        targets = ctx.call("gov.sponsor_targets")
    except Exception as exc:  # aggregation failed: mark the new files failed so they are retried
        for h in done:
            ctx.call("kb.record_gov_file", sha256=h, status="failed", error=f"aggregation: {exc}"[:2000])
        raise
    for h in done:
        ctx.call("kb.record_gov_file", sha256=h, status="processing", stage="linking")
    new_ids, created, pending_review, jobs_marked = [], 0, 0, 0
    for g in targets:
        status, summary = sponsor_status(g["stats"], max(fys))
        src = "lca" if any(s["program"] == "LCA" for s in g["stats"]) else "perm"
        res = ctx.call("kb.upsert_company", name=g["name"], source=src, fein=g["fein"], state=g["state"], alias=g.get("trade_name"),
                       fields={"hq_state": g["state"], "career_priority": g["priority"], "is_staffing_likely": g["staffing_likely"],
                               "staffing_reason": g["staffing_reason"]})
        pending_review += res["match"] == "new_pending_review"
        upd = ctx.call("kb.update_company", res["company_id"], {
            "sponsor_status": status, "sponsor_summary": summary[:500], "perm_history": g["perm_certified"] > 0,
            "sponsor_link_confidence": res["confidence"]})
        jobs_marked += upd["jobs_marked"]
        ctx.call("kb.write_sponsor_records", res["company_id"], g["stats"], g["evidence"])
        if res["created"]:
            created += 1
            new_ids.append(res["company_id"])
    for h in done:
        ctx.call("kb.record_gov_file", sha256=h, status="ingested", stage="done")
    return AgentResult(
        agent=NAME, status="partial" if errors else "success",
        summary=(f"ingested {ingested} file(s); {len(targets)} sponsor employers with relevant titles ({created} new, "
                 f"{pending_review} name-only matches queued for review); {jobs_marked} open jobs marked for rescoring"),
        companies_discovered=created, new_company_ids=new_ids[:5000],
        metrics={"files_ingested": ingested, "directory": directory, "targets": len(targets),
                 "identity_pending_review": pending_review, "jobs_marked_for_rescoring": jobs_marked}, errors=errors)
