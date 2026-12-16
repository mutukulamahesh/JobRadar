# Agentic AI Learning Guide, explained through Opportunity Radar

This guide explains how a multi-agent system is built, using this codebase as the worked example. Every concept points to the code that implements it. It ends with interview-style questions and answers.

> Reading order: §1–3 (what an agent is here, and why LangGraph) → §4–7 (orchestration, state, tools) → §8–10 (memory, HITL, LLMs) → §11–12 (evaluation and observability) → §13 (interview Q&A).

---

## 1. What counts as an "agent" in this system

An **agent** here is a unit with four things:

1. **A goal**: one sentence, `PURPOSE` in each module.
2. **An allowlist of tools** it may call: `ALLOWED_TOOLS`.
3. **Decisions** it makes at runtime, such as what to process, what to skip, when to back off, and whether a result is partial.
4. **A structured result** handed to the next step: `AgentResult`, validated with pydantic.

An LLM is **optional**. Most agents here are deterministic, because the decisions are rule-shaped (is this source due? did this board 404?) and a model would add cost and nondeterminism without adding accuracy. The LLM fits where text is ambiguous; see §10.

| Component | Agent or tool? | Why |
|---|---|---|
| Supervisor ([radar/agents/supervisor.py](radar/agents/supervisor.py)) | Agent | Decides which agents run this cycle (due / paused / forced) |
| Career Monitoring ([radar/agents/career_monitoring.py](radar/agents/career_monitoring.py)) | Agent | Chooses companies to investigate within a budget, polls due boards, backs off failing ones |
| Data Verification ([radar/agents/verification.py](radar/agents/verification.py)) | Agent | Judges trust: links, identity, duplicates, staleness, conflicts |
| `classify_sponsorship`, `parse_requirement` ([radar/tools/text.py](radar/tools/text.py)) | Tool | Pure functions: same input, same output, no decisions about *what* to do |
| `kb.upsert_job` ([radar/tools/kb.py:226](radar/tools/kb.py#L226)) | Tool | Controlled write into shared memory |

**Interview line:** "An agent is a goal-directed loop with tools and decisions; the LLM is one possible decision engine, not the definition."

---

## 2. Framework choice: LangGraph vs CrewAI vs custom code

| Criterion | LangGraph | CrewAI | Custom |
|---|---|---|---|
| Explicit control flow (graph) | ✅ nodes and edges you define | Role/task abstraction, flow is implicit | ✅ but you build it all |
| Parallel fan-out and join | ✅ `Send`, deferred nodes | Limited | Manual threads |
| Durable state and checkpoints | ✅ SQLite/Postgres savers | Partial | Build yourself |
| Human-in-the-loop pause/resume | ✅ `interrupt()` + `Command(resume=…)` | Callback-based | Build yourself |
| Works without an LLM | ✅ nodes are plain functions | Built around LLM agents | ✅ |

**Decision: LangGraph.** This system needs deterministic routing, parallelism, persistence and HITL more than it needs conversational role-play. CrewAI shines when agents are LLM personas collaborating in natural language; that's not this workload. Pure custom code would mean rebuilding checkpointing and interrupts.

---

## 3. The graph at a glance

```mermaid
flowchart LR
  START --> P[supervisor_plan]
  P -- Send --> S[sponsor_discovery]
  P -- Send --> Y[startup_discovery]
  P -- Send --> C[contract_discovery]
  P -- nothing due --> CM
  S --> CM[career_monitoring<br/>defer=True join]
  Y --> CM
  C --> CM
  CM --> V[data_verification]
  V -- jobs to score --> M[resume_matching] --> R[opportunity_ranking] --> N[notification]
  V -- nothing to score --> N
  V -- nothing planned --> F
  N --> F[supervisor_finalize] --> END
```

Built in [radar/graph.py:115](radar/graph.py#L115) (`build_cycle_graph`). Print the live version with `python -m radar.cli graph`.

---

## 4. Orchestration: supervisor, parallel fan-out, deferred join

**Supervisor planning** ([radar/agents/supervisor.py:21](radar/agents/supervisor.py#L21)). `plan()` looks at each discovery agent and records a reason for every decision: `paused`, `forced by user`, `due (last success 7h ago)`, or `not due`. The reasons are stored on `workflow_run.plan_reasons` and shown in Agent Operations. Recording *why* an agent ran is as important as recording *that* it ran.

**Parallel fan-out with `Send`** ([radar/graph.py:66-81](radar/graph.py#L66-L81)):

```python
if discovery:
    return Command(update=update, goto=[Send(a, payload) for a in discovery])
return Command(update=update, goto="career_monitoring")
```

`Command(goto=[Send(...), ...])` starts several nodes in the same superstep, so they run in parallel. Nothing due means a jump straight past discovery.

**Deferred join** ([radar/graph.py:121](radar/graph.py#L121)):

```python
g.add_node("career_monitoring", agent_node("career_monitoring"), defer=True)
```

`defer=True` makes the node wait until all pending branches finish. Career monitoring needs the companies the discovery agents just found, so it must not start early.

**Conditional routing** ([radar/graph.py:84](radar/graph.py#L84)). `route_after_verification` sends the run to matching and ranking only when something needs scoring, otherwise straight to notification or finalize. That saves work on quiet cycles.

**Every agent is wrapped the same way** ([radar/graph.py:50](radar/graph.py#L50), `agent_node`). It checks the plan, then calls `run_agent` (telemetry plus contract validation), then converts the result into a state update.

---

## 5. Communication and shared state

Agents never call each other. They communicate through two channels:

1. **Graph state** (`CycleState`, [radar/graph.py:30](radar/graph.py#L30)) carries small handoff data: which job IDs changed, which companies are new, each agent's result.
2. **The knowledge base** (SQLite, [radar/models.py](radar/models.py)) holds the durable facts: companies, boards, jobs, evidence and scores.

State fields that parallel branches write use **reducers**:

```python
agent_results: Annotated[list[dict], operator.add]
changed_job_ids: Annotated[list[int], operator.add]
```

Without a reducer, two parallel branches writing the same key would conflict. With `operator.add`, their lists are concatenated.

**Handoff contract.** Each agent returns an `AgentResult` ([radar/runtime.py:59](radar/runtime.py#L59)). `run_agent` re-validates it at the boundary ([radar/runtime.py:205](radar/runtime.py#L205)), and an invalid result becomes `status="failed"` instead of corrupting downstream steps. Test: `test_invalid_handoff_is_rejected` in [tests/test_runtime.py](tests/test_runtime.py).

---

## 6. Tool registration and permissions

Tools are plain functions registered with a decorator ([radar/runtime.py:39](radar/runtime.py#L39)):

```python
@tool("kb.upsert_job", category="kb", description="Insert/update a job; detects changes and reposts")
def upsert_job(ctx, fields: dict) -> dict: ...
```

Agents call tools only through `ctx.call(name, ...)` ([radar/runtime.py:118](radar/runtime.py#L118)), which:

- **enforces the allowlist** (`fnmatch` patterns such as `"ats.*"`), raising `ToolNotPermitted` otherwise;
- **times the call** and aggregates per-tool stats;
- **writes a `tool_call` row** for external I/O (capped at 300 per run; high-volume KB tools are aggregated with `log_calls=False`);
- **re-raises errors** so the agent decides how to recover.

Connector tools are generated dynamically: [radar/tools/ats.py](radar/tools/ats.py) registers `ats.<name>.fetch_jobs` and `ats.<name>.probe` for every connector. Adding an ATS means adding one class.

**Why allowlists matter:** least privilege. The ranking agent cannot fetch URLs; the discovery agents cannot write scores. A prompt-injected job description can't make a tool-using LLM call tools its agent doesn't own. Test: `test_permission_violation_inside_agent_fails_the_run`.

---

## 7. Deterministic tools and (optional) LLM collaboration

The pipeline is deterministic first:

| Step | Deterministic implementation | Where an LLM *could* add value later |
|---|---|---|
| Role relevance | Ordered regex families ([radar/tools/text.py](radar/tools/text.py), `classify_title`) | Ambiguous titles ("Member of Technical Staff") |
| Sponsorship | Sentence rules with evidence spans ([radar/tools/text.py:241](radar/tools/text.py#L241)) | Adjudicating `conflicting` cases only |
| Contract parsing | Regex for rate, duration, arrangement, contacts | Messy recruiter emails |
| Matching | Skill-set overlap with explanations ([radar/tools/scoring.py](radar/tools/scoring.py)) | Semantic similarity (only if evals show a recall gap) |
| Outreach | Fact-only templates ([radar/outreach.py](radar/outreach.py)) | Drafting, with grounding checks and human approval |

**Pattern for adding an LLM safely** (planned in M4):

1. The deterministic path runs first; the LLM handles only the uncertain cases (escalation, not replacement).
2. The LLM output is schema-validated (pydantic).
3. A **grounding check**: every extracted value must literally appear in the source. `grounded()` ([radar/tools/text.py:568](radar/tools/text.py#L568)) already guards the deterministic extractors.
4. The eval suite compares LLM against deterministic on the same golden set *before* switching.
5. Token and cost telemetry go through `ctx.record_llm_usage` ([radar/runtime.py:162](radar/runtime.py#L162)), already shown in Agent Operations.

**Prompt-injection stance:** job descriptions and emails are untrusted data. They are parsed as text (`html_to_text` drops scripts), never executed, and never used as instructions. Test: `test_html_is_treated_as_text_not_instructions`.

---

## 8. Memory and checkpoints

| Memory type | Where | Lifetime |
|---|---|---|
| Working state for one cycle | `CycleState` in LangGraph | One run |
| Checkpoints (resume, inspect, HITL) | `data/checkpoints.db` via `SqliteSaver` ([radar/graph.py:135](radar/graph.py#L135)) | Durable |
| Long-term knowledge | SQLite KB: companies, boards, jobs, evidence, scores | Durable |
| Source cursors (incremental work) | `source_state` table (HN processed post IDs, email hashes, parser key) | Durable |
| Large analytical data | DuckDB sponsor directory, Parquet | Durable |

**Incremental processing** makes repeated runs cheap: the HN cursor skips posts already seen, email files are tracked by SHA-256, boards have per-board schedules with backoff, and `kb.upsert_job` uses a content hash so unchanged jobs aren't re-scored.

**Thread IDs must be unique per run.** `cycle-{id}-{timestamp}` ([radar/graph.py:142](radar/graph.py#L142)). An ID alone is reused after a database reset, and LangGraph would resume the old thread's state.

**Derived data must be re-derivable.** When parsing logic or classification config changes, `intel.reparse_outdated` ([radar/tools/intel.py:111](radar/tools/intel.py#L111)) re-derives stored jobs, keyed by `PARSER_VERSION` plus a config hash. Without this, a job fetched once would keep its old, worse parse forever. This was found on real data: a Kuwait job kept `is_us=None` after the parser was fixed.

**Vector store: deliberately none.** Matching works on a controlled skill taxonomy, which is explainable and evaluable. An embedding index (fastembed with SQLite BLOBs) is planned only if the matching eval shows a recall gap.

---

## 9. Human-in-the-loop (HITL)

Outreach is a separate small graph ([radar/outreach.py:94](radar/outreach.py#L94)): `draft_outreach → await_approval → save_decision`.

```python
def await_approval(state):
    decision = interrupt({"draft_id": ..., "draft_text": ...})   # graph pauses, state checkpointed
```

The dashboard (Applications page) later calls:

```python
app.invoke(Command(resume={"decision": "approve", "text": edited}), cfg)
```

Properties worth knowing:

- The pause survives restarts, because the state lives in the checkpointer.
- **Nothing is sent automatically.** Approval only marks the draft ready for *you* to send.
- Drafts use only job facts and matched skills, never invented experience.
- Sensitive questions (immigration status, legal declarations) are never answered automatically.

Test: `test_outreach_requires_human_approval` in [tests/test_workflow.py](tests/test_workflow.py).

---

## 10. Error handling and recovery

| Failure | Handling | Code |
|---|---|---|
| Agent body raises | `run_agent` never raises; it records `failed` with a trace | [radar/runtime.py:186](radar/runtime.py#L186) |
| One source of several fails | Agent returns `partial`; other sources still processed | [radar/agents/contract_discovery.py:94](radar/agents/contract_discovery.py#L94) |
| ATS board 404 / repeated failures | Exponential backoff; disabled after a 404 or 8 failures | [radar/tools/kb.py:201](radar/tools/kb.py#L201) |
| HTTP 429/5xx | Retries with backoff, honors `Retry-After` | [radar/tools/http.py](radar/tools/http.py) |
| Workflow status | `success` / `partial` / `failed` / `idle` derived from agent results | [radar/graph.py:95](radar/graph.py#L95) |
| Worker killed mid-cycle | Next start marks stranded runs `failed (interrupted)` | [radar/worker.py](radar/worker.py) `recover_interrupted` |
| Blocked by site (dol.gov / uscis.gov Akamai 403) | **Not circumvented.** Browser download into a drop folder | [radar/tools/gov.py](radar/tools/gov.py) |

---

## 11. Evaluation

Three layers (details in [evals/README.md](evals/README.md)):

1. **Component suites:** golden JSONL datasets run against the deterministic tools. They report accuracy, per-class precision/recall/F1, confusion matrices, and FP/FN lists, with pass thresholds chosen per error cost. For example, a false "sponsors visas" is worse than a missed one, so `explicit_yes` precision is gated at 0.9.
2. **Operational suite:** reads real telemetry. It checks workflow completion rate, tool success rate, handoff validity (every stored result re-validates), and grounding (contacts, evidence and matched skills must exist in the source).
3. **E2E tests:** the whole graph with stubbed sources, including a failing source → `partial`, pause → skipped, re-derivation, and HITL.

**Practice that paid off:** run the eval, look at real failures, add them to the dataset (`"origin": "live run ..."`), then fix. The first eval run found six parser bugs (e.g., "U.S." split sentences, so "Must be a U.S. citizen" was missed). The first live inspection found three more that the hand-written golden set had not anticipated.

**Honest limit:** the golden sets are small and were written by the implementer. Passing them means "no known regressions", not "accurate in the wild". The next step is a labelled sample of real stored jobs.

---

## 12. Observability

- `workflow_run`: plan, reasons, status, duration.
- `agent_run`: inputs and outputs summaries, counts, retries, errors, tokens, cost.
- `tool_call`: per-call status, duration, error.

The **Agent Operations** page renders a Gantt timeline (status colors always paired with text labels), per-agent cards with pause/resume and run-now, tool stats and source health. **Agent Evaluation** shows the eval history and drill-downs.

Privacy rule: logs hold summaries and counts only. No credentials, no resume text, no email bodies, no model reasoning.

---

## 13. Interview Q&A

**Q: Why not make every agent an LLM agent?**
Cost, latency and nondeterminism for no accuracy gain. Most decisions here are rules, like due-ness, backoff and dedup. I use deterministic tools by default and escalate only ambiguous cases to an LLM, behind schema validation and grounding checks, after an eval shows it beats the baseline.

**Q: How do parallel agents avoid clobbering shared state?**
Graph-state keys written in parallel use reducers (`operator.add`). Durable writes go through KB tools with upsert semantics and SQLite WAL with a busy timeout. Agents don't share mutable objects.

**Q: How do you stop a misbehaving agent from doing damage?**
Per-agent tool allowlists enforced at call time, validated handoff contracts, a never-raise wrapper, and HITL for anything outward-facing. Untrusted text is never treated as instructions.

**Q: How do you know the system works?**
Golden-set component evals with error-cost-aware thresholds, an operational eval on real telemetry, and E2E tests of the graph, including failure paths. Real failures are fed back into the datasets.

**Q: What happens if the process dies mid-run?**
Checkpoints persist per-node state. On restart the worker closes stranded runs as interrupted, and the next scheduled cycle re-plans from source cursors, so work is incremental and idempotent (content hashes, upserts).

**Q: Supervisor vs swarm?**
A supervisor is a good fit when steps have clear dependencies (discovery → careers → verify → rank) and you want auditable plans. A swarm or peer handoff fits open-ended collaboration. Here, the plan and its reasons are data you can inspect.

**Q: When would you add a vector store?**
When an eval shows the keyword/taxonomy matcher misses relevant jobs (a recall gap) that embeddings would catch. Until then it adds infrastructure without measured benefit.
