"""Email Discovery Agent: job alerts and recruiter requirements from your own mailbox (Gmail, Outlook).

Read-only and incremental (D-13). Per provider:
  1. skip unless the connector is configured, authorized and has explicitly selected labels/folders;
  2. list the ids of every message in scope received since the sync point (newest first);
  3. read up to max_messages_per_run of the not-yet-processed ones, newest first (fresh jobs first), saving a
     progress checkpoint every CHECKPOINT_EVERY messages so an interrupted run loses nothing;
  4. keep only relevant job emails (radar.tools.email_parse.relevance, on the plain-text or the HTML body);
     everything else is dropped: no subject, sender or body is stored for it;
  5. split each relevant email into postings (alert digests, multi-requirement blasts) and store them as jobs
     with message_ref = "<provider>:<message id>" (the original message reference).
The sync point (watermark) advances to the listing time only when nothing listed is left unprocessed. While a
backlog remains, the next run lists again from the same floor, so an older unread message is never skipped,
however many arrive, across restarts and in every selected folder. Times come from the provider (Gmail
internalDate, Graph receivedDateTime), never from the sender-controlled Date header.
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
ALLOWED_TOOLS = ["mail.status", "mail.list_ids", "mail.get_message", "kb.upsert_job", "kb.source_state",
                 "kb.update_source_state", "kb.save_source_cursor"]
SOURCE_KEYS = ["gmail", "outlook"]
CHECKPOINT_EVERY = 25
OVERLAP = timedelta(days=1)


def sync_window(cur: dict, sc: dict, now: datetime) -> datetime:
    """Where the next listing starts: the backlog floor while a backlog remains, else the watermark minus an
    overlap; never older than lookback_days (initial_lookback_days on the very first sync)."""
    if cur.get("floor") and cur.get("backlog"):
        return datetime.fromisoformat(cur["floor"])
    if cur.get("watermark"):
        return max(datetime.fromisoformat(cur["watermark"]) - OVERLAP, now - timedelta(days=int(sc.get("lookback_days", 14))))
    return now - timedelta(days=int(sc.get("initial_lookback_days", sc.get("lookback_days", 7))))


def handle_message(ctx: AgentContext, m: dict, counts: dict) -> None:
    ok, why = relevance(m["subject"], m.get("sender"), m.get("text") or "", m.get("html") or "")
    if not ok:
        counts["irrelevant"] += 1
        counts["by_reason"][why] = counts["by_reason"].get(why, 0) + 1
        return
    counts["relevant"] += 1
    for p in parse_message(subject=m["subject"], sender=m.get("sender"), date=m.get("date"), text=m.get("text") or "",
                           html=m.get("html") or "", ref=m["ref"], reply_to=(m.get("meta") or {}).get("reply_to")):
        counts["postings"] += 1
        fields = build_job_fields(cfg=ctx.cfg, source="email", external_id=p["external_id"], title=p["title"],
                                  company_name=p.get("company") or "Unknown", description=p["description"],
                                  location=p.get("location"), apply_url=p.get("apply_url"),
                                  source_url=m.get("web_url"), posted_at=p.get("posted_at"),
                                  posted_at_source="email_received", sender=p.get("sender"))
        fields["message_ref"] = m["ref"]
        fields["mail_meta"] = m.get("meta") or {}
        r = ctx.call("kb.upsert_job", fields)
        counts["new"] += r["change"] == "new"
        if r["change"] != "unchanged":
            counts["changed"].append(r["job_id"])


def _sync(ctx: AgentContext, provider: str) -> dict:
    sc = ctx.cfg["sources"][provider]
    cur = dict(ctx.call("kb.source_state", provider).get("cursor") or {})
    processed = list(cur.get("processed", []))
    done = set(processed)
    since = sync_window(cur, sc, utcnow())
    listed_at = utcnow()
    listing = ctx.call("mail.list_ids", provider, since.isoformat(), int(sc.get("max_list_ids", 5000)))
    items, truncated = listing["items"], listing["truncated"]
    todo = [i["id"] for i in items if i["id"] not in done]
    batch = todo[:int(sc.get("max_messages_per_run", 200))]
    counts = {"listed": len(items), "messages": 0, "relevant": 0, "irrelevant": 0, "postings": 0, "new": 0,
              "changed": [], "by_reason": {}, "backlog": 0, "truncated": truncated}

    def cursor(backlog: int, finished: bool) -> dict:
        listed = {i["id"] for i in items}
        clear = finished and backlog == 0 and not truncated
        return {"watermark": listed_at.isoformat() if clear else cur.get("watermark"),
                "floor": None if clear else since.isoformat(), "backlog": backlog,
                # ids older than the listing window can never be listed again: forget them
                "processed": [p for p in processed if p in listed][-20000:],
                "last_listed": len(items), "truncated": truncated}

    for n, mid in enumerate(batch, 1):
        m = ctx.call("mail.get_message", provider, mid)
        handle_message(ctx, m, counts)
        processed.append(mid)
        counts["messages"] += 1
        if n % CHECKPOINT_EVERY == 0 and n < len(batch):
            ctx.call("kb.save_source_cursor", provider, cursor(len(todo) - n, finished=False))
    counts["backlog"] = len(todo) - len(batch)
    ctx.call("kb.update_source_state", provider, success=True, cursor=cursor(counts["backlog"], finished=True))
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
        st = ctx.call("kb.source_state", provider)
        due, why = source_due(st, int(sc.get("interval_minutes", 20)))
        if (st.get("cursor") or {}).get("backlog") and not st.get("consecutive_failures"):
            due = True  # drain the backlog without waiting for the interval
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
    parts = [(f"{k}: {v['relevant']} job emails of {v['messages']} read → {v['postings']} postings"
              + (f", {v['backlog']} in backlog" if v["backlog"] else "")) if k in synced else f"{k}: {v['skipped']}"
             for k, v in results.items()]
    status = "partial" if errors and synced else ("failed" if errors else ("success" if synced else "skipped"))
    return AgentResult(agent=NAME, status=status, summary="; ".join(parts) + f"; {new} new jobs", jobs_discovered=new,
                       jobs_changed=len(changed), changed_job_ids=changed,
                       metrics={k: {kk: (len(vv) if isinstance(vv, list) else vv) for kk, vv in v.items()} for k, v in results.items()},
                       errors=errors)
