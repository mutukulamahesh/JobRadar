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

## R1: Independent review findings (2026-12-16): prioritized defect list

Work happens on the `dev` branch only. Each item is closed only when its acceptance test has been **run**, and the result is logged in the Verification log.

### P0: Contract and C2C discovery
| ID | Item | Acceptance criteria | Status |
|---|---|---|---|
| R-01 | Email Discovery Agent (Gmail and Outlook, least-privilege OAuth, read-only) | Separate LangGraph agent; `gmail.readonly` / `Mail.Read` only; configurable labels/folders; interval 15–30 min (config); incremental sync (watermark + processed IDs) and dedup; irrelevant mail skipped and never stored; original message reference stored on each job; never sends or replies; manual drop folder and paste still work. Tested with mocked Gmail and Graph APIs. | 🟡 built: `agents/email_discovery.py`, `tools/mail.py` (Gmail REST gmail.readonly + loopback PKCE; Graph Mail.Read + device code), CLI `email-auth/status/forget`, `docs/EMAIL_SETUP.md`; 19 tests against simulated mailboxes. **Live mailbox not yet verified: awaiting OAuth client credentials.** |
| R-02 | Multi-requirement and alert parsing | One email → many jobs (LinkedIn, Dice, Indeed alerts; Google Groups and recruiter blasts with several roles). Extracts title, company/client, recruiter contact, location, rate, duration, skills, arrangement. Fixture tests per format. | ✅ `tools/email_parse.py`: alert digests (per job link), numbered/separated/repeated-heading blasts, Google Groups digests (per message, boilerplate dropped), per-section terms; tests in `tests/test_email_discovery.py` |
| R-03 | C2C suitability | `c2c_status` = confirmed / excluded / unconfirmed is shown; C2C ranks above W-2 contract; 1099 blocked by default (configurable `allow_1099`); "no C2C" posts flagged. | ✅ `text.c2c_status_of` (explicit text only, never inferred), stored as `job.c2c_status`; `scoring.contract_blocker` blocks 1099-only posts unless `tracks.contract.allow_1099` (Settings checkbox); "C2C or 1099" counts as C2C; "1099" as a number is ignored. C2C column and filter in the job tables. Contract eval labels `c2c_status` (15/15), `tests/test_c2c.py`. |

### P0: Defects
| ID | Item | Acceptance criteria | Status |
|---|---|---|---|
| D-01 | Location resolution | Offline gazetteer (countries, states, ~25k world cities); multi-location handling; US-remote detection. Taipei and Utrecht resolve to non-US; the actual stored malformed HN locations become regression tests; unknown stays `None`, distinct from confirmed US. | ✅ `radar/tools/geo.py` (geonamescache 34k cities + states/provinces/regions); 39 regression tests in `tests/test_location.py` from live records; PARSER_VERSION 4 re-derives stored jobs |
| D-02 | Rescoring on company changes | Any change to sponsorship or ranking-relevant company fields marks that company's open jobs for rescoring. Integration test: an existing job's sponsorship component rises after LCA ingest. | ✅ `tests/test_review_fixes.py::test_gov_ingest_rescores_existing_job` |
| D-03 | Dedup | Distinct requisitions (SDET / Senior SDET / SDET II / SDET III, different requisition IDs on the same board) are never merged. Cross-source duplicates use the apply URL, then title similarity with seniority preserved, then description similarity. When a primary expires, the next active listing is promoted. | ✅ `scoring.is_duplicate` (same board never merged; requisition IDs; normalized apply URL; seniority-preserving title; description similarity), union-find regrouping with primary promotion in `verification.regroup_duplicates`. Dedup eval rewritten (20 pairs; the 3 old seniority pairs were wrong and now expect "not duplicate"), `tests/test_dedup_availability.py`. |
| D-04 | Identity | A name-only match never attaches government sponsorship to an existing company; it creates a separate record plus a review candidate (approve/reject in the UI). | ✅ Watchlist → "Identity review" tab: side-by-side evidence, Merge B into A / Keep separate, decision log. Covered by AppTest UI tests. |
| D-05 | Freshness and verification | Freshness re-scored periodically even without content changes; link status (`live_ats` / `link_live` / `unchecked` / `dead`) is separate from "verified"; nothing is "verified" without an availability check. | ✅ periodic rescoring done in D-09; `availability` = live_ats (in the latest ATS poll) / link_live (HTTP 200) / link_blocked (403/429/999, never treated as live) / dead (404/410, closes the job) / unchecked. `verify.check_links` is robots-aware, throttled per host, at most once per 24 h per job, no retry on HTTP answers. "verified" requires live_ats or link_live. |
| D-06 | Failed sources | Backoff also applies to sources that never succeeded; per-source circuit breaker (open → half-open → closed) with retry limits; failed government imports can be retried (UI button + automatic retry limit). | ✅ Settings → Government data: Retry import / Re-import per file (sets `retry_requested`). Covered by an AppTest UI test. |
| D-07 | Dependencies | SOCKS proxy support (`httpx[socks]`) documented; repeatable `requirements.lock`. | ✅ README Proxies section; `requirements.lock` |

