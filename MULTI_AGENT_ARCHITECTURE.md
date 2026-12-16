# Opportunity Radar: Multi-Agent Architecture

> Version 1.0 (M1). This describes what is implemented, or planned where marked **(M2+)**.
> Framework: **LangGraph 1.3** on Python 3.13, with SQLite (WAL) as shared memory, DuckDB for government data, and Streamlit for the UI.

---

## 1. Design principles

1. **Agency doesn't require an LLM.** Here an *agent* is a component with its own **goal**, its own **allowed tools**, **decisions** about what to do this run (what is due, what to skip, when to back off), and **structured output** to the shared state. An LLM is one optional tool an agent may use.
2. **Deterministic first.** Parsing, matching, ranking and verification are deterministic, so they are cheap, testable and explainable. LLM calls are allowed only at listed *LLM-optional points* (§6) and are off by default.
3. **Shared memory goes through tools.** Agents never write SQL directly. They call **registered tools** (`radar/tools/…`), which are permission-checked per agent and logged.
4. **Workflow state is small; knowledge is large.** LangGraph state carries IDs, counts and summaries. Companies, jobs and evidence live in the SQLite knowledge base.
5. **Everything is observable and evaluable.** Every agent run and tool call is recorded, and every classifier has a golden dataset.

---

## 2. System context

```mermaid
flowchart LR
  subgraph Sources
    YC[yc-oss YC dataset]
    HN[HN Who is Hiring API]
    ATS[Greenhouse / Lever / Ashby APIs]
    WEB[Company websites]
    GOV[(data/gov/inbox<br/>DOL LCA/PERM, USCIS CSV)]
    MAIL[(data/inbox/email<br/>.eml/.txt alerts & requirements)]
  end
  subgraph Worker["worker process (APScheduler)"]
    SUP[Supervisor workflow<br/>LangGraph]
  end
  subgraph Store["shared memory"]
    KB[(radar.db<br/>knowledge base)]
    CK[(checkpoints.db<br/>LangGraph checkpoints)]
  end
  UI[Streamlit dashboard]
  YOU((You))
  Sources --> SUP
  SUP <--> KB
  SUP <--> CK
  UI <--> KB
  UI -- run requests / pause / approve --> KB
  UI -- resume HITL --> CK
  YOU <--> UI
  SUP -- digest / desktop alert --> YOU
```

---

## 3. Agents vs. tools: who is what

| Component | Kind | LLM? | Why it's an agent (or not) |
|---|---|---|---|
| **Supervisor** | Orchestrator agent (LangGraph router) | Optional planner **(M4)**; rule-based by default | Decides which agents are due, respects pauses and manual requests, fans out in parallel, routes conditionally, consolidates results |
| **Sponsor Discovery** | Agent | No | Decides which government files are new or changed, ingests them, and creates or updates sponsor companies and evidence |
| **Startup Discovery** | Agent | No | Pulls startup sources, filters for US relevance, enriches companies, and queues them for career discovery |
| **Contract Discovery** | Agent | Optional extractor for messy emails **(M4)** | Pulls HN threads and email inbox files, parses requirements (rate, duration, C2C), and classifies arrangements |
| **Career Monitoring** | Agent | No | Chooses which companies need career discovery and which boards are due, then polls, diffs and expires jobs, with backoff |
| **Data Verification** | Agent | Optional for conflicting sponsorship text **(M4)** | Validates links, identity and sponsorship statements; deduplicates; flags stale or missing data; assigns confidence |
| **Resume Matching** | Agent | Optional semantic scorer **(M4)** | Picks the best resume or profile per job, explains matched and missing skills |
| **Opportunity Ranking** | Agent | No | Applies the **track-specific** scoring profile and writes score history with explanations |
| **Notification** | Agent | No | Chooses what to alert on (thresholds, dedup, quiet hours), builds the digest, and delivers it |
| **Application & Outreach** | HITL agent (separate graph) | Optional drafting **(M4)**; templates by default | Drafts, then **pauses for your approval** (`interrupt`), then records the decision. It never sends anything |
| HTTP client, ATS connectors, parsers, normalizers, scorers, DB upserts | **Tools** | No | Stateless functions with typed inputs and outputs, registered in the tool registry |

