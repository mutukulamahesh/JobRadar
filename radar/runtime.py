"""Agent runtime: tool registry, permission-checked tool invocation, and telemetry.

Key ideas (see AGENTIC_AI_LEARNING_GUIDE.md):
* Tools are plain Python functions registered with @tool. They take an AgentContext first.
* Each agent declares an allowlist; ctx.call() enforces it, times the call and records telemetry.
* High-volume internal tools are aggregated (tool_stats) instead of writing one row per call.
"""

from __future__ import annotations

import fnmatch
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel, Field

from radar.config import load_config
from radar.db import session_scope
from radar.models import AgentRun, ToolCall, utcnow

# ---------------------------------------------------------------- tool registry


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., Any]
    category: str
    description: str
    log_calls: bool  # write one tool_call row per call (external I/O); otherwise aggregated only


TOOL_REGISTRY: dict[str, ToolSpec] = {}


def tool(name: str, *, category: str, description: str, log_calls: bool = True):
    """Register a function as an agent tool. The function must accept `ctx` as its first argument."""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        if name in TOOL_REGISTRY and TOOL_REGISTRY[name].fn is not fn:
            raise ValueError(f"duplicate tool name {name}")
        TOOL_REGISTRY[name] = ToolSpec(name, fn, category, description, log_calls)
        fn.tool_name = name  # type: ignore[attr-defined]
        return fn

    return deco


class ToolNotPermitted(PermissionError):
    pass


# ---------------------------------------------------------------- agent result contract


class AgentResult(BaseModel):
    """Structured handoff payload every agent returns (validated)."""

    agent: str
    status: str = Field(pattern="^(success|partial|failed|skipped)$")
    summary: str
    companies_discovered: int = 0
    jobs_discovered: int = 0
    jobs_changed: int = 0
    new_company_ids: list[int] = []
    changed_job_ids: list[int] = []
    metrics: dict[str, Any] = {}
    errors: list[str] = []


# ---------------------------------------------------------------- context


def _short(value: Any, limit: int = 300) -> str:
    s = repr(value)
    return s if len(s) <= limit else s[: limit - 3] + "..."


MAX_TOOL_ROWS_PER_RUN = 300


@dataclass
class AgentContext:
    agent: str
    allowed_tools: list[str]
    workflow_run_id: int | None = None
    agent_run_id: int | None = None
    cfg: dict = field(default_factory=load_config)
    retries: int = 0
    tool_calls: int = 0
    tool_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    llm_cost_usd: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _rows_written: int = 0
    _http: Any = None

    # -- HTTP client is created lazily and shared by the agent's tools
    @property
    def http(self):
        if self._http is None:
            from radar.tools.http import HttpClient

            self._http = HttpClient(self.cfg, on_retry=self._on_retry)
        return self._http

    def _on_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def is_allowed(self, tool_name: str) -> bool:
        return any(fnmatch.fnmatch(tool_name, pat) for pat in self.allowed_tools)

    def call(self, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        spec = TOOL_REGISTRY.get(tool_name)
        if spec is None:
            raise KeyError(f"unknown tool {tool_name}")
        if not self.is_allowed(tool_name):
            raise ToolNotPermitted(f"agent '{self.agent}' may not call '{tool_name}'")
        retries_before = self.retries
        started = utcnow()
        t0 = time.perf_counter()
        status, error, result = "success", None, None
        try:
            result = spec.fn(self, *args, **kwargs)
            return result
        except Exception as exc:  # recorded, then re-raised for the agent to handle
            status, error = "failed", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            ms = int((time.perf_counter() - t0) * 1000)
            with self._lock:
                self.tool_calls += 1
                st = self.tool_stats.setdefault(tool_name, {"calls": 0, "failures": 0, "total_ms": 0})
                st["calls"] += 1
                st["total_ms"] += ms
                if status == "failed":
                    st["failures"] += 1
                write_row = spec.log_calls and self._rows_written < MAX_TOOL_ROWS_PER_RUN
                if write_row:
                    self._rows_written += 1
            if write_row and self.agent_run_id is not None:
                with session_scope() as s:
                    s.add(
                        ToolCall(
                            agent_run_id=self.agent_run_id,
                            tool=tool_name,
                            status=status,
                            args_summary=_short(args or kwargs, 300),
                            result_summary=None if result is None else _summarize_result(result),
                            error=(error or "")[:500] or None,
                            retries=self.retries - retries_before,
                            started_at=started,
                            duration_ms=ms,
                        )
                    )

    def record_llm_usage(self, input_tokens: int, output_tokens: int, cost_usd: float) -> None:
        with self._lock:
            self.llm_input_tokens += input_tokens
            self.llm_output_tokens += output_tokens
            self.llm_cost_usd += cost_usd

    def close(self) -> None:
        if self._http is not None:
            self._http.close()


def _summarize_result(result: Any) -> str:
    if isinstance(result, (list, tuple, set)):
        return f"{type(result).__name__}[{len(result)}]"
    if isinstance(result, dict):
        return _short({k: (f"[{len(v)}]" if isinstance(v, (list, dict)) else v) for k, v in list(result.items())[:8]}, 300)
    if isinstance(result, BaseModel):
        return _short(result.model_dump(exclude_none=True), 300)
    return _short(result, 300)


# ---------------------------------------------------------------- agent execution wrapper


def run_agent(
    agent: str,
    allowed_tools: list[str],
    body: Callable[[AgentContext], AgentResult],
    *,
    workflow_run_id: int | None,
    task: str,
    input_summary: dict | None = None,
) -> AgentResult:
    """Execute an agent body with telemetry. Never raises: failures become status='failed'."""
    with session_scope() as s:
        run = AgentRun(workflow_run_id=workflow_run_id, agent=agent, task=task, input_summary=input_summary or {})
        s.add(run)
        s.flush()
        run_id = run.id
    ctx = AgentContext(agent=agent, allowed_tools=allowed_tools, workflow_run_id=workflow_run_id, agent_run_id=run_id)
    t0 = time.perf_counter()
    try:
        result = body(ctx)
        result = AgentResult.model_validate(result.model_dump())  # contract validation at handoff
    except Exception as exc:
        result = AgentResult(
            agent=agent,
            status="failed",
            summary=f"{agent} failed: {type(exc).__name__}: {exc}"[:300],
            errors=[traceback.format_exc(limit=3)[-1500:]],
        )
    finally:
        ctx.close()
    ms = int((time.perf_counter() - t0) * 1000)
    with session_scope() as s:
        run = s.get(AgentRun, run_id)
        run.status = result.status
        run.summary = result.summary
        run.output_summary = {"metrics": result.metrics, "tool_stats": ctx.tool_stats}
        run.companies_discovered = result.companies_discovered
        run.jobs_discovered = result.jobs_discovered
        run.jobs_changed = result.jobs_changed
        run.tool_calls = ctx.tool_calls
        run.retries = ctx.retries
        run.errors = [e[:1500] for e in result.errors[:20]]
        run.llm_input_tokens = ctx.llm_input_tokens
        run.llm_output_tokens = ctx.llm_output_tokens
        run.llm_cost_usd = round(ctx.llm_cost_usd, 6)
        run.ended_at = utcnow()
        run.duration_ms = ms
    return result
