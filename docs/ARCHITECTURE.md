# Opportunity Radar: architecture and agentic AI concepts

This document describes the system after Phases 1–3 (QA-focused discovery, resume selection, application
writing and the Application Center) and explains the agentic AI ideas it uses. The detailed component
reference is [MULTI_AGENT_ARCHITECTURE.md](../MULTI_AGENT_ARCHITECTURE.md). Where the two differ, this file
describes the current code.

## 1. In one paragraph

A **supervisor** plans each cycle and starts the **discovery agents** in parallel: government sponsor data,
startups, contract sources and your mailbox. Their results join in **career monitoring** and **data
verification**. Then **resume matching** (which now also *selects the resume to send*), **opportunity
ranking** (which now also enforces *exclusions* and groups *duplicate requirements*), **application writing**
(new: drafts that wait for your approval) and **notification** run. All agents share one knowledge base
(SQLite). Every decision that affects safety is a deterministic rule: QA relevance, exclusions, duplicates,
recipients, eligibility and sending controls. No language model is required, and nothing is ever sent
automatically.

```mermaid
flowchart LR
  P[supervisor_plan] -->|Send, parallel| SD[sponsor_discovery] & ST[startup_discovery] & CD[contract_discovery] & ED[email_discovery]
  SD & ST & CD & ED --> CM[career_monitoring<br/>deferred join] --> DV[data_verification]
  DV -->|something to score| RM[resume_matching<br/>+ resume selection]
  DV -->|nothing new| N
  RM --> RK[opportunity_ranking<br/>+ exclusions, requirement groups] --> AW[application_writing<br/>approval mode only] --> N[notification] --> F[supervisor_finalize]
  AW -. per draft .-> O[(outreach graph<br/>draft → interrupt → decision)]
```

## 2. Agentic AI concepts used, and where

| Concept | What it means | Where in the radar |
|---|---|---|
| **Supervisor / orchestrator** | One agent decides which others run, and why | `agents/supervisor.py`: due sources, pauses, manual requests; every choice is stored with a reason (`workflow_run.plan_reasons`) |
| **Parallel fan-out and join** | Independent work runs concurrently; a join waits for all branches | `graph.py`: LangGraph `Send` to the four discovery agents; `career_monitoring` is a deferred join node |
| **Conditional routing** | The graph chooses the next step from the state | `route_after_verification`: matching and ranking only when something changed |
| **Tools with allowlists** | An agent may only call the tools it was given | `@tool` registry (`runtime.py`); each agent's `ALLOWED_TOOLS`, e.g. the writer only has `apply.*`; calls are logged (`tool_call`) without email contents |
| **Structured handoffs** | Agents pass validated results, not free text | `AgentResult` (pydantic), checked on every run (`handoff_validity_rate` in evals) |
| **Shared memory** | Agents coordinate through a common store, not through each other | `radar.db` (jobs, matches, resumes, applications, drafts); LangGraph state carries only ids and counts |
| **Human in the loop** | The workflow stops for a person's decision and resumes from a checkpoint | `outreach.py`: `draft_outreach → interrupt() → save_decision`, checkpointed in `checkpoints.db`; approve/edit/reject in the Application Center |
| **Guardrails as code** | Rules a model can never override | `tools/exclusions.py`, `tools/applications.py` (recipients, readiness, duplicates, pre-send check), `scoring.eligibility_blocker`, composer checks |
| **Grounding** | Every stated fact must come from a source | Contacts and sponsorship evidence must appear in the email (body or headers); email skills must be in both the job and the resume file |
| **Untrusted input** | Fetched text is data, never instructions | Job descriptions are only parsed by regular expressions; only a cleaned job title is copied into an email, and suspicious titles are replaced by "this role" |
| **Evaluation** | Measured quality, not impressions | `evals/run.py`: 13 suites, incl. `qa_relevance`, `resume_selection`, `application_safety` (workflow cases) and `operational` (telemetry from real runs) |
| **Observability** | You can see what each agent did | `agent_run`, `tool_call`, `workflow_run`; Agent Operations page |
| **Optional model** | A model is a pluggable, replaceable part | `radar/llm.py`: `LLMProvider` interface, `NullProvider` by default (`llm.provider: none`) |

Why so few model calls: every task here has a deterministic, testable answer (regular expressions, set
overlap, rules). A model would add cost, latency and failure modes without improving these decisions. The
provider interface leaves room to *evaluate* a model later for one narrow job: suggesting a rewording of an
already valid draft. Such a suggestion must pass the same checks and your approval.

## 3. Phase 1: QA-focused discovery

- **QA relevance** (`tools/qa_relevance.py`) classifies every job as `qa`, `ai_quality`, `uncertain` or
  `non_qa`. It looks at the title family, testing **responsibilities** ("write automated tests", "test
  strategy", "regression testing") and testing-only **skills** (Selenium, Playwright, Tosca, test framework
  design and so on), so testing work under titles like "Software Engineer" or "Consultant" is found. Hardware
  and physical test roles (propulsion, avionics, RF, a "Quality Engineer" at a rocket maker) are `non_qa`.
  The reasons are stored (`job.qa_reasons`) and shown.
- **Search profiles** (`search_profiles`): `qa_focus` is active by default and shows `qa`, `ai_quality` and
  `uncertain`. Nothing is deleted: activate `all` in Settings to see every role again.