---

## 4. Main workflow: `discovery_cycle`

```mermaid
flowchart TD
  START((start)) --> SUP[supervisor_plan]
  SUP -- "Send (parallel, only due & unpaused)" --> SD[sponsor_discovery]
  SUP -- Send --> ST[startup_discovery]
  SUP -- Send --> CD[contract_discovery]
  SUP -- "no discovery due" --> CM
  SD --> CM[career_monitoring]
  ST --> CM
  CD --> CM
  CM --> VER[data_verification]
  VER -- "changed jobs or forced" --> RM[resume_matching]
  VER -- "nothing changed" --> FIN
  RM --> RK[opportunity_ranking]
  RK --> NT[notification]
  NT --> FIN[supervisor_finalize]
  FIN --> END((end))
```

- **Parallelism:** the supervisor returns `Command(goto=[Send(agent, payload), …])`. LangGraph runs the discovery agents concurrently in the same superstep, in threads. `career_monitoring` is a **deferred join node**: it runs once, after all parallel branches finish.
- **Dependencies:** discovery creates companies, career monitoring finds their boards and polls them, verification checks the results, matching and ranking score them, and notification delivers them.
- **Conditional routing:** `route_after_verification` skips matching and ranking when nothing changed and no run was forced.
- **Self-skipping:** a stage that isn't due (for example, career monitoring with no boards due) records a `skipped` run with the reason, so the timeline stays complete.

### 4.1 Workflow state (LangGraph channel schema)

```python
class CycleState(TypedDict):
    workflow_run_id: int
    trigger: str                       # "schedule" | "manual"
    forced_agents: list[str]           # from manual run requests
    plan: list[str]                    # supervisor decision
    agent_results: Annotated[list[dict], operator.add]   # one AgentResult per agent (reducer = append)
    new_company_ids: Annotated[list[int], operator.add]
    changed_job_ids: Annotated[list[int], operator.add]
    errors: Annotated[list[dict], operator.add]
```

The reducers (`operator.add`) are what make parallel writes safe: each branch appends, and none overwrites another.

### 4.2 Agent result contract (handoff payload)

```python
class AgentResult(BaseModel):          # pydantic, validated at every handoff
    agent: str
    status: Literal["success", "partial", "failed", "skipped"]
    summary: str                       # one-line human summary
    companies_discovered: int = 0
    jobs_discovered: int = 0
    jobs_changed: int = 0
    new_company_ids: list[int] = []
    changed_job_ids: list[int] = []
    metrics: dict[str, float | int | str] = {}
    errors: list[str] = []
```

Handoff correctness is asserted in tests and evals: each agent's output must validate, and IDs passed downstream must exist in the knowledge base.

---

## 5. Agents in detail

| Agent | Trigger and schedule (default) | Tools (allowlist) | Writes | Output |
|---|---|---|---|---|
| Supervisor | Every worker tick (5 min) and manual requests | `kb.agent_controls`, `kb.source_states`, `kb.boards_due_count` | `workflow_run` | `plan` |
| Sponsor Discovery | When the inbox has new or changed files (checked every 60 min) | `gov.scan_inbox`, `gov.ingest_file`, `kb.upsert_sponsor_company` | `gov_file`, `company`, `sponsor_stat`, `sponsor_evidence` | Companies and sponsors added |
| Startup Discovery | Every 12h | `yc.fetch_hiring`, `kb.upsert_company` | `company` (website, team size, stage, batch) | New companies |
| Contract Discovery | HN every 6h; email inbox every 15 min | `hn.fetch_hiring_thread`, `hn.parse_post`, `email.scan_inbox`, `email.parse`, `text.parse_requirement`, `kb.upsert_job` | `job` (track = contract, plus HN full-time posts) | Jobs discovered |
| Career Monitoring | Boards due (30 min each); career discovery budget of N companies per run | `careers.discover`, `ats.<x>.fetch_jobs`, `kb.upsert_board`, `kb.sync_board_jobs` | `career_board`, `job` | New, changed and closed jobs |
| Data Verification | After monitoring | `verify.links`, `verify.identity`, `verify.sponsorship`, `verify.dedupe`, `verify.staleness` | `job.verification_*`, `job.dup_group` | Issues flagged |
| Resume Matching | Changed jobs, or resumes or profiles changed | `resume.profiles`, `match.score` | `job_match` | Best resume and explanation |
| Opportunity Ranking | After matching | `rank.score` (track profiles) | `job.score*`, `job_score` history | Ranked jobs |
| Notification | After ranking; daily digest at a configured time | `notify.candidates`, `notify.desktop`, `notify.email`, `notify.digest_file` | `notification_log` | Alerts sent or pending |
| Outreach (HITL) | On "Prepare outreach" in the Applications page | `outreach.draft`, `interrupt`, `kb.save_draft` | `outreach_draft` | Approved or rejected draft |

