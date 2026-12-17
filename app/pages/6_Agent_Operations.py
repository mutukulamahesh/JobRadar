import ui  # noqa: I001
import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import select

from radar.agents import AGENT_MODULES
from radar.models import AgentControl, RunRequest

ui.page("Agent operations", "🛰️")
st.caption("Telemetry from agent_run / tool_call / workflow_run. Logs hold summaries, counts and evidence only: "
           "no credentials, resume text, email bodies or model reasoning.")

# Status uses the reserved status palette (good / warning / critical) + neutral gray; always paired with a text label.
STATUS_DOMAIN = ["success", "partial", "failed", "skipped", "running"]
STATUS_RANGE = ["#0aac23", "#fbb315", "#dc3c3d", "#9c9c9c", "#257de0"]

# ------------------------------------------------------------------ controls
c1, c2, c3 = st.columns([1, 1, 3])
if c1.button("▶ Run full cycle now", type="primary"):
    with ui.session_scope() as s:
        s.add(RunRequest(agents=[]))
    st.success("Requested. The worker picks it up within ~10s (worker must be running).")
pending = ui.scalar("SELECT count(*) FROM run_request WHERE status IN ('pending','running')")
c2.metric("Queued/running requests", pending)
last_wf = ui.q("SELECT id, status, trigger, started_at, duration_ms, plan_reasons FROM workflow_run ORDER BY id DESC LIMIT 1")
if not last_wf.empty:
    c3.markdown(f"**Last workflow #{last_wf.iloc[0]['id']}**: {last_wf.iloc[0]['status']} · {last_wf.iloc[0]['trigger']} · "
                f"{ui.fmt_ago(last_wf.iloc[0]['started_at'])} · {(last_wf.iloc[0]['duration_ms'] or 0) / 1000:.1f}s")

# ------------------------------------------------------------------ per-agent cards
stats = ui.q("""
  SELECT agent,
    count(*) FILTER (WHERE status='success') AS successes, count(*) FILTER (WHERE status='partial') AS partials,
    count(*) FILTER (WHERE status='failed') AS failures, count(*) FILTER (WHERE status='skipped') AS skips,
    sum(retries) retries, sum(companies_discovered) companies, sum(jobs_discovered) jobs,
    sum(llm_input_tokens + llm_output_tokens) tokens, round(sum(llm_cost_usd), 4) cost_usd
  FROM agent_run WHERE started_at >= datetime('now','-7 day') GROUP BY agent""").set_index("agent")
latest = ui.q("""SELECT a.* FROM agent_run a JOIN (SELECT agent, max(id) mid FROM agent_run GROUP BY agent) m ON a.id = m.mid""").set_index("agent")
reasons = {}
if not last_wf.empty and last_wf.iloc[0]["plan_reasons"]:
    import json

    pr = last_wf.iloc[0]["plan_reasons"]
    reasons = json.loads(pr) if isinstance(pr, str) else pr
with ui.session_scope() as s:
    paused = {c.agent: c.paused for c in s.scalars(select(AgentControl))}

st.subheader("Agents")
for name, mod in AGENT_MODULES.items():
    row = latest.loc[name] if name in latest.index else None
    stt = stats.loc[name] if name in stats.index else None
    with st.container(border=True):
        h1, h2, h3, h4 = st.columns([3, 2, 2, 2])
        status = row["status"] if row is not None else "never run"
        icon = {"success": "✅", "partial": "⚠️", "failed": "❌", "skipped": "⏭️", "running": "🔄"}.get(status, "•")
        h1.markdown(f"**{name}** {'⏸️ PAUSED' if paused.get(name) else ''}\n\n<small>{mod.PURPOSE}</small>", unsafe_allow_html=True)
        h2.markdown(f"{icon} **{status}** · {ui.fmt_ago(row['started_at']) if row is not None else ''}"
                    f"\n\n<small>duration {((row['duration_ms'] or 0) if row is not None else 0) / 1000:.1f}s · tools {row['tool_calls'] if row is not None else 0} · "
                    f"retries {row['retries'] if row is not None else 0}</small>", unsafe_allow_html=True)
        h3.markdown(f"<small>7d: ✅ {int(stt['successes']) if stt is not None else 0} · ⚠️ {int(stt['partials']) if stt is not None else 0} · "
                    f"❌ {int(stt['failures']) if stt is not None else 0}<br>companies {int(stt['companies'] or 0) if stt is not None else 0} · "
                    f"jobs {int(stt['jobs'] or 0) if stt is not None else 0}<br>LLM tokens {int(stt['tokens'] or 0) if stt is not None else 0} · "
                    f"${float(stt['cost_usd'] or 0) if stt is not None else 0:.4f}</small><br><small>next: {reasons.get(name, '-')}</small>",
                    unsafe_allow_html=True)
        b1, b2 = h4.columns(2)
        if name != "supervisor":
            if b1.button("Run now", key=f"run_{name}"):
                with ui.session_scope() as s:
                    s.add(RunRequest(agents=[name]))
                st.toast(f"{name} requested")
            label = "Resume" if paused.get(name) else "Pause"
            if b2.button(label, key=f"pause_{name}"):
                with ui.session_scope() as s:
                    c = s.get(AgentControl, name) or AgentControl(agent=name)
                    c.paused = not paused.get(name, False)
                    s.add(c)
                st.rerun()
        if row is not None:
            with st.expander("Last run: summary, tools, errors"):
                st.markdown(f"**Task:** {row['task']}\n\n**Output:** {row['summary']}")
                out = row["output_summary"]
                out = __import__("json").loads(out) if isinstance(out, str) else (out or {})
                if out.get("tool_stats"):
                    st.dataframe(pd.DataFrame([{"tool": k, **v} for k, v in out["tool_stats"].items()]), hide_index=True, width="stretch")
                if out.get("metrics"):
                    st.json(out["metrics"], expanded=False)
                errs = row["errors"]
                errs = __import__("json").loads(errs) if isinstance(errs, str) else errs
                if errs:
                    st.error("\n\n".join(errs[:5]))