### P0: Defects from PR #1 review (2026-12-16)

| ID | Defect | Acceptance criteria | Status |
|---|---|---|---|
| D-08 | Location false positives | Work-hours / time-zone phrases ("US hours", "EST") never establish US eligibility. Explicit country restrictions and exclusions ("Canada only", "US excluded") override incidental US mentions. "Remote (EST hours)" stays unknown. Regression tests cover every reported string. | ✅ time-zone/hours phrases stripped; exclusions + "X only" restrictions; 17 new cases in `tests/test_location.py`, 6 eval rows |
| D-09 | Freshness rescoring not wired end to end | One rescoring predicate is shared by workflow routing, verification and ranking. End-to-end workflow test: an unchanged job scored longer ago than the interval is rescored automatically. | ✅ `radar/rescoring.py` shared by verification (routing) + matching + ranking; `test_workflow.py::test_unchanged_job_is_rescored_after_interval` |
| D-10 | Failed validation still aggregated | Convert to staging → validate → quarantine → publish only validated files → aggregate only approved imports. Accepted and rejected counts match the rows used. Integration test with one valid and one invalid file. | ✅ staging → validate → publish or quarantine; rejected rows quarantined; `test_failed_validation_file_never_reaches_directory` |
| D-11 | H-1B1 counted as H-1B | Explicit normalized visa-class matching. Tests for H-1B, H-1B1, E-3 and missing or unknown classes. | ✅ exact normalized `H1B`; VISA_CLASS required; `test_visa_class_exact_matching` |
| D-12 | Merge loses sponsorship history | Transactional merge keeps non-overlapping stats, reconciles overlaps without double counting, keeps case-level evidence, and writes an audit record. Name + state alone is not conclusive identity: the link is flagged for review. | ✅ `tools/sponsorship.combine_stats`, transactional merge + `company_merge_log`; name+state only links gov↔gov records; 6 tests |

### P0: Defects from PR #1 review of 24251fe (2026-12-17)

