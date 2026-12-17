"""Government data ingest: an LCA .xlsx with the real DOL column names -> Parquet -> sponsor directory -> KB."""

from __future__ import annotations

import shutil

import duckdb
import pytest

import radar.agents  # noqa: F401
import radar.tools  # noqa: F401
from radar.agents import sponsor_discovery
from radar.db import session_scope
from radar.models import Company, CompanyAlias, GovFile, SponsorEvidence
from radar.runtime import run_agent
from radar.tools import gov


@pytest.fixture
def clean_gov():
    for p in (gov.INBOX, gov.PARQUET):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True, exist_ok=True)
    if gov.SPONSOR_DB.exists():
        gov.SPONSOR_DB.unlink()
    yield gov.INBOX


def make_lca_xlsx(path, rows=None):
    rows = rows or [
        # case, status, visa, title, soc, employer, dba, state, fein, city, wstate, wage, unit, decision, dependent
        ("I-200-26001-000001", "Certified", "H-1B", "Senior SDET", "15-1253", "Acme Analytics, Inc.", "", "TX", "12-3456789",
         "Plano", "TX", "145000", "Year", "2026-01-15", "N"),
        ("I-200-26001-000002", "Certified", "H-1B", "QA Architect", "15-1253", "Acme Analytics, Inc.", "", "TX", "12-3456789",
         "Dallas", "TX", "70", "Hour", "2026-02-01", "N"),
        ("I-200-26001-000003", "Denied", "H-1B", "Accountant", "13-2011", "Acme Analytics, Inc.", "", "TX", "12-3456789",
         "Dallas", "TX", "80000", "Year", "2026-02-03", "N"),
        ("I-200-26001-000004", "Certified", "E-3 Australian", "Senior SDET", "15-1253", "Kangaroo Labs", "", "CA", "98-7654321",
         "San Jose", "CA", "150000", "Year", "2026-02-10", "N"),
        ("I-200-26001-000005", "Certified", "H-1B", "Sales Manager", "11-2022", "Bakery Co", "", "NY", "55-5555555",
         "New York", "NY", "90000", "Year", "2026-03-01", "N"),
    ]
    con = duckdb.connect()
    con.execute("INSTALL excel; LOAD excel;")
    con.execute("""CREATE TABLE t (CASE_NUMBER VARCHAR, CASE_STATUS VARCHAR, VISA_CLASS VARCHAR, JOB_TITLE VARCHAR, SOC_CODE VARCHAR,
                   EMPLOYER_NAME VARCHAR, TRADE_NAME_DBA VARCHAR, EMPLOYER_STATE VARCHAR, EMPLOYER_FEIN VARCHAR,
                   WORKSITE_CITY VARCHAR, WORKSITE_STATE VARCHAR, WAGE_RATE_OF_PAY_FROM VARCHAR, WAGE_UNIT_OF_PAY VARCHAR,
                   DECISION_DATE VARCHAR, H_1B_DEPENDENT VARCHAR)""")
    con.executemany("INSERT INTO t VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT xlsx, HEADER true)")
    con.close()


def test_detect_kind_and_fy():
    assert gov.detect_kind("LCA_Disclosure_Data_FY2026_Q1.xlsx") == "LCA"
    assert gov.detect_kind("PERM_Disclosure_Data_FY2025_Q4.xlsx") == "PERM"
    assert gov.detect_kind("h1b_datahub_export-2025.csv") == "USCIS"
    assert gov.detect_fy("LCA_Disclosure_Data_FY2026_Q1.xlsx") == 2026


def test_lca_file_ingested_into_directory_and_kb(clean_gov):
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q1.xlsx")
    (clean_gov / "random_notes.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    run = lambda: run_agent(sponsor_discovery.NAME, sponsor_discovery.ALLOWED_TOOLS,  # noqa: E731
                            lambda c: sponsor_discovery.run(c, {}), workflow_run_id=None, task="test")
    res = run()
    assert res.status == "success", res.errors
    assert res.metrics["files_ingested"] == 1

    con = duckdb.connect(str(gov.SPONSOR_DB), read_only=True)
    acme = con.execute("SELECT filings, certified, denied, relevant, median_relevant_wage FROM lca_employer "
                       "WHERE employer_name LIKE 'Acme%'").fetchone()
    names = {r[0] for r in con.execute("SELECT employer_name FROM lca_employer").fetchall()}
    con.close()
    assert acme[:4] == (3, 2, 1, 2)
    assert acme[4] == pytest.approx((145000 + 70 * 2080) / 2)  # hourly wage annualized
    assert "Kangaroo Labs" not in names  # E-3 filtered out: H-1B only

    with session_scope() as s:
        comp = s.query(Company).filter(Company.name.like("Acme%")).one()
        assert comp.sponsor_status == "recent_lca"
        assert s.query(CompanyAlias).filter_by(company_id=comp.id, fein="123456789").count() == 1
        assert s.query(SponsorEvidence).filter_by(company_id=comp.id).count() == 2  # certified + relevant only
        assert s.query(Company).filter(Company.name == "Bakery Co").count() == 0  # no relevant titles -> not a target
        statuses = {g.kind: g.status for g in s.query(GovFile)}
        assert statuses == {"LCA": "ingested", "UNKNOWN": "skipped"}

    # idempotent: same files again -> nothing new to ingest
    res2 = run()
    assert res2.status == "success" and "no new government files" in res2.summary


def test_missing_required_column_fails_cleanly(clean_gov):
    p = clean_gov / "LCA_Disclosure_Data_FY2026_Q2.xlsx"
    con = duckdb.connect()
    con.execute("INSTALL excel; LOAD excel;")
    con.execute(f"COPY (SELECT 'x' AS SOMETHING_ELSE) TO '{p.as_posix()}' (FORMAT xlsx, HEADER true)")
    con.close()
    res = run_agent(sponsor_discovery.NAME, sponsor_discovery.ALLOWED_TOOLS, lambda c: sponsor_discovery.run(c, {}),
                    workflow_run_id=None, task="test")
    assert res.status == "failed" and "required columns" in res.errors[0]