- **Exclusions** (`tools/exclusions.py`, config `exclusions`, edited in Settings and stored only in the
  git-ignored override). Matches use **identity fields only**: company name, sender, reply-to and contact
  addresses and domains, "Vendor:/Client:/Employer:" lines, forwarded "From:" lines, "Greetings from"
  lines and the signature. Configured domains and addresses are certain. An alias inside an unconfigured
  domain gives `review`, never an automatic action. A passing mention in a description is recorded but not
  acted on. The rule is enforced at discovery and ranking (`rank.apply_exclusions`, which also blocks
  alerts), at draft creation (`DraftRefused`) and before sending (`presend_check`).
- **Email headers** (`job.mail_meta`): From, Reply-To, List-Id, Message-ID, thread id and subject, read with
  the existing `gmail.readonly` scope. `python -m radar.cli mail-meta-backfill` fills them for older jobs
  (headers only, `format=metadata`).

## 4. Phase 2: resumes and resume selection

- Each resume (Settings → Resumes) has a profile name, target role families (QA Architect, QA Lead, QA
  Engineer, SDET, Test Automation Engineer, AI QA Engineer), seniority, active flag, version, and the original
  file (private, in `data/resumes`). Replacing a resume creates a new version and deactivates the old one.
- **Resume Selection** (`tools/resumes.py`, run by the Resume Matching agent):
  `score = 0.5 × skill overlap + 0.3 × role-family fit + 0.2 × seniority fit`. Seniority keeps the architect
  resume away from mid-level roles. The result is `auto` (an exact role-family match that clearly wins),
  `manual` (you confirm) or `missing` (upload a resume for that role). Matched skills are always the
  intersection of the job's skills and the skills in that file. Resumes are read, never modified. When the
  skill taxonomy changes, the skills are re-read from the same file.

## 5. Phase 3: application writing and the Application Center

- **Readiness** (`tools/applications.py::assess`) puts each QA job into one category, with the reasons:
  progress (interview, responded, applied) → blocked and excluded (exclusion, rejected by you, ineligible,
  W-2 only, already applied for this requirement) → needs manual review (uncertain fit or exclusion, same
  requirement from another vendor, unsafe recipient, resume to confirm) → resume missing → needs
  clarification (C2C or sponsorship not stated) → drafts awaiting approval → ready to apply.
- **Recipients**: only header addresses count automatically, Reply-To first. Your own addresses (configured,
  the Gmail `-from:` terms and the connected mailbox), no-reply senders, mailing lists, blocked senders and
  addresses found only in the body are never used without you. Job alerts from no-reply senders become
  "apply through the posting link".
- **Duplicate requirements**: jobs with a near-identical title (including seniority) and largely the same
  description are one requirement (`requirement_key`), whatever the vendor or the location format. Only one
  application is allowed per requirement.
- **Composer** (`tools/compose.py`): a greeting by first name (only when the header name is clearly a
  person), the cleaned title, your approved sentences when they apply (C2C, the C2C question, H-1B transfer,
  location only for onsite or hybrid roles near you), up to three skills from the selected resume, your
  closing and your signature. Checks: at most 120 words, no banned phrases, skills only from the resume, no
  links or addresses, your name set.
- **Application Writing agent** (`agents/application_writing.py`): Mode B (approval) drafts up to
  `drafts_per_run` ready jobs, best first, one per requirement, only with an `auto` resume and a verified
  recipient. Mode A (manual) drafts nothing. Mode C (auto-send) is not available. Pause it in the
  Application Center or in Settings.
- **Application Center** (`app/pages/0_Application_Center.py`, the daily view): category tabs, the reasons
  for each job, the resume choice (change it), approve or edit or reject a draft, download the resume to
  attach, mark as sent (after `presend_check`), reject with a reason (optionally hide similar titles or block
  the company), block company or sender, and mark recruiter responded or interview scheduled.

## 6. Phase 4: sending approved drafts (implemented, mocked and dry-run only; live sending not authorized)

Sending lives in one module, `radar/tools/gmail_send.py`. No agent can call it: it is not a registered tool,
and the only callers are the Application Center buttons and the `send-dry-run` CLI command. Mode C
(automatic sending) stays disabled.

- **Separate authorization.** `email-send-auth` asks only for `gmail.send` plus `openid email`, and stores
  `data/secrets/gmail_send_token.json` with the verified account address. The read-only token is never
  widened; `email-send-forget` deletes the send token.
- **Verified identity.** Before each send, the live account (userinfo) must match the recorded account and
  the mailbox the radar reads. A configured From address must be the primary address or an accepted
  Gmail send-as alias.
- **Threading.** Replies use the original message's `threadId`, `In-Reply-To` and `References`, re-read from
  Gmail (metadata only). The stored message id, thread and subject must match; the recipient must be the
  original From / Reply-To or a recipient you confirmed.
- **Attachment.** Only the draft's active resume (PDF or DOCX), present on disk, under the size limit, with
  the SHA-256 recorded at upload. The text must agree with whether a resume is attached. C2C-unknown
  clarification emails go without a resume.
- **Duplicates.** Each send first inserts a `send_attempt` row with a unique key (`app:{id}:{kind}`), so a
  second click or a second process fails on the database constraint. One vendor per client requirement
  (`requirement_key`). The daily limit counts sent, in-progress and uncertain attempts.
- **Uncertain results.** One POST, never retried. A connection that never reached Google voids the attempt;
  a timeout after the request, a 5xx or a 2xx without an id is **uncertain**. Uncertain attempts block a new
  send until "Check Gmail" finds the `X-Radar-Attempt` marker in the thread, or you mark it sent / not sent.
- **Emergency stop.** Settings → Sending, the Application Center button, `send-stop`, or the file
  `data/STOP_SENDING`. It is checked before the checks and again just before the Gmail call.
- **Dry run** (default `sending.dry_run: true`) runs every check and builds the exact message, records a
  `dry_run` attempt and never calls the send endpoint.
