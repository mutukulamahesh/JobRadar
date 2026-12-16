# Implementation Checklist

Legend: ✅ done and verified · 🟡 done, awaiting live data or credentials · ⬜ not started.
Each milestone is "done" only when its acceptance criteria were **executed** and their results recorded in the Verification Log at the bottom.

---

## M1: First working vertical slice (priority: real jobs fast)

### M1.1 Foundation
- ✅ Repo skeleton, `.gitignore` (data, resumes, .env, db), local git, venv, `requirements.txt`
- ✅ Config: `config/radar.yaml` (tracks, roles, skills, locations, rates, salary, schedules, weights, notifications) plus UI override file
- ✅ SQLite knowledge base (SQLAlchemy models, WAL, auto-create)
- ✅ Tool registry, agent context, telemetry (`workflow_run`, `agent_run`, `tool_call`)
- ✅ HTTP tool: honest User-Agent, per-host concurrency and rate limit, retries with exponential backoff, `Retry-After`

**Accept:** `pytest tests/test_runtime.py tests/test_connectors.py` passes; a tool call from an agent outside its allowlist raises an error; a telemetry row is written. ✅

### M1.2 Discovery agents
- ✅ Startup Discovery: YC (yc-oss `hiring.json`), US filter, company upsert
- ✅ Contract Discovery: HN "Who is hiring" (both tracks), with job-seeker and closed posts skipped
- 🟡 Contract Discovery: email/text inbox (`data/inbox/email`) and requirement parser. Tested with fixtures and the E2E test; **awaiting your real recruiter emails**.
- 🟡 Sponsor Discovery: inbox scan, LCA/PERM/USCIS column mapping, DuckDB aggregation, sponsor companies and evidence. Tested on an LCA fixture with the real DOL column names; **awaiting real files** (dol.gov and uscis.gov block automated download).
- ✅ Career Monitoring: website → ATS detection; slug probing; Greenhouse, Lever and Ashby connectors; job diff, close and repost handling; per-board schedule and backoff

**Accept:** a live run discovers ≥ 100 YC companies, ≥ 20 boards and ≥ 1 relevant real job per track. ✅ 1,187 YC companies and 158 boards. Contract track: only 1 real job so far, because HN contract posts are rare; contract volume depends on the email drop. Sponsor ingest passes on the fixture ✅.

### M1.3 Intelligence
- ✅ Role relevance (title families with ordered specificity, excludes), skill extraction (taxonomy)
- ✅ Sponsorship classifier (job level) with evidence spans; employer sponsorship summary kept separate
- ✅ Verification: link sanity, board identity, dedup, staleness, conflicts, missing fields; **re-derivation of stored jobs** when the parser or classification config changes
- ✅ Matching: profile skill overlap with explanations (never claims skills the profile lacks)
- ✅ Ranking: full-time and contract profiles with explanations, history, eligibility blockers, role-relevance scaling
- 🟡 Notification: HTML digest file ✅, dedup ledger ✅, desktop toast (code present, not shown yet because no job crossed the threshold), email **awaiting SMTP credentials**

### M1.4 Orchestration
- ✅ LangGraph `discovery_cycle`: supervisor plan → parallel `Send` → deferred join → conditional route → finalize; SQLite checkpointer (unique thread IDs)
- ✅ Pause, resume and run-now via `agent_control` and `run_request` (busy worker re-queues requests)
- ✅ Worker (APScheduler tick, non-overlapping, recovers interrupted runs at startup) plus `scripts/start.bat` and `scripts/stop.bat`
- ✅ Outreach HITL graph with `interrupt()` and resume (E2E-tested; UI buttons rendered)

**Accept:** E2E test with stubbed sources passes (parallel agents, valid handoffs, a failing source leaves the run `partial`) ✅; live `python -m radar.cli run-once` completes ✅.

### M1.5 Dashboard
- ✅ Pages: All Opportunities, Contract/C2C, Full-Time, H-1B Sponsors, Startup Radar, Watchlist, Agent Operations, Agent Evaluation, Applications, Settings (all render without errors via headless AppTest and a live server health check)
- ✅ Filters, sort, CSV export, apply links, shortlist into the tracker
- 🟡 Email and text paste import (renders; writes to the inbox; not yet used with a real email)

**Accept:** the dashboard renders with real data; metrics come only from the database. ✅

### M1.6 Evaluation
- ✅ Golden datasets: sponsorship, contract parsing, role relevance, identity pairs, dedup pairs, skill extraction, location, ranking order (plus regressions from live data)
- ✅ Eval runner (metrics, FP/FN, thresholds, stored history, JSON report) plus the Agent Evaluation page
- ✅ Workflow E2E and error-recovery tests
- ⬜ Held-out labelled sample of real jobs (moved to M2; golden sets are small and implementer-written)

**Accept:** `python -m evals.run` produces a report; baseline metrics are recorded below. ✅

### M1.7 Documentation
- ✅ README (setup, run, troubleshooting)
- ✅ AGENTIC_AI_LEARNING_GUIDE.md using real code references
- ✅ evals/README.md