# ------------------------------------------------------------------ workflow timeline
st.subheader("Workflow execution timeline")
wfs = ui.q("SELECT id, trigger, status, started_at, duration_ms, summary FROM workflow_run WHERE status != 'idle' ORDER BY id DESC LIMIT 50")
if wfs.empty:
    st.info("No workflows yet. Start the worker (scripts\\start.bat) or run `python -m radar.cli run-once`.")
else:
    wid = st.selectbox("Workflow run", wfs["id"].tolist(),
                       format_func=lambda i: f"#{i} · {wfs.set_index('id').loc[i, 'status']} · {wfs.set_index('id').loc[i, 'trigger']} · {wfs.set_index('id').loc[i, 'started_at']}")
    runs = ui.q("SELECT id, agent, status, started_at, ended_at, duration_ms, summary, tool_calls, retries FROM agent_run WHERE workflow_run_id = :w ORDER BY started_at", w=int(wid))
    if not runs.empty:
        runs["started_at"] = pd.to_datetime(runs["started_at"])
        runs["ended_at"] = pd.to_datetime(runs["ended_at"]).fillna(pd.Timestamp.now("UTC").tz_localize(None))
        runs["seconds"] = (runs["duration_ms"].fillna(0) / 1000).round(1)
        order = list(dict.fromkeys(runs["agent"]))
        chart = (alt.Chart(runs).mark_bar(cornerRadius=4, height=14)
                 .encode(x=alt.X("started_at:T", title="time (UTC)", axis=alt.Axis(grid=False, format="%H:%M:%S")),
                         x2="ended_at:T",
                         y=alt.Y("agent:N", sort=order, title=None),
                         color=alt.Color("status:N", scale=alt.Scale(domain=STATUS_DOMAIN, range=STATUS_RANGE),
                                         legend=alt.Legend(title="status", orient="top")),
                         tooltip=["agent", "status", alt.Tooltip("seconds:Q", title="duration s"), "tool_calls", "retries", "summary"])
                 .properties(height=max(160, 34 * len(order))))
        st.altair_chart(chart, width="stretch")
        st.caption("Discovery agents start together: that is the LangGraph Send fan-out. Career monitoring starts after all of them finish (deferred join).")
        st.dataframe(runs[["agent", "status", "started_at", "seconds", "tool_calls", "retries", "summary"]], hide_index=True, width="stretch")
        calls = ui.q("""SELECT a.agent, t.tool, t.status, t.duration_ms, t.retries, t.args_summary, t.result_summary, t.error
                        FROM tool_call t JOIN agent_run a ON a.id = t.agent_run_id WHERE a.workflow_run_id = :w ORDER BY t.id LIMIT 500""", w=int(wid))
        with st.expander(f"Tool calls in this workflow ({len(calls)} logged; high-volume KB tools are aggregated per agent)"):
            st.dataframe(calls, hide_index=True, width="stretch")

st.subheader("Source health")
st.dataframe(ui.q("SELECT key, last_run_at, last_success_at, consecutive_failures, last_error FROM source_state"), hide_index=True, width="stretch")
st.dataframe(ui.q("""SELECT ats, count(*) boards, sum(enabled) enabled, sum(consecutive_failures > 0) failing,
                     sum(validation_status='needs_review') needs_review, max(last_polled_at) last_polled
                     FROM career_board GROUP BY ats"""), hide_index=True, width="stretch")
