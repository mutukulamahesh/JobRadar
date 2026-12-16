"""Government sponsorship data (DOL LCA, DOL PERM, USCIS H-1B Employer Data Hub).

dol.gov and uscis.gov block automated downloads (Akamai "Access Denied"), so files are dropped into
data/gov/inbox/ from a browser. This module:
  1. detects new files (SHA-256), maps their year-specific columns to canonical names,
  2. converts them once to Parquet with DuckDB (only needed columns -> small, fast),
  3. aggregates per employer into data/gov/sponsors.duckdb (the full searchable sponsor directory).
LCA certification != petition approval; USCIS approvals are actual petitions; PERM = green-card history.
"""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path

import duckdb

from radar.config import DATA_DIR
from radar.runtime import tool
from radar.tools.text import classify_title, normalize_company_name

INBOX = DATA_DIR / "gov" / "inbox"
PARQUET = DATA_DIR / "gov" / "parquet"
SPONSOR_DB = DATA_DIR / "gov" / "sponsors.duckdb"

ALIASES: dict[str, dict[str, list[str]]] = {
    "LCA": {
        "case_number": ["CASE_NUMBER", "CASE_NO"],
        "case_status": ["CASE_STATUS", "STATUS"],
        "visa_class": ["VISA_CLASS"],
        "job_title": ["JOB_TITLE"],
        "soc_code": ["SOC_CODE"],
        "employer_name": ["EMPLOYER_NAME"],
        "trade_name": ["TRADE_NAME_DBA", "EMPLOYER_BUSINESS_DBA"],
        "employer_state": ["EMPLOYER_STATE"],
        "employer_fein": ["EMPLOYER_FEIN", "FEIN"],
        "worksite_city": ["WORKSITE_CITY", "WORKSITE_CITY_1"],
        "worksite_state": ["WORKSITE_STATE", "WORKSITE_STATE_1"],
        "wage_from": ["WAGE_RATE_OF_PAY_FROM", "WAGE_RATE_OF_PAY_FROM_1"],
        "wage_unit": ["WAGE_UNIT_OF_PAY", "WAGE_UNIT_OF_PAY_1"],
        "decision_date": ["DECISION_DATE"],
        "h1b_dependent": ["H_1B_DEPENDENT", "H1B_DEPENDENT"],
    },
    "PERM": {
        "case_number": ["CASE_NUMBER", "CASE_NO"],
        "case_status": ["CASE_STATUS"],
        "job_title": ["JOB_TITLE", "PW_JOB_TITLE", "JOB_INFO_JOB_TITLE", "PWD_JOB_TITLE"],
        "soc_code": ["PW_SOC_CODE", "PWD_SOC_CODE", "SOC_CODE"],
        "employer_name": ["EMPLOYER_NAME", "EMP_BUSINESS_NAME"],
        "trade_name": ["EMP_TRADE_NAME", "EMPLOYER_DBA"],
        "employer_state": ["EMPLOYER_STATE", "EMPLOYER_STATE_PROVINCE", "EMP_STATE"],
        "employer_fein": ["EMPLOYER_FEIN", "EMP_FEIN", "FEIN"],
        "worksite_city": ["WORKSITE_CITY", "PRIMARY_WORKSITE_CITY", "JOB_INFO_WORK_CITY"],
        "worksite_state": ["WORKSITE_STATE", "PRIMARY_WORKSITE_STATE", "JOB_INFO_WORK_STATE"],
        "wage_from": ["WAGE_OFFER_FROM", "JOB_OPP_WAGE_FROM", "WAGE_OFFERED_FROM_9089", "WAGE_OFFER_FROM_9089"],
        "wage_unit": ["WAGE_OFFER_UNIT_OF_PAY", "JOB_OPP_WAGE_PER", "WAGE_OFFER_UNIT_OF_PAY_9089"],
        "decision_date": ["DECISION_DATE"],
    },
    "USCIS": {
        "fiscal_year": ["FISCAL_YEAR"],
        "employer_name": ["EMPLOYER_PETITIONER_NAME", "EMPLOYER", "EMPLOYER_NAME"],
        "employer_state": ["PETITIONER_STATE", "STATE"],
        "tax_id": ["TAX_ID"],
        "initial_approval": ["INITIAL_APPROVAL", "INITIAL_APPROVALS"],
        "initial_denial": ["INITIAL_DENIAL", "INITIAL_DENIALS"],
        "continuing_approval": ["CONTINUING_APPROVAL", "CONTINUING_APPROVALS"],
        "continuing_denial": ["CONTINUING_DENIAL", "CONTINUING_DENIALS"],
        "naics": ["INDUSTRY_NAICS_CODE", "NAICS", "NAICS_CODE"],
    },
}
REQUIRED = {"LCA": ["case_number", "case_status", "employer_name", "job_title"],
            "PERM": ["case_number", "case_status", "employer_name"],
            "USCIS": ["employer_name", "initial_approval"]}