| ID | Defect | Acceptance criteria | Status |
|---|---|---|---|
| D-13 | Gmail incremental sync skipped older mail | Never skip older messages when the per-run limit is reached; persist backlog progress; watermark never passes unprocessed mail; provider received timestamps; 500 messages / 200 limit / crash / restart test; same for multiple Outlook folders. | ✅ list all ids per label/folder (newest first) → read ≤ `max_messages_per_run` → rest is a persisted **backlog** drained on the next runs (source is due while backlog > 0); checkpoint every 25; watermark advances only when backlog = 0 and the listing was complete; Gmail `internalDate`, Outlook `receivedDateTime`. `test_d13_*` (Gmail 500/200 with crash at message 130 + restart: 500 unique, none twice; Outlook 2 folders × 60 at 50/run) |
| D-14 | Email job identity collapsed distinct jobs | Keep Indeed `jk` and other identity params; strip tracking only when identity is unchanged; single- and multi-link alerts; two Indeed jobs in one email give two records. | ✅ `tools/urls.canonical_job_url` (Indeed jk/vjk, LinkedIn job id, Glassdoor id, unknown params kept, only known tracking params dropped); one posting per job identity; `test_d14_*` + 5 canonical-URL cases + 2 eval pairs |
| D-15 | HTML-only emails ignored | Extract text from HTML; relevance on both formats; HTML-only recruiter mails, alerts, Google Groups. | ✅ `email_body_text` (HTML used when text is empty or a stub); `test_d15_*` |
| D-16 | Transitive dedup merged distinct openings | Indirect grouping never combines distinct ATS requisitions; constraints across whole groups; ambiguous matches visible as "possible duplicate"; three-record regression test. | ✅ `duplicate_verdict` (same / possible / distinct / different) + constrained `group_listings`: strong links merge only when no distinct pair would end up in one group; ambiguity decided on strong groups only (order-independent); ambiguous listings stay primary with `dup_candidates`, labelled in the UI. `test_d16_*` (4) + 3 whole-group eval rows (grouping accuracy 1.0) |
| D-17 | HTTP 200 treated as "open" | States: open (confirmed) / link accessible / unknown / closed; detect expired/filled; generic-careers redirects, closed-but-200 pages, stale ATS evidence. | ✅ `assess_page` + `availability_from_board` (ATS feed older than `ats_max_age_hours` → unknown); "verified" requires open (confirmed); legacy values migrated. **Live run found a false "open":** HN comment pages show the title and "apply" → discussion hosts can now only be "link accessible". `test_d17_*` (8 page states in one run, stale board, discussion post) |
| D-18 | Email links fetched unsafely | All email URLs untrusted; block localhost/private/unsafe incl. via redirects; never follow unsubscribe/tracking/auth/unrelated links; secrets out of repo and telemetry; explicit Gmail labels / Outlook folders by default. | ✅ `tools/urls`: `is_application_url` allow-list, `unsafe_reason` (scheme, credentials, ports, localhost/.local/dotless, numeric hosts, non-global IPs incl. DNS answers), `safe_get` validates every redirect hop; mail tools log ids/counts only; labels/folders required (`awaiting_selection`), whole-mailbox search is opt-in. `test_d18_*` (15 unsafe URLs, DNS-to-private, redirect to 169.254.169.254 not followed, 16 link-type cases, unsubscribe never fetched, telemetry free of token/content) |
| D-19 | C2C negation / conditions | "C2C not allowed", "not open to C2C", "corp to corp is not accepted" → excluded; vendor-only etc. → conditional; insufficient or contradictory → unknown; evidence shown; 1099-only stays blocked. | ✅ `analyze_c2c` (negation before/after, conditions, W2-only, contradiction) with evidence quotes + condition stored on the job and shown in details; conditional capped below confirmed. `test_d19_*` (20 phrasings + 5) + 7 eval rows |

### Readiness (2026-12-17 review)

| ID | Item | Status |
|---|---|---|
| RD-1 | Rerun all tests, regressions, evals, e2e | ✅ see Verification log |
| RD-2 | Backward compatibility with existing databases | ✅ v0.1.0 DB + a copy of the real `data/radar.db` |
| RD-3 | Gmail onboarding guide + safe initial sync | ✅ `docs/GMAIL_QUICKSTART.md`; `initial_lookback_days: 7`, labels required, `email-preview` dry run; ✅ live Gmail acceptance test passed 2026-12-17 (see Verification log) |
| RD-4 | Source coverage page | ✅ C-01 below |
| RD-5 | Independent labelled real-posting eval set | 🟡 E-01 below: tooling done, 80 redacted real postings sampled; **0 human labels yet** |

### P0: Government data and resumes
| ID | Item | Acceptance criteria | Status |
|---|---|---|---|
| G-01 | Government checklist | The exact files list shows present / missing / failed status per file. | ✅ Settings → Government data checklist built from `gov.expected_files()` (imported / importing (stage) / failed / missing, required vs optional, rows read / used / rejected). |
| G-02 | Import visibility | Per-file stage, row counts, rejected rows by reason, validation results; failures retryable; affected companies and job scores updated automatically (D-02). | ✅ per-file panel: stage, attempts, rows read / used, rejected rows by reason, validation checks pass/FAIL with detail, error, Retry. |
| M-01 | Resume vs template matching | Every match says whether it used an uploaded resume or a template profile; the UI shows the basis; a "strong skill match" view shows high skill matches even when sponsorship is unknown; thresholds stay configurable (no score inflation). | ✅ "Matched against: your resume / profile template" column and per-profile basis in job details; "Strong skill match (60%+)" filter only filters, scores are unchanged. |