---

## 6. LLM-optional points (all off in M1)

| Where | Purpose | Guardrails |
|---|---|---|
| Contract Discovery: `llm.extract_requirement` | Messy recruiter emails into a structured requirement | JSON-schema structured output; **grounding check** (every extracted email, rate or skill must appear in the source text); falls back to the deterministic parser |
| Verification: `llm.adjudicate_sponsorship` | Only for `conflicting` sponsorship text | Must quote the evidence span; a span not found in the text means the output is rejected |
| Resume Matching: `llm.semantic_match` | Qualitative fit for top-N jobs only | Can't add skills that aren't in the resume; cached per (job hash, resume hash) |
| Outreach: `llm.draft` | Personalized drafts | Facts limited to resume and job data; HITL approval required |
| Supervisor: `llm.plan` | Natural-language goal into a plan | The plan must be a subset of the known agents; validated |

The provider interface (`radar/llm.py`) supports Anthropic (default model `claude-opus-5-5`, or `claude-haiku-5-5` to save cost), OpenAI and Ollama **(M4)**. Every call records tokens and an estimated cost to `agent_run`. Web and job text is always passed as **data** inside delimited blocks, never as instructions.

---

## 7. Tools: registration and invocation

```python
@tool("ats.greenhouse.fetch_jobs", category="ats", description="List open jobs on a Greenhouse board")
def fetch_greenhouse(ctx: AgentContext, board_id: str) -> list[RawJob]: ...
```

- `@tool` puts the function in `TOOL_REGISTRY` with its name, category and description.
- Each agent declares `allowed_tools`. `ctx.call("ats.greenhouse.fetch_jobs", board_id=...)` checks the allowlist (raising `ToolNotPermitted` otherwise), times the call, captures retries and success or failure, and writes a `tool_call` row with **summarized** arguments and results (secrets and personal data redacted).
- **Adding a new ATS** means adding a new module that registers `ats.<name>.fetch_jobs` and `ats.<name>.probe`, then adding the name to `connectors` in config. The core code doesn't change.

---

## 8. Shared memory (knowledge base)

```mermaid
erDiagram
  company ||--o{ company_alias : has
  company ||--o{ sponsor_stat : has
  company ||--o{ sponsor_evidence : has
  company ||--o{ career_board : has
  career_board ||--o{ job : lists
  company ||--o{ job : employs
  job ||--o{ job_match : scored_against
  resume ||--o{ job_match : used_in
  job ||--o{ job_score : history
  job ||--o| application : tracked_by
  application ||--o{ application_event : log
  application ||--o{ outreach_draft : drafts
  workflow_run ||--o{ agent_run : contains
  agent_run ||--o{ tool_call : invokes
```

| Memory type | Where | Used by |
|---|---|---|
| Employer knowledge (profiles, aliases, sponsorship, boards) | `company*`, `sponsor_*`, `career_board` | All discovery agents, ranking, UI |
| Opportunities and evidence | `job`, `job_match`, `job_score` | Verification, matching, ranking, notification, UI |
| User preferences | `config/radar.yaml` plus `data/settings.override.yaml` (UI edits) | All agents |
| Agent and episodic memory (past runs and decisions) | `workflow_run`, `agent_run`, `tool_call`, `source_state` | Supervisor (scheduling, backoff), Agent Ops |
| Workflow checkpoints | `data/checkpoints.db` (LangGraph `SqliteSaver`) | Resume failed or interrupted runs; HITL |
| Notification memory | `notification_log` (dedup keys) | Notification agent |
| Evaluation history | `eval_run` | Agent Evaluation page |