RELEVANT_SOC = ("15-1253", "15-1252", "15-1132", "15-1199.01", "15-1211", "15-1221", "15-1244", "15-2051")


def detect_kind(name: str) -> str | None:
    n = name.lower()
    if "lca_disclosure" in n or n.startswith("lca_") and "disclosure" in n:
        return "LCA"
    if "perm_disclosure" in n:
        return "PERM"
    if "h1b_datahub" in n or "employer information" in n or "datahub" in n or "uscis" in n:
        return "USCIS"
    return None


def detect_fy(name: str) -> int | None:
    m = re.search(r"FY\s?(\d{4})", name, re.I) or re.search(r"export-(\d{4})", name, re.I)
    return int(m.group(1)) if m else None


def detect_quarter(name: str) -> int | None:
    m = re.search(r"_Q([1-4])\b|_Q([1-4])[._]", name, re.I)
    return int(m.group(1) or m.group(2)) if m else None


PERFORMANCE_URL = "https://www.dol.gov/agencies/eta/foreign-labor/performance"
USCIS_HUB_URL = "https://www.uscis.gov/tools/reports-and-studies/h-1b-employer-data-hub"


def expected_files(fiscal_years: list[int]) -> list[dict]:
    """The exact files to download by hand (dol.gov / uscis.gov block automated downloads).
    DOL publishes one disclosure file per fiscal-year quarter; all four are listed. If a release turns out
    to be cumulative, the overlap is harmless: cases are de-duplicated by case number."""
    out = []
    for fy in sorted(fiscal_years):
        for kind, prefix, required in (("LCA", "LCA_Disclosure_Data", True), ("PERM", "PERM_Disclosure_Data", False)):
            for q in (1, 2, 3, 4):
                out.append({"kind": kind, "fiscal_year": fy, "quarter": q, "file_name": f"{prefix}_FY{fy}_Q{q}.xlsx",
                            "required": required, "where": f"{PERFORMANCE_URL} → Disclosure Data → {kind} Program"})
    out.append({"kind": "USCIS", "fiscal_year": None, "quarter": None, "file_name": "h1b_datahub_export-<FY>.csv (one per FY, or one multi-year export)",
                "required": False, "where": f"{USCIS_HUB_URL} → Crosstab view → Download → CSV"})
    return out


def _canon(col: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", col.upper()).strip("_")


def _source_sql(path: Path) -> str:
    p = path.as_posix().replace("'", "''")
    if path.suffix.lower() == ".xlsx":
        return f"read_xlsx('{p}', all_varchar=true)"
    return f"read_csv_auto('{p}', all_varchar=true, ignore_errors=true)"


def _connect(db: str | Path = ":memory:") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(db))
    con.execute("INSTALL excel; LOAD excel;")
    con.execute("SET memory_limit='1GB'; SET threads=2;")  # laptop-friendly
    return con


