"""Employer sponsorship statistics: status rules and reconciliation (D-12).

Every stat row remembers which government employer record(s) it was computed from (`keys`, e.g.
"fein:123456789" or "name:acme analytics|TX"), stored in SponsorStat.source_file as "gov:<k1>;<k2>".
That makes combining safe:
  * the same employer record seen twice (re-import, or a merge of two companies that both received it) is
    counted once;
  * different employer records for the same program + fiscal year (two legal filers that the user says
    are one company) are summed;
  * a partial overlap cannot be split without double counting, so the larger row is kept and the case is
    reported as unresolved for the audit trail.
Rows written before keys existed ("aggregated") get a unique legacy key and are treated as distinct.
"""

from __future__ import annotations

SUM_FIELDS = ("filings", "certified", "denied", "withdrawn", "relevant", "initial", "continuing")
MAX_FIELDS = ("max", "worksite_states", "latest")


def keys_from_source(source_file: str | None, legacy_id: str) -> set[str]:
    if source_file and source_file.startswith("gov:"):
        return {k for k in source_file[4:].split(";") if k}
    return {f"legacy:{legacy_id}"}


def source_from_keys(keys) -> str:
    return ("gov:" + ";".join(sorted(keys)))[:300]


def stat_to_dict(st) -> dict:
    return {"program": st.program, "fiscal_year": st.fiscal_year, "filings": st.filings, "certified": st.certified_or_approved,
            "denied": st.denied, "withdrawn": st.withdrawn, "initial": st.initial_approvals, "continuing": st.continuing_approvals,
            "relevant": st.relevant_title_count, "median": st.median_relevant_wage, "max": st.max_relevant_wage,
            "worksite_states": st.worksite_states, "dep_share": st.h1b_dependent_share, "latest": st.latest_decision_date,
            "keys": keys_from_source(st.source_file, f"{st.company_id}:{st.program}:{st.fiscal_year}")}


def combine_stats(rows: list[dict]) -> tuple[list[dict], dict]:
    """-> (one row per program+fiscal year, report {"duplicates_skipped", "summed", "unresolved_overlaps"})."""
    report = {"duplicates_skipped": 0, "summed": 0, "unresolved_overlaps": []}
    by_slot: dict[tuple, list[dict]] = {}
    for r in rows:
        r = {**r, "keys": set(r.get("keys") or [])}
        by_slot.setdefault((r["program"], r.get("fiscal_year") or 0), []).append(r)
    out = []
    for (program, fy), group in sorted(by_slot.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        acc: dict | None = None
        for r in sorted(group, key=lambda x: -(x.get("filings") or 0)):
            if acc is None:
                acc = dict(r)
                continue
            if r["keys"] <= acc["keys"]:
                report["duplicates_skipped"] += 1  # same employer record already counted
                continue
            if r["keys"] & acc["keys"]:
                report["unresolved_overlaps"].append({"program": program, "fiscal_year": fy,
                                                      "kept": sorted(acc["keys"]), "dropped": sorted(r["keys"])})
                continue  # cannot split without double counting: keep the larger row
            report["summed"] += 1
            for f in SUM_FIELDS:
                if r.get(f) is not None or acc.get(f) is not None:
                    acc[f] = (acc.get(f) or 0) + (r.get(f) or 0)
            for f in MAX_FIELDS:
                vals = [v for v in (acc.get(f), r.get(f)) if v not in (None, "")]
                acc[f] = (max(vals, key=str) if f == "latest" else max(vals)) if vals else None
            # a median cannot be combined exactly: keep the larger filer's, else take the other's
            if not acc.get("median"):
                acc["median"] = r.get("median")
            if acc.get("dep_share") is not None or r.get("dep_share") is not None:
                fa, fr = acc.get("filings") or 0, r.get("filings") or 0
                acc["dep_share"] = (((acc.get("dep_share") or 0) * (fa - fr) + (r.get("dep_share") or 0) * fr) / fa) if fa else None
            acc["keys"] = acc["keys"] | r["keys"]
        out.append(acc)
    return out, report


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
