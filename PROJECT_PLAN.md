# Opportunity Radar: Project Plan (v2)

> **Status:** v2 approved direction (2026-12-16). Replaces the v1 Phase-0 plan.
> Companion documents: [MULTI_AGENT_ARCHITECTURE.md](MULTI_AGENT_ARCHITECTURE.md), [IMPLEMENTATION_CHECKLIST.md](IMPLEMENTATION_CHECKLIST.md), [AGENTIC_AI_LEARNING_GUIDE.md](AGENTIC_AI_LEARNING_GUIDE.md).
> Labels: **[verified]** = checked live on 2026-12-16; **[to verify]** = confirm during implementation.

---

## 1. Objectives

1. **Find suitable, better-paying opportunities fast** in two equal tracks:
   - **Track A, Contract/C2C:** contract and consulting roles, C2C, W-2 contract, direct-client and vendor requirements, rate and duration, urgent new requirements, remote or nationwide.
   - **Track B, Direct full-time:** W-2 FTE roles at H-1B-transfer-friendly employers, small and mid-sized companies, funded startups and product companies, remote, local or nationwide.
2. **Build a production-minded multi-agent system** that demonstrates agent orchestration, tools, shared memory, human-in-the-loop, observability and evaluation. It serves as an AI-engineering learning and interview project.

**Out of scope (by decision):** personal PERM or I-140 milestone tracking, and immigration-based restrictions on the search. Employer H-1B and PERM history stays as **employer intelligence**, mainly for Track B.

---

## 2. Revised requirements summary

| Area | v2 requirement |
|---|---|
| Tracks | Contract/C2C and full-time are first-class, each with its own view, ranking profile and digest section |
| Agents | Supervisor plus 9 specialist agents (see architecture doc); deterministic tools first, LLM only where it adds value |
| Orchestration | LangGraph (evaluated against CrewAI and custom code; §5) |
| Shared memory | SQLite knowledge base accessed through registered tools; LangGraph checkpoints for workflow state |
| Observability | Agent Operations page: runs, tools, timeline, counts, errors, retries, tokens and cost; pause, resume and trigger |
| Evaluation | Reusable eval framework: golden datasets, deterministic metrics, FP/FN analysis, E2E workflow tests, optional LLM-as-judge |
| Dashboard | All, Contract, Full-Time, Sponsors, Startup Radar, Watchlist, Agent Ops, Agent Eval, Applications, Settings |
| Config | Everything (keywords, categories, schedules, weights, rates, salary, notifications) in YAML plus the Settings UI |
| Data range | FY2024–FY2026 government data; future releases picked up automatically |
| Preferences | Nationwide search, prioritizing Remote-US and DFW; historical wage preference $120K (soft); configurable hourly rate and salary |
| Cost | No mandatory paid service; optional LLM providers later |
| Deployment | Local Windows; local Git only; isolated in `jobRadar/` |

---

## 3. Data sources: research results

### 3.1 Government sponsorship data

| Source | Status (2026-12-16) | Integration |
|---|---|---|
| DOL OFLC LCA disclosure (`LCA_Disclosure_Data_FY20XX_QN.xlsx`) | Files exist through FY2026 Q4 [verified on the page], **but dol.gov returns "Access Denied" (Akamai) to all automated clients** [verified] | **Drop folder:** download in a browser into `data/gov/inbox/`; the Sponsor Discovery Agent detects, hashes, converts and ingests. We do **not** circumvent the block |
| DOL OFLC PERM disclosure | Same, including the FY2024 old-form and new-form split | Same drop folder; column alias mapping per layout |
| USCIS H-1B Employer Data Hub | Hub online (FY2009–FY2026 Q4); bulk CSV only to FY2023; **uscis.gov also blocks automated download** [verified] | Drop folder; for FY2024+ export from the hub's Crosstab view as CSV |

Ingestion converts `.xlsx` to Parquet (python-calamine), aggregates per employer with DuckDB, and writes only aggregates and evidence samples to SQLite. A file is re-ingested only if its SHA-256 changed. Columns differ between years, so mapping uses alias lists and fails loudly with the available column names.

**Data meaning stays separate:** LCA certification is not a petition approval. USCIS approvals are actual petitions. PERM means green-card sponsorship history. All three are historical, and never evidence about a specific current job.

### 3.2 Contract/C2C sources (Track A)

The C2C market lives mostly in **recruiter emails, Dice, LinkedIn and Google Groups**, and none of those offers a permitted public API. Dice has no official API, and its scrapers sit in a terms-of-service grey zone [verified: no official developer program found]. So the strategy is:

