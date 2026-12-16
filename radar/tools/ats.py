"""Expose every registered ATS connector as agent tools: ats.<name>.fetch_jobs / ats.<name>.probe."""

from __future__ import annotations

from radar.connectors.base import load_all
from radar.runtime import TOOL_REGISTRY, tool
from radar.tools.text import classify_title


def _make_tools(name: str) -> None:
    fetch_name, probe_name = f"ats.{name}.fetch_jobs", f"ats.{name}.probe"
    if fetch_name in TOOL_REGISTRY:
        return

    @tool(fetch_name, category="ats", description=f"List relevant open jobs on a {name} board")
    def _fetch(ctx, board_id: str):
        conn = load_all()[name]
        return conn.fetch_jobs(ctx.http, board_id, lambda t: classify_title(t, ctx.cfg).family is not None)

    @tool(probe_name, category="ats", description=f"Check whether a {name} board exists")
    def _probe(ctx, board_id: str):
        return load_all()[name].probe(ctx.http, board_id)


for _name in load_all():
    _make_tools(_name)