@tool("gov.scan_inbox", category="gov", description="List government files in the drop folder with hashes", log_calls=False)
def scan_inbox(ctx, known_hashes: list[str]) -> list[dict]:
    INBOX.mkdir(parents=True, exist_ok=True)
    known = set(known_hashes)
    out = []
    for f in sorted(INBOX.iterdir()):
        if f.suffix.lower() not in (".xlsx", ".csv") or not f.is_file():
            continue
        h = hashlib.sha256()
        with f.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        digest = h.hexdigest()
        if digest in known:
            continue
        out.append({"path": str(f), "sha256": digest, "kind": detect_kind(f.name), "fiscal_year": detect_fy(f.name)})
    return out


@tool("gov.convert_file", category="gov", description="Map columns and convert a government file to Parquet")
def convert_file(ctx, path: str, kind: str, fiscal_year: int | None, sha256: str) -> dict:
    src = Path(path)
    PARQUET.mkdir(parents=True, exist_ok=True)
    con = _connect()
    try:
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {_source_sql(src)}").fetchall()]
        by_canon = {_canon(c): c for c in cols}
        select, missing = [], []
        for canon, alts in ALIASES[kind].items():
            actual = next((by_canon[a] for a in alts if a in by_canon), None)
            if actual is None:
                if canon in REQUIRED[kind]:
                    missing.append(canon)
                select.append(f"NULL AS {canon}")
            else:
                select.append(f'"{actual}" AS {canon}')
        if missing:
            raise ValueError(f"{src.name}: required columns {missing} not found. Available: {cols[:60]}")
        fy = fiscal_year if fiscal_year else "NULL"
        out = PARQUET / f"{kind}_{fiscal_year or 'na'}_{sha256[:10]}.parquet"
        tmp = out.with_name("_partial_" + out.name)  # rebuild_directory globs "{kind}_*.parquet": never matches this
        tmp.unlink(missing_ok=True)
        # write to a temp name first: a failed/interrupted conversion never leaves a half file that
        # rebuild_directory would pick up, so a retry is always safe
        con.execute(f"COPY (SELECT {', '.join(select)}, {fy} AS file_fy, '{src.name.replace("'", "")}' AS source_file "
                    f"FROM {_source_sql(src)}) TO '{tmp.as_posix()}' (FORMAT parquet)")
        stats = _quality(con, tmp, kind)
        tmp.replace(out)
        return {"parquet": str(out), "rows": stats["rows"], "rows_accepted": stats["accepted"],
                "rejected": stats["rejected"], "validation": _validate(stats, kind, fiscal_year),
                "columns_mapped": {c: s.split(" AS ")[0].strip('"') for c, s in zip(ALIASES[kind], select) if not s.startswith("NULL")}}
    finally:
        con.close()


def _quality(con, parquet: Path, kind: str) -> dict:
    """Row accounting: what will be used vs rejected/filtered, by reason."""
    p = parquet.as_posix()
    if kind == "USCIS":
        total, no_emp, bad_num = con.execute(f"""SELECT count(*), count(*) FILTER (WHERE employer_name IS NULL OR trim(employer_name) = ''),
            count(*) FILTER (WHERE TRY_CAST(regexp_replace(coalesce(initial_approval,'0'), '[^0-9]', '', 'g') AS INTEGER) IS NULL)
            FROM '{p}'""").fetchone()
        rejected = {"missing employer name": no_emp, "non-numeric approval count": bad_num}
        return {"rows": total, "accepted": total - no_emp - bad_num, "rejected": {k: v for k, v in rejected.items() if v},
                "status_recognized": 1.0}
    visa = "count(*) FILTER (WHERE visa_class IS NOT NULL AND upper(visa_class) NOT LIKE 'H-1B%')" if kind == "LCA" else "0"
    total, no_case, no_emp, non_h1b, bad_wage, recognized = con.execute(f"""SELECT count(*),
        count(*) FILTER (WHERE case_number IS NULL OR trim(case_number) = ''),
        count(*) FILTER (WHERE employer_name IS NULL OR trim(employer_name) = ''),
        {visa},
        count(*) FILTER (WHERE wage_from IS NOT NULL AND TRY_CAST(regexp_replace(wage_from, '[^0-9.]', '', 'g') AS DOUBLE) IS NULL),
        count(*) FILTER (WHERE case_status ILIKE '%certified%' OR case_status ILIKE '%denied%' OR case_status ILIKE '%withdrawn%')
        FROM '{p}'""").fetchone()
    rejected = {"missing case number": no_case, "missing employer name": no_emp,
                "not H-1B (E-3/H-1B1 filtered)": non_h1b, "unparseable wage (row kept, wage ignored)": bad_wage}
    accepted = total - no_case - no_emp - non_h1b
    return {"rows": total, "accepted": max(accepted, 0), "rejected": {k: v for k, v in rejected.items() if v},
            "status_recognized": (recognized / total) if total else 0.0}