| Source | Method | Credentials | Slice? |
|---|---|---|---|
| **HN "Who is Hiring?" and "Freelancer? Seeking freelancer?"** monthly threads | Official HN Algolia API [verified working] | None | **Yes** |
| **Contract postings on public ATS boards** (Lever `commitment`, Ashby `employmentType`, Greenhouse metadata) including staffing and consulting firms' own boards | Same connectors as Track B | None | **Yes** |
| **Email alert ingestion:** Dice, LinkedIn, Indeed alerts, recruiter requirement emails, Google Groups digests | (a) Save emails as `.eml` or `.txt` into `data/inbox/email/`, or paste into the UI; (b) IMAP connector later | (a) none; (b) app password | (a) **Yes**; (b) awaiting credentials |
| Remotive public API (`job_type=contract`) | Public JSON; terms reportedly limit fetch rate and redistribution, with a 24h delay [to verify] | None | Optional, off by default |
| Manual CSV import | UI upload | None | Yes |

Requirement parsing is deterministic: regex and lexicons for rate (`$65/hr`, `65-70 per hour`, `$X/hr on C2C`), duration (`6+ months`, `long term`), arrangement (C2C, W-2, 1099, C2H, FTE), location and remote, recruiter name, email and phone (only when present in the text), and skills. An optional LLM extractor (structured output) handles messy emails if enabled.

### 3.3 Startup and company discovery

| Source | Status | Slice? |
|---|---|---|
| **Y Combinator** via `yc-oss` unofficial mirror (`yc-oss.github.io/api/companies/hiring.json`, 6,416 companies, refreshed daily) [verified working] | Free JSON | **Yes** |
| HN "Who is Hiring" companies (also full-time roles and VISA mentions) | Free | **Yes** (shared with Track A) |
| SEC EDGAR Form D (recently funded) | Free official; needs a descriptive User-Agent with contact | Sprint 3 |
| Common Crawl index (bulk ATS slug discovery) | Free | Sprint 3 |
| VC portfolio pages (a16z, Techstars, Capital Factory) | Per-site adapters where terms allow | Sprint 4 |
| Crunchbase, Wellfound, Built In | Paid or no API | Manual import only |

### 3.4 ATS job APIs (career monitoring)

| ATS | Endpoint | Status |
|---|---|---|
| Greenhouse | `boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true` | Verified 200 |
| Lever | `api.lever.co/v0/postings/{site}?mode=json` | Verified 200 |
| Ashby | `api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=true` | Verified 200 (documented) |
| SmartRecruiters, Workable | Public posting APIs | Sprint 3 |
| Workday | Undocumented JSON | Sprint 4, only if terms permit |

---

## 4. Strategy notes (still valid from v1)

- **Highest-value full-time targeting:** employers with recent LCAs for similar titles (QA, SDET, test architect, AI/ML engineer, data quality) near the $120K+ preference, together with their live ATS boards.
- **The $100K H-1B fee** was vacated by D. Mass. on 2026-06-08, and the First Circuit denied a stay on 2026-07-24 (appeal pending). Outreach templates for Track B can briefly explain that the role is an existing cap-counted H-1B transfer.
- **Freshness wins:** the default views are "new in the last 24–48h, sorted by score".
- **No scraping** of LinkedIn, Indeed, Dice, Wellfound or Built In. Alerts from those platforms come in through **your own email**.

---

## 5. Orchestration framework decision (summary)

| Criterion | **LangGraph** | CrewAI | Custom Python |
|---|---|---|---|
| Deterministic nodes (no LLM required) | Yes, nodes are plain functions | LLM-centric agents (role, goal, backstory); deterministic flows possible but secondary | Yes |
| Parallel fan-out | `Send` API and parallel branches with state reducers | Async tasks | Hand-rolled (asyncio) |
| Checkpointing and resume | Built in (`SqliteSaver`) | Limited | Must build |
| Human-in-the-loop | `interrupt()` plus `Command(resume=...)` | `human_input` flag | Must build |
| Conditional routing | Conditional edges and `Command(goto=...)` | Process types | Hand-rolled |
| Footprint on a weak laptop | Moderate (langgraph plus langchain-core) | Heavier; pushes LLM calls per agent | Minimal |
| Industry and interview relevance | High | High | Low |

**Decision: LangGraph** for orchestration, with **plain Python tools** underneath and **no LLM required** for any agent. The architecture doc details this. CrewAI was rejected because its abstraction assumes every agent is an LLM persona, which conflicts with the cost constraint. Custom code was rejected because we would reimplement checkpoints, interrupts and fan-out, the very concepts worth learning.

### Embeddings / vector store decision

