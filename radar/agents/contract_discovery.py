"""Contract Job Discovery Agent: HN 'Who is hiring?' + email/text inbox (alerts, recruiter requirements).

HN posts include both contract and full-time roles; each is classified and routed to its track.
Email alerts from LinkedIn/Dice/Indeed arrive through *your own inbox* (no scraping of those sites).
"""

from __future__ import annotations

from pathlib import Path

from radar.agents.common import is_due
from radar.runtime import AgentContext, AgentResult
from radar.tools.intel import build_job_fields

NAME = "contract_discovery"
PURPOSE = "Discover contract/C2C requirements (HN, email alerts, recruiter emails) and classify arrangements"
ALLOWED_TOOLS = ["hn.*", "email.*", "kb.upsert_company", "kb.upsert_job", "kb.source_state", "kb.update_source_state",
                 "intel.build_job_fields"]
SOURCE_KEYS = ["hn_hiring", "email_inbox"]


def _hn(ctx: AgentContext) -> dict:
    cfg = ctx.cfg
    st = ctx.call("kb.source_state", "hn_hiring")
    processed: dict[str, list[int]] = st["cursor"].get("processed", {})
    threads = ctx.call("hn.find_hiring_threads", cfg["sources"]["hn_hiring"].get("months_back", 2))
    new, changed, relevant, seen_posts, companies, new_ids = 0, [], 0, 0, 0, []
    skipped_kinds: dict[str, int] = {}
    for th in threads:
        done = set(processed.get(str(th["id"]), []))
        posts = ctx.call("hn.fetch_thread", th["id"])
        for post in posts:
            seen_posts += 1
            if post["id"] in done:
                continue
            done.add(post["id"])
            from radar.tools.sources import parse_hn_post

            p = parse_hn_post(post)
            if p["kind"] != "job":
                skipped_kinds[p["kind"]] = skipped_kinds.get(p["kind"], 0) + 1
                continue
            fields = build_job_fields(cfg=cfg, source="hn", external_id=str(post["id"]), title=p["title"],
                                      company_name=p["company"], description=p["description"], location=p["location"],
                                      employment_type=p["employment_type"], workplace_hint=p["workplace_hint"],
                                      apply_url=p["apply_url"] or p["source_url"], source_url=p["source_url"],
                                      posted_at=p["posted_at"], posted_at_source="hn_comment",
                                      free_text_roles=True, hn_visa_tag=p["hn_visa"])
            if not fields["role_family"]:
                continue
            relevant += 1
            if p["website"]:
                res = ctx.call("kb.upsert_company", name=p["company"], source="hn", website=p["website"],
                               fields={"career_priority": 2.0})
                fields["company_id"] = res["company_id"]
                if res["created"]:
                    companies += 1
                    new_ids.append(res["company_id"])
            r = ctx.call("kb.upsert_job", fields)
            if r["change"] == "new":
                new += 1
            if r["change"] != "unchanged":
                changed.append(r["job_id"])
        processed[str(th["id"])] = sorted(done)
    keep = {str(t["id"]) for t in threads}
    ctx.call("kb.update_source_state", "hn_hiring", success=True, cursor={"processed": {k: v for k, v in processed.items() if k in keep}})
    return {"new": new, "changed": changed, "relevant": relevant, "posts": seen_posts, "companies": companies,
            "new_company_ids": new_ids, "skipped_seeker": skipped_kinds.get("seeker", 0), "skipped_closed": skipped_kinds.get("closed", 0)}


def _email(ctx: AgentContext) -> dict:
    st = ctx.call("kb.source_state", "email_inbox")
    processed = st["cursor"].get("hashes", [])
    files = ctx.call("email.scan_inbox", processed)
    new, changed, parsed = 0, [], 0
    for f in files:
        postings = ctx.call("email.parse_file", f["path"])
        for p in postings:
            parsed += 1
            fields = build_job_fields(cfg=ctx.cfg, source="email", external_id=p["external_id"], title=p["title"],
                                      company_name=p.get("company") or "Unknown", description=p["description"],
                                      location=p.get("location"), apply_url=p.get("apply_url"),
                                      source_url=f"file:{Path(f['path']).name}", posted_at=p.get("posted_at"),
                                      posted_at_source="email_date", sender=p.get("sender"))
            r = ctx.call("kb.upsert_job", fields)
            new += r["change"] == "new"
            if r["change"] != "unchanged":
                changed.append(r["job_id"])
        processed.append(f["sha256"])
    ctx.call("kb.update_source_state", "email_inbox", success=True, cursor={"hashes": processed[-5000:]})
    return {"files": len(files), "parsed": parsed, "new": new, "changed": changed}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    forced = set(state.get("forced_agents") or [])
    results, errors = {}, []
    for key, fn in (("hn_hiring", _hn), ("email_inbox", _email)):
        src = ctx.cfg["sources"][key]
        if not src.get("enabled", True):
            continue
        st = ctx.call("kb.source_state", key)
        due, why = is_due(st["last_success_at"], src["interval_minutes"], st["consecutive_failures"])
        if not due and NAME not in forced:
            results[key] = {"skipped": why}
            continue
        try:
            results[key] = fn(ctx)
        except Exception as exc:  # noqa: BLE001 - one source failing must not stop the other
            errors.append(f"{key}: {type(exc).__name__}: {exc}"[:500])
            ctx.call("kb.update_source_state", key, success=False, error=str(exc))
    changed = [i for r in results.values() for i in r.get("changed", [])]
    new = sum(r.get("new", 0) for r in results.values())
    hn = results.get("hn_hiring", {})
    em = results.get("email_inbox", {})
    summary = (f"HN: {hn.get('relevant', 0)} relevant of {hn.get('posts', 0)} posts" if "posts" in hn else f"HN {hn.get('skipped', 'off')}") + \
              "; " + (f"email: {em.get('parsed', 0)} postings from {em.get('files', 0)} files" if "files" in em else f"email {em.get('skipped', 'off')}") + \
              f"; {new} new jobs"
    status = "partial" if errors and results else ("failed" if errors else "success")
    return AgentResult(agent=NAME, status=status, summary=summary, jobs_discovered=new, jobs_changed=len(changed),
                       changed_job_ids=changed, companies_discovered=hn.get("companies", 0),
                       new_company_ids=hn.get("new_company_ids", []),
                       metrics={k: {kk: (len(vv) if isinstance(vv, list) else vv) for kk, vv in v.items()} for k, v in results.items()},
                       errors=errors)
