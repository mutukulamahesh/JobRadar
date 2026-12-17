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
PARQUET = DATA_DIR / "gov" / "parquet"  # published, validated files only: the directory is built from these
STAGING = PARQUET / "staging"  # converted, not yet validated (sub-folder: never matched by the publish glob)
QUARANTINE = DATA_DIR / "gov" / "quarantine"  # files that failed validation + rejected rows, kept for inspection
SPONSOR_DB = DATA_DIR / "gov" / "sponsors.duckdb"

# DOL LCA VISA_CLASS values: "H-1B", "H-1B1 Chile", "H-1B1 Singapore", "E-3 Australian". Matching is exact on the
# normalized value: a prefix test would count H-1B1 as H-1B (D-11).
H1B_NORM = "H1B"


def visa_norm_sql(col: str = "visa_class") -> str:
    return f"regexp_replace(upper(coalesce({col}, '')), '[^A-Z0-9]', '', 'g')"


def normalize_visa_class(v: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (v or "").upper())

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
REQUIRED = {"LCA": ["case_number", "case_status", "visa_class", "employer_name", "job_title"],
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


@tool("gov.convert_file", category="gov", description="Map columns and convert a government file to staged Parquet (not published)")
def convert_file(ctx, path: str, kind: str, fiscal_year: int | None, sha256: str,
                 fiscal_years: list[int] | None = None) -> dict:
    """Staging only (D-10). Every row gets an accept/reject decision with a reason. Accepted rows go to a
    staged file; rejected rows are quarantined. Nothing is published here: the caller publishes the staged
    file only if validation passes, so a failed file can never reach the sponsor directory."""
    src = Path(path)
    for d in (PARQUET, STAGING, QUARANTINE):
        d.mkdir(parents=True, exist_ok=True)
    con = _connect()
    out = PARQUET / f"{kind}_{fiscal_year or 'na'}_{sha256[:10]}.parquet"
    staged = STAGING / out.name
    all_rows = STAGING / f"_all_{out.name}"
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
        for p in (staged, all_rows):
            p.unlink(missing_ok=True)
        con.execute(f"COPY (SELECT {', '.join(select)}, {fy} AS file_fy, '{src.name.replace("'", "")}' AS source_file "
                    f"FROM {_source_sql(src)}) TO '{all_rows.as_posix()}' (FORMAT parquet)")
        con.execute(f"CREATE TEMP VIEW decided AS SELECT *, {_reject_reason_sql(kind, fiscal_years)} AS _reject_reason "
                    f"FROM read_parquet('{all_rows.as_posix()}')")
        stats = _quality(con, kind)
        con.execute(f"COPY (SELECT * EXCLUDE (_reject_reason) FROM decided WHERE _reject_reason IS NULL) "
                    f"TO '{staged.as_posix()}' (FORMAT parquet)")
        rejected_file = None
        if stats["rows"] > stats["accepted"]:
            rejected_file = QUARANTINE / f"{out.stem}.rejected_rows.parquet"
            con.execute(f"COPY (SELECT * FROM decided WHERE _reject_reason IS NOT NULL) TO '{rejected_file.as_posix()}' (FORMAT parquet)")
        return {"staged": str(staged), "parquet": str(out), "rows": stats["rows"], "rows_accepted": stats["accepted"],
                "rejected": stats["rejected"], "warnings": stats["warnings"], "rejected_rows_file": str(rejected_file or ""),
                "validation": _validate(stats, kind, fiscal_year, fiscal_years),
                "columns_mapped": {c: s.split(" AS ")[0].strip('"') for c, s in zip(ALIASES[kind], select) if not s.startswith("NULL")}}
    finally:
        con.close()
        all_rows.unlink(missing_ok=True)


def _reject_reason_sql(kind: str, fiscal_years: list[int] | None) -> str:
    """Per-row decision: NULL = accepted (used in aggregation), else the rejection reason."""
    if kind == "USCIS":
        fy_rule = ""
        if fiscal_years:
            fys = ",".join(str(int(y)) for y in fiscal_years)
            fy_rule = (f"WHEN coalesce(TRY_CAST(fiscal_year AS INTEGER), file_fy) IS NOT NULL AND "
                       f"coalesce(TRY_CAST(fiscal_year AS INTEGER), file_fy) NOT IN ({fys}) THEN 'fiscal year outside configured range'")
        return f"""CASE WHEN employer_name IS NULL OR trim(employer_name) = '' THEN 'missing employer name'
            WHEN TRY_CAST(regexp_replace(coalesce(initial_approval, '0'), '[^0-9]', '', 'g') AS INTEGER) IS NULL
                 THEN 'non-numeric approval count'
            {fy_rule} END"""
    visa = ""
    if kind == "LCA":
        v = visa_norm_sql()
        visa = (f"WHEN {v} = '' THEN 'missing visa class' "
                f"WHEN {v} LIKE 'H1B1%' THEN 'H-1B1 (Chile/Singapore), not H-1B' "
                f"WHEN {v} <> '{H1B_NORM}' THEN 'other visa class (E-3 etc.), not H-1B' ")
    return f"""CASE WHEN case_number IS NULL OR trim(case_number) = '' THEN 'missing case number'
        WHEN employer_name IS NULL OR trim(employer_name) = '' THEN 'missing employer name'
        {visa}
        WHEN row_number() OVER (PARTITION BY trim(case_number) ORDER BY decision_date DESC NULLS LAST) > 1
             THEN 'duplicate case number in file'
        END"""


def _quality(con, kind: str) -> dict:
    """Row accounting over the per-row decisions: accepted rows are exactly the rows that are published."""
    total, accepted = con.execute("SELECT count(*), count(*) FILTER (WHERE _reject_reason IS NULL) FROM decided").fetchone()
    rejected = dict(con.execute("SELECT _reject_reason, count(*) FROM decided WHERE _reject_reason IS NOT NULL "
                                "GROUP BY 1 ORDER BY 2 DESC").fetchall())
    warnings, recognized = {}, 1.0
    if kind != "USCIS":
        bad_wage, rec = con.execute("""SELECT
            count(*) FILTER (WHERE wage_from IS NOT NULL AND TRY_CAST(regexp_replace(wage_from, '[^0-9.]', '', 'g') AS DOUBLE) IS NULL),
            count(*) FILTER (WHERE case_status ILIKE '%certified%' OR case_status ILIKE '%denied%' OR case_status ILIKE '%withdrawn%')
            FROM decided WHERE _reject_reason IS NULL""").fetchone()
        if bad_wage:
            warnings["unparseable wage (row kept, wage ignored)"] = bad_wage
        recognized = (rec / accepted) if accepted else 0.0
    return {"rows": total, "accepted": accepted, "rejected": rejected, "warnings": warnings, "status_recognized": recognized}


def _validate(stats: dict, kind: str, fiscal_year: int | None, fiscal_years: list[int] | None = None) -> dict:
    """File-level checks. Any failed check except 'fiscal year detected' blocks publication."""
    in_range = fiscal_year is None or not fiscal_years or fiscal_year in fiscal_years
    return {
        "required columns present": {"ok": True, "detail": "all required columns mapped"},
        "fiscal year detected from file name": {"ok": fiscal_year is not None or kind == "USCIS",
                                                "detail": f"FY{fiscal_year}" if fiscal_year else "not in name (USCIS exports carry FY per row)"},
        "fiscal year in configured range": {"ok": in_range,
                                            "detail": f"FY{fiscal_year} vs configured {fiscal_years}" if fiscal_year else "per-row"},
        "file has rows": {"ok": stats["rows"] > 0, "detail": f"{stats['rows']:,} rows"},
        "usable rows after filtering": {"ok": stats["accepted"] > 0,
                                        "detail": f"{stats['accepted']:,} of {stats['rows']:,} rows accepted"},
        "case status values recognized": {"ok": stats["status_recognized"] >= 0.9,
                                          "detail": f"{stats['status_recognized']:.0%} certified/denied/withdrawn"},
    }


BLOCKING_EXEMPT = {"fiscal year detected from file name"}


def failed_checks(validation: dict) -> list[str]:
    return [k for k, v in validation.items() if not v["ok"] and k not in BLOCKING_EXEMPT]


@tool("gov.publish_file", category="gov", description="Publish a validated staged file so aggregation can use it")
def publish_file(ctx, staged: str, parquet: str) -> str:
    Path(parquet).parent.mkdir(parents=True, exist_ok=True)
    Path(staged).replace(parquet)
    return parquet


@tool("gov.quarantine_file", category="gov", description="Move a file that failed validation out of the publish path")
def quarantine_file(ctx, staged: str | None, parquet: str, reason: str) -> str:
    """Also withdraws a copy published by an earlier import of the same file, so a re-import that now fails
    validation stops contributing to the directory."""
    QUARANTINE.mkdir(parents=True, exist_ok=True)
    target = QUARANTINE / Path(parquet).name
    if staged and Path(staged).exists():
        Path(staged).replace(target)
    Path(parquet).unlink(missing_ok=True)
    target.with_suffix(".reason.txt").write_text(reason, encoding="utf-8")
    return str(target)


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
            # published files are already row-filtered; repeat the exact visa rule for files published by v0.1.0
            visa_filter = f"AND {visa_norm_sql()} = '{H1B_NORM}'" if kind == "LCA" else ""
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
            g = groups.setdefault(k, {"key": k, "name": name, "trade_name": trade, "state": state, "fein": fein or None,
                                      "stats": [], "evidence": [], "relevant_total": 0, "lca_certified": 0, "perm_certified": 0})
            g["stats"].append({"program": kind.upper(), "fiscal_year": fy, "filings": filings, "certified": cert,
                               "denied": denied, "withdrawn": wd, "relevant": relevant, "median": med, "max": mx,
                               "worksite_states": ws, "dep_share": dep, "latest": latest, "keys": [k]})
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
                               "certified": ia + ca, "denied": idn + cdn, "initial": ia, "continuing": ca,
                               "keys": [f"uscis:{normalize_company_name(name)}|{(state or '').upper()}"]})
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
