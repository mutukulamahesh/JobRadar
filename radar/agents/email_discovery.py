"""Email Discovery Agent: job alerts and recruiter requirements from your own mailbox (Gmail, Outlook).

Read-only and incremental. Per provider:
  1. skip unless the connector is configured and authorized (status says exactly what is missing);
  2. fetch messages since the watermark (minus a 1-day overlap) that are not yet processed;
  3. keep only relevant job emails (radar.tools.email_parse.relevance); everything else is dropped unseen
     by the knowledge base: no subject, sender or body is stored for it;
  4. split each relevant email into postings (alert digests, multi-requirement blasts) and store them as jobs
     with message_ref = "<provider>:<message id>" (the original message reference);
  5. save the watermark and the processed message ids.
Never sends, replies to, labels, moves or deletes mail. The manual drop folder (contract discovery) still works.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from radar.agents.common import source_due
from radar.models import utcnow
from radar.runtime import AgentContext, AgentResult
from radar.tools.email_parse import parse_message, relevance
from radar.tools.intel import build_job_fields

NAME = "email_discovery"
PURPOSE = "Discover contract and full-time jobs from your mailbox (Gmail, Outlook): alerts and recruiter requirements, read-only"
ALLOWED_TOOLS = ["mail.status", "mail.fetch_new", "kb.upsert_job", "kb.source_state", "kb.update_source_state"]
SOURCE_KEYS = ["gmail", "outlook"]


def _sync(ctx: AgentContext, provider: str) -> dict:
    sc = ctx.cfg["sources"][provider]
    st = ctx.call("kb.source_state", provider)
    cur = st.get("cursor") or {}
    processed = list(cur.get("processed", []))
    lookback = timedelta(days=int(sc.get("lookback_days", 14)))
    wm = datetime.fromisoformat(cur["watermark"]) if cur.get("watermark") else None
    since = max(wm - timedelta(days=1), utcnow() - lookback) if wm else utcnow() - lookback
    msgs = ctx.call("mail.fetch_new", provider, since.isoformat(), processed, int(sc.get("max_messages_per_run", 200)))
    counts = {"messages": len(msgs), "relevant": 0, "irrelevant": 0, "postings": 0, "new": 0, "changed": [], "by_reason": {}}
    newest = wm
    for m in msgs:
        processed.append(m["id"])
        if m.get("date") and (newest is None or m["date"] > newest):
            newest = m["date"]
        ok, why = relevance(m["subject"], m.get("sender"), m.get("text") or "", m.get("html") or "")
        if not ok:
            counts["irrelevant"] += 1
            counts["by_reason"][why] = counts["by_reason"].get(why, 0) + 1
            continue
        counts["relevant"] += 1
        for p in parse_message(subject=m["subject"], sender=m.get("sender"), date=m.get("date"), text=m.get("text") or "",
                               html=m.get("html") or "", ref=m["ref"]):
            counts["postings"] += 1
            fields = build_job_fields(cfg=ctx.cfg, source="email", external_id=p["external_id"], title=p["title"],
                                      company_name=p.get("company") or "Unknown", description=p["description"],
                                      location=p.get("location"), apply_url=p.get("apply_url"),
                                      source_url=m.get("web_url"), posted_at=p.get("posted_at"),
                                      posted_at_source="email_date", sender=p.get("sender"))
            fields["message_ref"] = m["ref"]
            r = ctx.call("kb.upsert_job", fields)
            counts["new"] += r["change"] == "new"
            if r["change"] != "unchanged":
                counts["changed"].append(r["job_id"])
    ctx.call("kb.update_source_state", provider, success=True,
             cursor={"watermark": (newest or utcnow()).isoformat(), "processed": processed[-5000:]})
    return counts


def run(ctx: AgentContext, state: dict) -> AgentResult:
    forced = NAME in set(state.get("forced_agents") or [])
    results, errors, notes = {}, [], []
    for provider in SOURCE_KEYS:
        sc = ctx.cfg["sources"].get(provider, {})
        if not sc.get("enabled", False):
            results[provider] = {"skipped": "disabled"}
            continue
        status = ctx.call("mail.status", provider)
        if status["state"] != "ready":
            results[provider] = {"skipped": status["detail"]}
            notes.append(f"{provider}: {status['detail']}")
            continue
        due, why = source_due(ctx.call("kb.source_state", provider), int(sc.get("interval_minutes", 20)))
        if not due and not forced:
            results[provider] = {"skipped": why}
            continue
        try:
            results[provider] = _sync(ctx, provider)
        except Exception as exc:  # noqa: BLE001 - one mailbox failing must not stop the other
            errors.append(f"{provider}: {type(exc).__name__}: {exc}"[:500])
            ctx.call("kb.update_source_state", provider, success=False, error=f"{type(exc).__name__}: {exc}"[:500])
    synced = {k: v for k, v in results.items() if "messages" in v}
    changed = [i for v in synced.values() for i in v["changed"]]
    new = sum(v["new"] for v in synced.values())
    parts = [f"{k}: {v['relevant']} job emails of {v['messages']} → {v['postings']} postings" if k in synced else f"{k}: {v['skipped']}"
             for k, v in results.items()]
    status = "partial" if errors and synced else ("failed" if errors else ("success" if synced else "skipped"))
    return AgentResult(agent=NAME, status=status, summary="; ".join(parts) + f"; {new} new jobs", jobs_discovered=new,
                       jobs_changed=len(changed), changed_job_ids=changed,
                       metrics={k: {kk: (len(vv) if isinstance(vv, list) else vv) for kk, vv in v.items()} for k, v in results.items()},
                       errors=errors)