No vector database. With fewer than about 50k jobs and a few resumes, deterministic skill-taxonomy matching gives explainable results at zero cost. **Optional later:** a small local embedding model (for example `bge-small` via `fastembed`) to compute semantic job↔resume similarity, with vectors stored as BLOBs in SQLite and brute-force cosine in NumPy, which takes milliseconds at this scale. We'll add it only if eval results show deterministic matching misses relevant jobs (measured by the Resume Matching eval set).

---

## 6. Architecture overview

See [MULTI_AGENT_ARCHITECTURE.md](MULTI_AGENT_ARCHITECTURE.md). In short:

- **Two OS processes:** `worker` (APScheduler, which ticks the LangGraph supervisor workflow) and `dashboard` (Streamlit).
- **One shared knowledge base:** `data/radar.db` (SQLite, WAL mode). Separately, `data/checkpoints.db` holds the LangGraph checkpoints.
- **Agents** are LangGraph nodes or subgraphs that call **registered tools**. Every agent run and tool call is recorded for observability.

---

## 7. Roadmap (summary; details in IMPLEMENTATION_CHECKLIST.md)

| Milestone | Goal | Target |
|---|---|---|
| **M1, first vertical slice** | Supervisor workflow; YC startup discovery; career-page discovery; Greenhouse/Lever/Ashby monitoring; HN plus email-drop contract discovery; gov ingest (drop folder); verification; ranking per track; dashboard with real jobs; eval baseline | This session |
| M2, reliability | Scheduler hardening, expiry and repost logic, circuit breakers, notifications (desktop and email), Agent Ops controls | Next |
| M3, discovery breadth | SEC Form D, Common Crawl ATS discovery, SmartRecruiters and Workable, IMAP ingestion, identity merge queue UI | |
| M4, intelligence | Resume upload and matching, optional LLM provider layer, outreach drafts with HITL interrupt, LLM-judge evals | |
| M5, polish | Workday (if permitted), VC portfolios, cloud-ready packaging | |

---

## 8. Known limitations and risks

| Risk | Mitigation |
|---|---|
| Government sites block automated download | Browser download into the drop folder (once per quarter); the agent shows "awaiting files" status |
| C2C requirements mostly circulate by email | Email-drop ingestion now, IMAP later; deterministic parser with eval set |
| Unverified posting dates | `posted_at` only from ATS fields; otherwise null and the freshness score is penalized |
| ATS slug guessing produces false matches | Verification agent checks domain and name, with a confidence score and review status |
| Unofficial yc-oss mirror may change | Isolated tool; failure is visible in Agent Ops |
| Laptop resources | No LLM by default, small JSON APIs, batched DB writes, per-host concurrency limit 4 |

---

## 9. Your manual actions

1. **Download government files** (browser) into `jobRadar/data/gov/inbox/`:
   - From https://www.dol.gov/agencies/eta/foreign-labor/performance: `LCA_Disclosure_Data_FY2024_Q1..Q4`, `FY2025_Q1..Q4`, `FY2026_Q1..Q4` (.xlsx) and `PERM_Disclosure_Data_FY2024_Q4` (plus `_New_Form_`), `FY2025_Q4` and `FY2026_Q4`.
   - Optional: the USCIS hub Crosstab CSV export for FY2024–FY2026.
2. **Resumes:** place PDF or DOCX files in `jobRadar/data/resumes/` (git-ignored) and assign profiles in Settings.
3. **Email alerts:** save Dice, LinkedIn or recruiter requirement emails as `.eml` or `.txt` into `jobRadar/data/inbox/email/`, or paste them in the UI. IMAP credentials can be added later.
4. **Notifications:** SMTP credentials in `.env` when you're ready.

---

## 10. Sources

- DOL OFLC performance data: https://www.dol.gov/agencies/eta/foreign-labor/performance
- USCIS H-1B Employer Data Hub: https://www.uscis.gov/tools/reports-and-studies/h-1b-employer-data-hub
- USCIS archived hub files: https://www.uscis.gov/archive/h-1b-employer-data-hub-files
- $100K fee litigation: https://oiss.yale.edu/news/update-federal-appeals-court-upholds-decision-vacating-100000-h-1b-fee
- Ashby posting API: https://developers.ashbyhq.com/docs/public-job-posting-api
- yc-oss API: https://github.com/yc-oss/api
- Remotive API: https://github.com/remotive-com/remote-jobs-api
- LangGraph Graph API (Send, Command): https://docs.langchain.com/oss/python/langgraph/graph-api
- LangGraph interrupts: https://docs.langchain.com/oss/python/langgraph/interrupts
- SEC developer resources: https://www.sec.gov/developer