def _validate(stats: dict, kind: str, fiscal_year: int | None) -> dict:
    checks = {
        "required columns present": {"ok": True, "detail": "all required columns mapped"},
        "fiscal year detected from file name": {"ok": fiscal_year is not None or kind == "USCIS",
                                                "detail": f"FY{fiscal_year}" if fiscal_year else "not in name (USCIS exports carry FY per row)"},
        "file has rows": {"ok": stats["rows"] > 0, "detail": f"{stats['rows']:,} rows"},
        "case status values recognized": {"ok": stats["status_recognized"] >= 0.9,
                                          "detail": f"{stats['status_recognized']:.0%} certified/denied/withdrawn"},
    }
    return checks


def _annual_wage_sql(col: str, unit: str) -> str:
    v = f"TRY_CAST(regexp_replace({col}, '[^0-9.]', '', 'g') AS DOUBLE)"
    u = f"lower(coalesce({unit}, 'year'))"
    return (f"CASE WHEN {u} LIKE 'hour%' THEN {v}*2080 WHEN {u} LIKE 'week%' THEN {v}*52 "
            f"WHEN {u} LIKE 'bi%' THEN {v}*26 WHEN {u} LIKE 'month%' THEN {v}*12 ELSE {v} END")


@tool("gov.rebuild_directory", category="gov", description="Aggregate all ingested Parquet into the sponsor directory")
def rebuild_directory(ctx, fiscal_years: list[int]) -> dict:
    """Builds sponsors.duckdb tables: lca_employer, perm_employer, uscis_employer, evidence. Returns counts."""
    SPONSOR_DB.parent.mkdir(parents=True, exist_ok=True)
    tmp = SPONSOR_DB.with_suffix(".building.duckdb")
    if tmp.exists():
        tmp.unlink()
    con = _connect(tmp)
    fy_list = ",".join(str(int(y)) for y in fiscal_years) or "0"
    counts = {}
    try:
        for kind in ("LCA", "PERM"):
            files = sorted(PARQUET.glob(f"{kind}_*.parquet"))
            if not files:
                continue
            flist = ", ".join(f"'{f.as_posix()}'" for f in files)
            visa_filter = "AND (visa_class IS NULL OR upper(visa_class) LIKE 'H-1B%')" if kind == "LCA" else ""
            con.execute(f"""
                CREATE TABLE {kind.lower()}_cases AS
                SELECT * EXCLUDE (rn) FROM (
                  SELECT *, {_annual_wage_sql('wage_from', 'wage_unit')} AS wage_annual,
                         row_number() OVER (PARTITION BY case_number ORDER BY decision_date DESC NULLS LAST) rn
                  FROM read_parquet([{flist}], union_by_name=true)
                  WHERE case_number IS NOT NULL {visa_filter}
                    AND (file_fy IS NULL OR file_fy IN ({fy_list}))
                ) WHERE rn = 1""")
            # relevance by title (Python classifier) + SOC
            titles = [r[0] for r in con.execute(f"SELECT DISTINCT job_title FROM {kind.lower()}_cases WHERE job_title IS NOT NULL").fetchall()]
            rel = [(t, m.family) for t in titles if (m := classify_title(t, ctx.cfg)).family]
            con.execute("CREATE OR REPLACE TABLE rel_titles (job_title VARCHAR, family VARCHAR)")
            if rel:
                con.executemany("INSERT INTO rel_titles VALUES (?, ?)", rel)
            soc = ",".join(f"'{s}'" for s in RELEVANT_SOC)
            con.execute(f"""
                CREATE TABLE {kind.lower()}_employer AS
                SELECT employer_name, any_value(trade_name) trade_name, upper(employer_state) employer_state,
                       regexp_replace(coalesce(employer_fein,''), '[^0-9]', '', 'g') employer_fein, file_fy AS fiscal_year,
                       count(*) filings,
                       count(*) FILTER (WHERE case_status ILIKE 'certified%') certified,
                       count(*) FILTER (WHERE case_status ILIKE '%denied%') denied,
                       count(*) FILTER (WHERE case_status ILIKE '%withdrawn%') withdrawn,
                       count(*) FILTER (WHERE r.family IS NOT NULL OR left(c.soc_code, 7) IN ({soc})) relevant,
                       median(wage_annual) FILTER (WHERE (r.family IS NOT NULL OR left(c.soc_code,7) IN ({soc})) AND wage_annual BETWEEN 20000 AND 1000000) median_relevant_wage,
                       max(wage_annual) FILTER (WHERE (r.family IS NOT NULL OR left(c.soc_code,7) IN ({soc})) AND wage_annual BETWEEN 20000 AND 1000000) max_relevant_wage,
                       count(DISTINCT worksite_state) worksite_states,
                       {"avg(CASE WHEN upper(h1b_dependent) IN ('Y','YES') THEN 1.0 ELSE 0.0 END)" if kind == "LCA" else "NULL"} h1b_dependent_share,
                       max(decision_date) latest_decision
                FROM {kind.lower()}_cases c LEFT JOIN rel_titles r USING (job_title)
                GROUP BY ALL""")
            con.execute(f"""
                CREATE TABLE {kind.lower()}_evidence AS
                SELECT employer_name, upper(employer_state) employer_state,
                       regexp_replace(coalesce(employer_fein,''), '[^0-9]', '', 'g') employer_fein,
                       case_number, job_title, soc_code, wage_annual, worksite_city || ', ' || worksite_state AS worksite,
                       decision_date, case_status, source_file
                FROM (SELECT c.*, row_number() OVER (PARTITION BY employer_name, employer_state ORDER BY decision_date DESC) rn
                      FROM {kind.lower()}_cases c JOIN rel_titles r USING (job_title)
                      WHERE case_status ILIKE 'certified%')
                WHERE rn <= 15""")
            counts[kind] = con.execute(f"SELECT count(*), sum(filings) FROM {kind.lower()}_employer").fetchone()
        files = sorted(PARQUET.glob("USCIS_*.parquet"))
        if files:
            flist = ", ".join(f"'{f.as_posix()}'" for f in files)
            num = lambda c: f"coalesce(TRY_CAST(regexp_replace({c}, '[^0-9]', '', 'g') AS INTEGER), 0)"  # noqa: E731
            con.execute(f"""
                CREATE TABLE uscis_employer AS
                SELECT employer_name, upper(employer_state) employer_state,
                       coalesce(TRY_CAST(fiscal_year AS INTEGER), file_fy) fiscal_year,
                       sum({num('initial_approval')}) initial_approvals, sum({num('initial_denial')}) initial_denials,
                       sum({num('continuing_approval')}) continuing_approvals, sum({num('continuing_denial')}) continuing_denials
                FROM read_parquet([{flist}], union_by_name=true)
                WHERE coalesce(TRY_CAST(fiscal_year AS INTEGER), file_fy) IN ({fy_list})
                GROUP BY ALL""")
            counts["USCIS"] = con.execute("SELECT count(*), sum(initial_approvals + continuing_approvals) FROM uscis_employer").fetchone()
    finally:
        con.close()
    if SPONSOR_DB.exists():
        SPONSOR_DB.unlink()
    tmp.rename(SPONSOR_DB)
    return {k: {"employers": v[0], "cases": v[1]} for k, v in counts.items()}