### P1
| ID | Item | Acceptance criteria | Status |
|---|---|---|---|
| C-01 | Source coverage page | Per source: last successful sync, messages listed/read, jobs found (7 d), unique relevant open jobs, C2C-confirmed, confirmed-open, pending backlog, failures and last error; mailbox readiness. | ✅ `radar/coverage.py` + page *Source coverage*; `tests/test_coverage.py` (2) + UI smoke. Company-discovery funnel (career pages found / no supported ATS) still on Company Watchlist. |
| E-01 | Independent real-job eval set | ≥ 100 real postings sampled stratified into a labelling queue; labelling UI hides predictions (blind); a suite reports P/R/F1 and FP/FN against human labels only. Data stays in `data/` (not committed). | 🟡 `evals/real_sample.py` (stratified, redacted, blind) → 80 real postings (43 HN, 37 ATS; no email jobs stored yet); page *Label real postings*; suite `real_labelled` (per-field accuracy + confusion, not judged below 20 labels). Awaiting human labels. |
| S-01 | More startup and C2C sources | Evaluate and add permitted sources (documented in PROJECT_PLAN). | ⬜ |

### P2
| ID | Item | Acceptance criteria | Status |
|---|---|---|---|
| L-01 | Optional LLM intelligence | Only after P0/P1: extraction, sponsorship adjudication, semantic matching, outreach; structured output, grounding, caching, provider config, token telemetry, evals; no mandatory paid dependency. | ⬜ |

---

## M2: Reliability and notifications
- 🟡 Labelled sample of real stored jobs (E-01): tooling + 80-posting sample ready; awaiting human labels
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

## Backlog after v0.2.0 (known limitations; prioritize by real job-search outcomes)

MVP development is complete; these are recorded, not scheduled. Pick them up only when daily use shows they cost opportunities or time.

| ID | Limitation (observed) | Impact | Possible direction |
|---|---|---|---|
| B-01 ✅ (Phase 3: `requirement_key` groups same title + description across recruiters; one application per requirement) | The same requirement sent by several recruiters (often the same vendor) appears once per email; one title can be garbled from the subject line | duplicate rows to triage | group email requirements by company + core title + location + duration; strip subject prefixes |
| B-02 | Contract scores are high when C2C is unknown and pay is missing (skill match + freshness dominate) | ranking noise | weigh missing rate / unknown C2C more after reviewing real outcomes |
| B-03 | Non-ATS link checks paused (`link_checks_per_run: 0`); HN/email jobs stay availability "unknown" | no closed-detection for those | re-enable at a low limit once ATS-only use is stable |
| B-04 | Page-based "open" detection is heuristic; JS-rendered pages end up "link accessible" | weaker availability signal | rely on ATS feeds; optional rendered fetch |
| B-05 | "Open email" link uses Gmail account slot `u/0` | opens the wrong account when several are signed in | add `authuser=<mailbox>` to the link |
| B-06 | Outlook connector not live-tested | unknown | deferred until needed |
| B-07 | Government sponsorship files and resumes not yet loaded | full-time sponsorship "unknown"; matching uses templates | load DOL LCA files + resumes (operational, no code) |
| B-08 | E-01 real-posting eval set has no human labels | real-world accuracy unmeasured | label ~20–80 postings when time allows |
| B-09 | DNS rebinding residual risk on link checks (resolve-then-fetch, not pinned) | low | pin the checked IP if link checks are re-enabled broadly |
| B-10 | Gmail newest-first order approximated by message id; listing capped at 5000 per run | edge cases on huge backlogs | use internalDate ordering if it matters |
| B-11 | Small hand-built golden eval sets | pass = no known regressions only | grow from real misses found in daily use |
| B-12 | S-01 more sources, L-01 optional LLM features | deferred | after outcomes justify them |
## Phases 1–3 (dev, after v0.2.0)

