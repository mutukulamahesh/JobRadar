import ui  # noqa: I001
import json

import altair as alt
import pandas as pd
import streamlit as st

from evals.run import SUITES, run_suites

ui.page("Agent evaluation", "🧪")
st.caption("Component suites run the deterministic tools against hand-crafted golden datasets (evals/datasets, fictional "
           "companies). The operational suite checks real telemetry: workflow completion, tool success, handoff validity and "
           "grounding. A suite passes only if every threshold holds. Golden sets are small regression gates, not a measure of "
           "real-world accuracy.")

c1, c2 = st.columns([1, 3])
chosen = c2.multiselect("Suites", list(SUITES), default=list(SUITES))
if c1.button("▶ Run evaluations", type="primary", disabled=not chosen):
    with st.spinner("Running…"):
        res = run_suites(chosen, store=True)
    st.success(f"{sum(r['passed'] for r in res)}/{len(res)} suites passed")
    st.cache_data.clear()

runs = ui.q("SELECT id, suite, dataset_version, passed, metrics, failures, started_at, duration_ms FROM eval_run ORDER BY id")
if runs.empty:
    st.info("No evaluation runs yet. Click **Run evaluations** or run `python -m evals.run`.")
    st.stop()

runs["metrics"] = runs["metrics"].apply(lambda v: json.loads(v) if isinstance(v, str) else v)
runs["failures"] = runs["failures"].apply(lambda v: json.loads(v) if isinstance(v, str) else (v or []))
runs["started_at"] = pd.to_datetime(runs["started_at"])

HEADLINE = {"sponsorship": "accuracy", "contract_parsing": "field_accuracy", "role_relevance": "family_accuracy",
            "identity": "precision", "dedup": "precision", "location": "field_accuracy", "skills": "micro.f1",
            "ranking": "pairwise_accuracy", "operational": "workflow_completion_rate"}


def pick(m: dict, path: str):
    for k in path.split("."):
        m = m.get(k) if isinstance(m, dict) else None
    return m


runs["headline_metric"] = runs["suite"].map(HEADLINE)
runs["headline"] = [pick(m, HEADLINE.get(s, "")) for m, s in zip(runs["metrics"], runs["suite"])]
latest = runs.sort_values("id").groupby("suite").tail(1).set_index("suite")

# ------------------------------------------------------------------ latest status per suite
st.subheader("Latest result per suite")
tbl = pd.DataFrame({
    "suite": latest.index,
    "result": ["✅ pass" if p else "❌ fail" for p in latest["passed"]],
    "headline metric": latest["headline_metric"],
    "value": latest["headline"],
    "failures": [m.get("failure_count", len(f)) for m, f in zip(latest["metrics"], latest["failures"])],
    "threshold misses": [", ".join(m.get("threshold_misses", [])) for m in latest["metrics"]],
    "dataset version": latest["dataset_version"],
    "ran": [ui.fmt_ago(t) for t in latest["started_at"]],
})
st.dataframe(tbl, hide_index=True, width="stretch")

# ------------------------------------------------------------------ trend (single measure, one axis, 0..1)
st.subheader("Headline metric over time")
trend = runs.dropna(subset=["headline"])[["started_at", "suite", "headline", "passed"]]
if len(trend):
    t = trend.assign(result=trend["passed"].map({True: "pass", False: "fail", 1: "pass", 0: "fail"}))
    # Small multiples (one panel per suite, one hue): 9 suites exceed the 8 validated categorical slots.
    base = alt.Chart().encode(
        x=alt.X("started_at:T", title=None, axis=alt.Axis(format="%m-%d", labelAngle=0, tickCount=4)),
        y=alt.Y("headline:Q", title=None, scale=alt.Scale(domain=[0, 1])),
        tooltip=["suite", alt.Tooltip("headline:Q", format=".3f"), "result", alt.Tooltip("started_at:T", format="%Y-%m-%d %H:%M")])
    layered = alt.layer(
        base.mark_line(color="#257de0", strokeWidth=2),
        base.mark_point(size=64, filled=True, color="#257de0").encode(
            shape=alt.Shape("result:N", scale=alt.Scale(domain=["pass", "fail"], range=["circle", "cross"]),
                            legend=alt.Legend(orient="top", title="result"))),
        data=t,
    ).properties(width=200, height=110).facet(facet=alt.Facet("suite:N", title=None), columns=3)
    st.altair_chart(layered)
    with st.expander("Table view"):
        st.dataframe(t.sort_values("started_at", ascending=False), hide_index=True, width="stretch")

# ------------------------------------------------------------------ drill-down
st.subheader("Drill-down")
suite = st.selectbox("Suite", list(latest.index))
row = latest.loc[suite]
m = row["metrics"]
left, right = st.columns(2)
with left:
    st.markdown("**Metrics**")
    st.json({k: v for k, v in m.items() if k not in ("confusion", "per_class")}, expanded=False)
    if "per_class" in m:
        st.markdown("**Per-class precision / recall / F1**")
        st.dataframe(pd.DataFrame(m["per_class"]).T[["precision", "recall", "f1", "tp", "fp", "fn"]], width="stretch")
with right:
    if "confusion" in m:
        st.markdown("**Confusion matrix** (rows = expected, columns = predicted)")
        st.dataframe(pd.DataFrame(m["confusion"]).T, width="stretch")
    if suite == "operational" and m.get("agents"):
        st.markdown("**Agent success rate (7 days)**")
        ag = pd.DataFrame([{"agent": a, "success rate": v["success_rate"], "p50 ms": v["p50_ms"], **v["status"]}
                           for a, v in m["agents"].items()])
        st.dataframe(ag, hide_index=True, width="stretch")
        if m.get("tools_failing"):
            st.markdown("**Tools with failures**")
            st.json(m["tools_failing"])

st.markdown(f"**False positives / false negatives / other failures** ({len(row['failures'])} shown)")
if row["failures"]:
    st.dataframe(pd.json_normalize(row["failures"]), hide_index=True, width="stretch")
else:
    st.caption("None.")