---

## M2: Reliability and notifications
- ⬜ Labelled sample of ~100 real stored jobs (role, sponsorship, arrangement, US) as a held-out eval set
- ⬜ Circuit breaker per source and board (open after 5 failures, half-open retry)
- ⬜ Adaptive polling (backoff for boards that don't change)
- ⬜ Repost detection across 30 days; cross-source duplicate groups in the UI
- ⬜ Daily digest email schedule, quiet hours, instant alerts (SMTP credentials needed 🔑)
- ⬜ Agent Ops: retry a failed workflow from its checkpoint

## M3: Discovery breadth
- ⬜ SEC EDGAR Form D recently-funded companies (needs a User-Agent contact in `.env` 🔑)
- ⬜ Common Crawl ATS slug discovery
- ⬜ SmartRecruiters and Workable connectors
- ⬜ IMAP email ingestion (needs an app password 🔑)
- 🟡 Email alert digest parsing (Dice, LinkedIn, Indeed multi-job alerts): one posting per job link; built, awaiting real alert emails to verify
- ⬜ Identity merge-candidate review UI

## M4: Intelligence and outreach
- 🟡 Resume upload (PDF and DOCX) and profile assignment; resume-based skill extraction (built early in Settings; stores skills only; not yet exercised with a real resume)
- ⬜ LLM provider layer (Anthropic, OpenAI, Ollama) with token and cost telemetry (API key needed 🔑)
- ⬜ LLM extractor, sponsorship adjudicator and semantic matcher, each with grounding checks and an eval comparison against deterministic
- ⬜ LLM-drafted outreach (email, LinkedIn, cover letter) through the HITL graph
- ⬜ LLM-as-judge eval (optional, cost-tracked)
- ⬜ Optional local embeddings (only if the eval shows a recall gap)

## M5: Polish
- ⬜ Workday connector (if terms permit), VC portfolio adapters
- ⬜ Cloud packaging (Dockerfile, Postgres option)

---

## Fastest path to real opportunities

1. **Today (M1 live run):** HN December 2026 thread gives real contract and full-time postings with verified dates. YC hiring companies → Greenhouse, Lever and Ashby boards → relevant QA, SDET and AI jobs with verified `first_published` / `publishedAt` / `createdAt`.
2. **As soon as you drop files in `data/gov/inbox/`:** LCA/PERM sponsors get their career boards discovered automatically, which is the highest-value full-time pipeline.
3. **As soon as you save alert or requirement emails into `data/inbox/email/`:** C2C requirements are parsed and ranked in the Contract view.

---

## Verification log

| Date | Milestone | Command | Result |
|---|---|---|---|
| 2026-12-16 | M1.1–M1.4 | `pytest` | 46 passed (runtime/allowlist/telemetry, parsers + golden gates, connectors via respx, gov LCA xlsx fixture → DuckDB → KB, E2E cycle, partial on failing source, pause, re-derivation, HITL outreach, worker recovery) |
| 2026-12-16 | M1.2 live | `python -m radar.cli run-once` (several cycles) | YC 1,469 → 1,187 US companies; 158 career boards (155 auto-validated, 3 need review); 71 open relevant jobs (Greenhouse 20, Ashby 15, Lever 3, HN 33); 31 eligibility-blocked (24 outside US, 3 clearance, 3 no sponsorship, 1 citizenship); 2 boards returned 404 → disabled |
| 2026-12-16 | M1.3 live | ranking review | Top jobs all US and in-scope (e.g., Vanta Sr. AI Engineer 64.1, Deepgram SDET Agentic AI 59.3). None ≥ 70 yet: employer sponsorship is "unknown" for all until government files are loaded. |
| 2026-12-16 | M1.6 | `python -m evals.run` | First run FAILED 2 suites and exposed 6 parser bugs (U.S. sentence split, "will not be provided", "we sponsor visas", SCI clearance, W-2-only contract, Java vs JavaScript test case). After fixes, all 9 suites pass: sponsorship acc 1.0 (32 rows), contract fields 1.0 (15), role P/R 1.0 (55), identity P/R 1.0 (20), dedup 1.0 (10), location 1.0 (23), skills P/R 1.0 (8), ranking pairs 1.0 (7); operational: workflow completion 1.0, tool success 0.99, handoff validity 1.0, grounding 1.0 |
| 2026-12-16 | M1.3 live | manual inspection of top-ranked jobs | Found 4 issues the golden sets missed: stored jobs never re-parsed after parser fixes; HN header dropped "Bangkok, Thailand"; RF/hardware test roles counted as QA; weak body-only role match ranked high. Fixed; regressions added to the datasets; a re-derive pass updated 32 of 72 stored jobs and filtered 1. |
| 2026-12-16 | M1.5 | headless `streamlit.testing` AppTest over all 10 pages; `scripts\start.bat` + `/_stcore/health` | All pages render without exceptions; health `ok`; `scripts\stop.bat` stops both processes |