- ✅ P1 QA-focused discovery: `radar/tools/qa_relevance.py` (qa / ai_quality / uncertain / non_qa from title + responsibilities + skills), search profiles, default feed filter (nothing deleted)
- ✅ P1 Employer / sender / company exclusions (`radar/tools/exclusions.py`), enforced at discovery, ranking, draft creation and pre-send; uncertain identity → manual review; header metadata stored (`mail_meta`) + `mail-meta-backfill`
- ✅ P2 Separate resumes per profile with versions, active flag, private originals; resume selection with score, matched/missing skills, reason, confidence, auto/manual (`radar/tools/resumes.py`)
- ✅ P3 Deterministic composer (`radar/tools/compose.py`) with editable sentences + checks; Application Center page; modes A/B (C disabled); Application Writing agent; pre-send check; reject reasons feed preferences
- ✅ Optional LLM provider interface, default none (`radar/llm.py`)
- ✅ Phase 1–3 review fixes: relay-aware vendor names (Dice/eTeam no longer "User"/"Applications"; unknown → "Unknown (recruiter email)"), email title extension, full-time temp → contract, C2C form-field labels ignored, resume outcomes (auto / weak fit / ambiguous / manual / missing, thresholds unchanged), recipient and title confirmation for uncertain cases, shorter natural emails with variants, C2C-unknown clarification without attachment
- ✅ P4 Gmail sending, **mocked and dry-run only** (`radar/tools/gmail_send.py`): separate `gmail.send` authorization, verified identity and send-as alias, Gmail threading checks, attachment validation, unique attempt keys, one vendor per requirement, daily limit, uncertain results never retried + reconciliation, emergency stop. Mode C disabled.
- ✅ P4 supervised end-to-end test: one approved application sent (2026-12-22); sending returned to dry run. Next: 5–10 manually approved sends; Mode C stays disabled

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
| 2026-12-17 | D-03, D-05, R-03, G-01/G-02, D-04/D-06 UI, M-01 | `pytest` | 179 passed (adds `test_dedup_availability.py` 13, `test_c2c.py` 13, `test_ui_smoke.py` 13: every page renders plus Retry / Merge / Keep-separate clicks via Streamlit AppTest). The smoke test found and fixed an Agent Operations crash for agents that never ran. |
| 2026-12-17 | evals | `python -m evals.run` | All 9 suites pass. Dedup: 20 pairs, P/R 1.0 (3 old seniority pairs were wrong and now expect "not duplicate"). Contract parsing now also scores `c2c_status` (15/15). Operational tool success 0.992. |
| 2026-12-17 | E2E regression | `pytest tests/test_workflow.py` | 7 passed (full multi-agent cycle with stubbed sources, partial on failing source, pause, rescoring after interval, re-derivation, HITL outreach, recovery) |
| 2026-12-17 | Backward compatibility | v0.1.0 tree via `git archive v0.1.0` → its own full cycle + LCA import + resume + application → DB opened by current dev code, 2 cycles, all pages rendered | First run FOUND a bug: v0.1.0 rows kept "verified" without an availability check. Fixed: verification re-checks such rows. After the fix: all agents success; 15 columns + `company_merge_log` added; no columns or rows lost (companies 2, jobs 4, matches 20, application + event, gov file, sponsor stat, resume); old contract job re-derived to `c2c_status=confirmed`; ATS jobs `live_ats`/verified; HN/email jobs `needs_review` (availability unchecked); all 10 pages render. |
| 2026-12-17 | D-13…D-19, C-01, E-01 | `pytest` | 268 passed (new: `test_email_discovery.py` 29, `test_dedup_availability.py` 57, `test_c2c.py` 38, `test_coverage.py` 2, `test_real_eval.py` 5; every page incl. the 2 new ones renders) |
| 2026-12-17 | evals | `python -m evals.run` | 10 suites, all pass. Contract parsing 22 rows incl. 7 D-19 rows (1.0; one label I wrote was wrong and was corrected: "C2C/W2 accepted … No C2C" is W-2 with C2C unknown). Dedup 23 pairs + 3 whole-group rows, P/R 1.0, grouping 1.0. `real_labelled`: not judged (0 human labels). |
| 2026-12-17 | E2E regression | `pytest tests/test_workflow.py` | 7 passed |
| 2026-12-17 | Backward compatibility | v0.1.0 DB (2 cycles, all pages) + copy of the real `data/radar.db` | v0.1.0: all agents success; no rows or columns lost; legacy availability values migrated (`live_ats` → `open_confirmed`), no "verified" job without confirmed availability; 10 pages render. Real DB copy: 95 jobs kept, no legacy values left. |
| 2026-12-17 | D-17 live | `python -m radar.cli run-once` ×3 on the real DB | 30 real links checked: 16 "open", 8 accessible, 6 unknown (robots.txt / 403 / not an application link). Inspection found 14 of the 16 "open" were HN comment pages: **false positives**, fixed (discussion hosts can only be "accessible"); after recheck: HN 24 accessible, 2 open (employer pages), 6 unknown; ATS 70 open (fresh feed), 1 unknown; 1 Ashby link closed (HTTP 404). |
| 2026-12-17 | Live acceptance (Gmail) | real dedicated mailbox, `Jobs` label, selective auto-forwarding from two older accounts; preview → approval → `run-once` ×2 | Exclusions set in local settings only (no code change): own mail and drafts, manual forwards from the older accounts, `JobRadar TEST` subjects. A synthetic forwarded test kept the third-party sender and contact (then excluded). Live: 3 genuine recruiter emails → 3 contract jobs; the reviewed requirement matched the email on title, skills, location (onsite, US), duration, pay ($55–65/hr), recruiter contact and C2C (**unknown**, not mentioned: shown with "ask the recruiter", not excluded, ranked first on the Contract page). Re-run: 0 emails re-read, no new Gmail jobs. Full-time discovery in the same runs: 3 new ATS jobs from newly found boards; 3 guessed boards 404 → disabled. Non-ATS link checks paused (`link_checks_per_run: 0`). Contract and Full-Time pages and the job detail render on the real DB with no exceptions. **Found:** one requirement sent by two recruiters of the same vendor is shown as two jobs (one with a garbled subject-derived title); not merged as duplicates. |
| 2026-12-22 | Phases 1–3 + review fixes | `pytest` | 399 passed |
| 2026-12-22 | Phases 1–3 evals | `python -m evals.run` | 13 suites pass (real_labelled not judged: 0 labels) |
| 2026-12-22 | Migration on a copy of the real DB | `RADAR_DATA_DIR=<copy>` migrate + header backfill + reparse + matching + ranking + writer | 13 job columns added, rows preserved (300 jobs, 2 resumes, 1244 companies), second run adds nothing; 2 jobs excluded by the configured employer; Application Center renders (AppTest) |
| 2026-12-22 | Real DB backfill | worker stopped, DB backed up, `mail-meta-backfill` | 77 messages read (0 failed), 106 email jobs updated: all have sender, Message-ID, thread and subject; 41 Reply-To; 6 relay/Reply-To mismatches routed to recipient review |
| 2026-12-22 | Phase 4 (mocked) | `pytest` | 420 passed (adds `tests/test_sending.py` 20: dry run, live send headers + attachment via respx, uncertain 5xx/timeout + reconcile/resolve, rejected and connection failures, identity and alias, thread mismatch, tampered resume, edited text, one vendor per requirement, daily limit, emergency stop incl. mid-send, no agent can send, dashboard resolve) |
| 2026-12-22 | Phase 4 evals | `python -m evals.run` | 13 suites pass |
| 2026-12-22 | Phase 4 on the real DB | `send-status`; AppTest of Application Center and Settings | `send_attempt` table added; mode off, not authorized, 0 of 5 used; both pages render. No live send, no send authorization. |
| 2026-12-22 | P4 authorization | `email-send-auth`; userinfo, sendAs, token scopes | First grant lacked `gmail.send` (unticked on the consent screen) and a dry run still passed: **fixed** (authorization refuses, status and dry run report it). After re-authorization: send token `gmail.send openid userinfo.email`; send account = read mailbox; only the primary send-as address; read token still `gmail.readonly` only and refused by the send endpoint (403) |
| 2026-12-22 | P4 supervised send | user-approved application to one recruiter (contract, C2C confirmed); revalidated by dry run, sent once, sending returned to dry run | Gmail Sent: SENT label, original thread, correct From/To/subject, In-Reply-To/References = the recruiter's Message-ID, marker header; body identical to the approved draft; one PDF attachment whose SHA-256 equals the uploaded resume. Application `applied` with event, Application Center "applied", 24-hour counter 1 of 5. Second send refused with 0 Gmail calls. **Found:** `presend_check` did not flag an already-applied application (send still blocked by the attempt key): fixed |
| 2026-12-22 | P4 after fixes | `pytest`; `python -m evals.run` | 422 passed; 13 suites pass |