**Incremental processing:** government files are skipped when their SHA-256 is unchanged. ATS jobs are diffed by `content_hash`, so unchanged jobs are only touched with `last_seen_at`. HN threads keep a cursor of processed comment IDs, and email files are tracked by hash. Matching and ranking run only for changed jobs, unless config changes.

**No vector database:** see PROJECT_PLAN §5. If added, embeddings go in a SQLite BLOB column with brute-force cosine.

---

## 9. Track-specific ranking profiles

| Component | Full-time weight | Contract weight | Notes |
|---|---|---|---|
| Skill and role match | 30 | 35 | Best resume or profile |
| Sponsorship evidence | 25 | **0** | Contract jobs are never penalized with full-time sponsor criteria |
| Freshness | 15 | 25 | Verified `posted_at` preferred; first-seen used with a penalty |
| Employer fit (size, type, industry) | 10 | 0 | Unknown is neutral (0.5) |
| Location (Remote-US, DFW) | 10 | 15 | |
| Compensation (salary or hourly rate) | 5 | 15 | Unknown is neutral |
| Stability (funding, LCA trend) | 5 | 0 | Unknown is neutral |
| Arrangement fit (C2C, W-2, 1099) | n/a | 10 | Configurable acceptability |

**Eligibility flags** (both tracks; flagged and greyed out, never silently deleted): "US citizens only", "clearance required", "no H-1B / no sponsorship" (full-time), "no C2C / W-2 only" (contract, soft). All weights are editable in Settings.

---

## 10. Human-in-the-loop: `outreach` graph

```mermaid
flowchart LR
  S((start)) --> D[draft_outreach<br/>template / optional LLM] --> A{{"interrupt()<br/>await approval"}}
  A -- approve/edit --> SAVE[save_approved] --> E((end))
  A -- reject --> REJ[record_rejection] --> E
```

The graph runs with `thread_id = "outreach-<application_id>"` and the SQLite checkpointer. The UI shows the pending draft, and your decision resumes the thread with `Command(resume={"decision": "approve", "text": edited})`. **Nothing is ever sent automatically.** "Approved" means ready for you to copy and send.

---

## 11. Observability

- `workflow_run` (trigger, plan, status, duration) → `agent_run` (status, task, input and output summary, counts, retries, errors, tokens, cost, duration) → `tool_call` (tool, status, duration, argument and result summary).
- The **Agent Operations** page shows the per-agent latest status, last and next run, success and failure counts, the workflow timeline (Gantt of agent runs in a workflow), tool-call drill-down, and pause, resume and run-now controls.
- Logs never contain credentials, resume text or email bodies. Only counts, IDs, titles and short evidence spans are stored. Model reasoning is never logged; only structured outputs are.

---

## 12. Evaluation architecture

| Layer | What | How |
|---|---|---|
| Unit (pytest) | Each tool | Deterministic asserts; `respx` mocks HTTP |
| Component evals | Sponsorship classifier, contract parser, role relevance, identity resolution, dedup, skill extraction, ranking order | Golden JSONL datasets in `evals/datasets/`, metrics (accuracy, precision, recall, F1, confusion matrix, FP/FN lists), stored in `eval_run` |
| Workflow E2E | Full `discovery_cycle` with mocked sources | Asserts plan, parallel execution, handoff validity, KB contents, telemetry rows, error recovery (one source fails, others succeed, run status `partial`) |
| Operational metrics | Tool success rate, workflow completion rate, latency, retries | Computed from telemetry tables |
| LLM evals **(M4)** | Grounding/hallucination checks, optional LLM-as-judge for outreach quality | Grounding is deterministic; the judge is optional and recorded with cost |

---

## 13. Processes and deployment

- `scripts/start.bat` starts `python -m radar.worker` and `streamlit run app/Home.py`, writing PIDs to `data/pids/`. `scripts/stop.bat` stops both.
- Moving to the cloud later means running the same two processes in one small VM or container. SQLite can be swapped for Postgres via the SQLAlchemy URL, and the LangGraph checkpointer for `PostgresSaver`.
