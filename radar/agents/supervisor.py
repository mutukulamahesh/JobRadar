"""Supervisor / Orchestrator Agent: decides which agents run this cycle and why.

Rule-based by default (cheap, deterministic, testable). Each decision is recorded with a reason,
so the Agent Operations timeline explains *why* an agent ran or was skipped.
"""

from __future__ import annotations

from radar.agents.common import source_due
from radar.runtime import AgentContext, AgentResult

NAME = "supervisor"
PURPOSE = "Plan the cycle: pick due, unpaused agents; fan out discovery in parallel; consolidate results"
ALLOWED_TOOLS = ["kb.agent_controls", "kb.source_state", "kb.count_boards_due", "kb.count_companies_pending_careers",
                 "mail.status"]

DISCOVERY = ["sponsor_discovery", "startup_discovery", "contract_discovery", "email_discovery"]
DOWNSTREAM = ["career_monitoring", "data_verification", "resume_matching", "opportunity_ranking", "application_writing",
              "notification"]
SOURCES_OF = {"sponsor_discovery": ["gov_inbox"], "startup_discovery": ["yc"], "contract_discovery": ["hn_hiring", "email_inbox"],
              "email_discovery": ["gmail", "outlook"]}
MAILBOXES = {"gmail", "outlook"}


def plan(ctx: AgentContext, forced: list[str]) -> tuple[list[str], dict[str, str]]:
    controls = ctx.call("kb.agent_controls")
    srcs = ctx.cfg["sources"]
    chosen, reasons = [], {}
    for agent in DISCOVERY + DOWNSTREAM:
        if controls.get(agent):
            reasons[agent] = "paused"
            continue
        if agent in forced:
            chosen.append(agent)
            reasons[agent] = "manual request"
            continue
        if agent in SOURCES_OF:
            due_any, why_list = False, []
            for key in SOURCES_OF[agent]:
                sc = srcs.get(key, {})
                if not sc.get("enabled", True):
                    why_list.append(f"{key} disabled")
                    continue
                if key in MAILBOXES:  # a mailbox without credentials is never "due": say what is missing instead
                    ms = ctx.call("mail.status", key)
                    if ms["state"] != "ready":
                        why_list.append(f"{key}: {ms['detail']}")
                        continue
                st = ctx.call("kb.source_state", key)
                due, why = source_due(st, int(sc.get("interval_minutes", 60)))
                backlog = int((st.get("cursor") or {}).get("backlog") or 0)
                if key in MAILBOXES and backlog and not st.get("consecutive_failures"):
                    due, why = True, f"{backlog} messages in backlog"  # drain without waiting for the interval
                due_any |= due
                why_list.append(f"{key}: {why}")
            if due_any:
                chosen.append(agent)
            reasons[agent] = "; ".join(why_list)
        elif agent == "career_monitoring":
            boards, pending = ctx.call("kb.count_boards_due"), ctx.call("kb.count_companies_pending_careers")
            new_companies = any(a in chosen for a in ("startup_discovery", "sponsor_discovery", "contract_discovery"))
            if boards or pending or new_companies:
                chosen.append(agent)
            reasons[agent] = f"{boards} boards due, {pending} companies awaiting career discovery"
        else:
            chosen.append(agent)  # cheap downstream agents self-skip when nothing changed
            reasons[agent] = "runs after discovery/monitoring"
    return chosen, reasons


def run(ctx: AgentContext, state: dict) -> AgentResult:
    chosen, reasons = plan(ctx, list(state.get("forced_agents") or []))
    disc = [a for a in chosen if a in DISCOVERY]
    return AgentResult(agent=NAME, status="success",
                       summary=f"plan: {', '.join(chosen) or 'idle'}" + (f" (parallel: {', '.join(disc)})" if disc else ""),
                       metrics={"plan": chosen, "reasons": reasons})
