"""Startup Discovery Agent: finds small/growing companies (YC today; SEC Form D, VC portfolios in M3+)."""

from __future__ import annotations

import re

from radar.runtime import AgentContext, AgentResult
from radar.tools.sources import yc_is_us_relevant

NAME = "startup_discovery"
PURPOSE = "Discover funded startups and growing companies; enrich the employer database"
ALLOWED_TOOLS = ["yc.*", "kb.upsert_company", "kb.update_source_state"]
SOURCE_KEYS = ["yc"]

PRIORITY_TAGS = re.compile(r"\b(ai|artificial intelligence|machine learning|generative|llm|b2b|saas|developer tools|devops|"
                           r"fintech|healthcare|health tech|security|data|analytics|infrastructure|enterprise|testing|qa)\b", re.I)


def run(ctx: AgentContext, state: dict) -> AgentResult:
    try:
        companies = ctx.call("yc.fetch_hiring")
    except Exception as exc:  # noqa: BLE001
        ctx.call("kb.update_source_state", "yc", success=False, error=str(exc))
        raise
    lo, hi = ctx.cfg["tracks"]["fulltime"].get("preferred_company_size", [51, 1000])
    kept, created, new_ids = 0, 0, []
    for c in companies:
        if not c.get("isHiring") or not yc_is_us_relevant(c) or not c.get("website"):
            continue
        kept += 1
        size = c.get("team_size") or 0
        tags = " ".join((c.get("tags") or []) + (c.get("industries") or []))
        priority = 1.0 + (1.0 if lo <= size <= hi else 0.5 if 11 <= size < lo else 0) \
            + (1.0 if PRIORITY_TAGS.search(tags) else 0) + (0.5 if c.get("stage") == "Growth" else 0)
        res = ctx.call("kb.upsert_company", name=c["name"], source="yc", website=c["website"], fields={
            "team_size": size or None, "employee_range_source": "yc" if size else None,
            "industry": c.get("industry"), "funding_stage": f"YC {c.get('stage') or ''}".strip(),
            "yc_batch": c.get("batch"), "description": (c.get("one_liner") or "")[:500],
            "hq_location": (c.get("all_locations") or "")[:300], "career_priority": priority,
        })
        if res["created"]:
            created += 1
            new_ids.append(res["company_id"])
    ctx.call("kb.update_source_state", "yc", success=True)
    return AgentResult(agent=NAME, status="success",
                       summary=f"YC: {len(companies)} hiring companies, {kept} US-relevant, {created} new",
                       companies_discovered=created, new_company_ids=new_ids,
                       metrics={"fetched": len(companies), "us_relevant": kept, "new": created})