@tool("gov.sponsor_targets", category="gov", description="Employers with relevant-title sponsorship, grouped for the knowledge base", log_calls=False)
def sponsor_targets(ctx, min_relevant: int = 1) -> list[dict]:
    """Group LCA/PERM/USCIS rows per employer identity (FEIN, else normalized name + state)."""
    if not SPONSOR_DB.exists():
        return []
    con = duckdb.connect(str(SPONSOR_DB), read_only=True)
    tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
    groups: dict[str, dict] = {}

    def key_for(name, state, fein):
        return f"fein:{fein}" if fein and len(fein) >= 7 else f"name:{normalize_company_name(name)}|{(state or '').upper()}"

    for kind in ("lca", "perm"):
        if f"{kind}_employer" not in tables:
            continue
        for row in con.execute(f"SELECT * FROM {kind}_employer").fetchall():
            (name, trade, state, fein, fy, filings, cert, denied, wd, relevant, med, mx, ws, dep, latest) = row
            k = key_for(name, state, fein)
            g = groups.setdefault(k, {"name": name, "trade_name": trade, "state": state, "fein": fein or None,
                                      "stats": [], "evidence": [], "relevant_total": 0, "lca_certified": 0, "perm_certified": 0})
            g["stats"].append({"program": kind.upper(), "fiscal_year": fy, "filings": filings, "certified": cert,
                               "denied": denied, "withdrawn": wd, "relevant": relevant, "median": med, "max": mx,
                               "worksite_states": ws, "dep_share": dep, "latest": latest})
            g["relevant_total"] += relevant or 0
            g[f"{kind}_certified"] += cert or 0
    if "uscis_employer" in tables:
        for name, state, fy, ia, idn, ca, cdn in con.execute("SELECT * FROM uscis_employer").fetchall():
            k = key_for(name, state, None)
            if k not in groups:  # USCIS has only partial tax ids; only link to known name+state groups
                alt = next((g for g in groups.values() if normalize_company_name(g["name"]) == normalize_company_name(name)
                            and (g["state"] or "") == (state or "")), None)
                if alt is None:
                    continue
                g = alt
            else:
                g = groups[k]
            g["stats"].append({"program": "USCIS", "fiscal_year": fy, "filings": ia + idn + ca + cdn,
                               "certified": ia + ca, "denied": idn + cdn, "initial": ia, "continuing": ca})
    for kind in ("lca", "perm"):
        if f"{kind}_evidence" not in tables:
            continue
        for name, state, fein, case, title, soc, wage, ws, dd, status, src in con.execute(f"SELECT * FROM {kind}_evidence").fetchall():
            k = key_for(name, state, fein)
            if k in groups:
                groups[k]["evidence"].append({"program": kind.upper(), "case_number": case, "job_title": title, "soc_code": soc,
                                              "wage_annual": wage, "worksite": ws, "decision_date": dd, "case_status": status,
                                              "source_file": src})
    con.close()
    out = [g for g in groups.values() if g["relevant_total"] >= min_relevant]
    for g in out:
        lca = [s for s in g["stats"] if s["program"] == "LCA"]
        dep = max((s.get("dep_share") or 0) for s in lca) if lca else 0
        states = max((s.get("worksite_states") or 0) for s in lca) if lca else 0
        filings = sum(s["filings"] for s in lca)
        g["staffing_likely"] = bool(dep >= 0.5 or (states >= 8 and filings >= 40))
        g["staffing_reason"] = (f"H-1B dependent share {dep:.0%}" if dep >= 0.5 else
                                f"{states} worksite states, {filings} LCAs" if g["staffing_likely"] else None)
        meds = [s["median"] for s in g["stats"] if s.get("median")]
        g["priority"] = round(2 * math.log1p(g["relevant_total"]) + (3 if meds and max(meds) >= 120000 else 0)
                              + (1 if g["perm_certified"] else 0) - (4 if g["staffing_likely"] else 0), 3)
    return sorted(out, key=lambda g: -g["priority"])
