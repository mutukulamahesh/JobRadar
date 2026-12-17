"""Data Verification Agent: availability, identity, duplicates, staleness, conflicting/missing information.

Availability is separate from data quality (D-05):
  live_ats      the opening was in the employer's ATS feed at its last successful poll (strongest evidence)
  link_live     the application link answered HTTP 200 when checked (it exists; not proof the role is open)
  link_blocked  the site refused an automated check (403/429/999): unknown, never treated as live
  dead          the link returns 404/410 -> the job is closed
  unchecked     not checked yet (or robots.txt disallows checking)
A job is "verified" only with live_ats or link_live availability and no data-quality problems.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, or_, select

from radar.db import session_scope
from radar.models import CareerBoard, Job, utcnow
from radar.rescoring import needs_rescore_clause
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.scoring import is_duplicate
from radar.tools.text import normalize_company_name

NAME = "data_verification"
PURPOSE = "Check availability, company identity and sponsorship statements; dedupe; flag stale or missing data"
ALLOWED_TOOLS = ["verify.*", "intel.reparse_outdated"]

ATS_HOSTS = {"greenhouse": r"greenhouse\.io", "lever": r"lever\.co", "ashby": r"ashbyhq\.com"}
SOURCE_RANK = {"greenhouse": 0, "lever": 0, "ashby": 0, "hn": 1, "email": 2, "manual": 3}
LIVE = {"live_ats", "link_live"}
LINK_RECHECK_HOURS = 24
BLOCKED_STATUSES = {401, 403, 429, 451, 999}


def availability_from_board(job: Job, board: CareerBoard | None) -> str | None:
    """ATS jobs: present in the board's most recent successful poll -> live_ats."""
    if board is None or job.board_id is None or board.last_success_at is None:
        return None
    if job.status == "open" and job.last_seen_at and job.last_seen_at >= board.last_success_at - timedelta(minutes=5):
        return "live_ats"
    return None


def verify_job(job: Job, board: CareerBoard | None, cfg: dict) -> tuple[str, list[str], float]:
    import re

    notes, conf = [], 1.0
    live = availability_from_board(job, board)
    if live:
        job.availability, job.availability_checked_at = live, board.last_success_at
    url = job.apply_url or ""
    if not re.match(r"^https?://", url):
        notes.append("no direct application link")
        conf -= 0.2
    elif job.source in ATS_HOSTS and not re.search(ATS_HOSTS[job.source], url):
        notes.append("apply link is not on the ATS host")
        conf -= 0.1
    if job.availability not in LIVE:
        notes.append({"link_blocked": "availability unknown: the site blocks automated checks",
                      "dead": "application link no longer works"}.get(job.availability, "availability not checked yet"))
    if board is not None and board.validation_status == "needs_review":
        notes.append(f"board identity unconfirmed ({board.validation_note})")
        conf -= 0.25
    if job.sponsorship_status == "conflicting":
        notes.append("conflicting sponsorship statements; read the evidence")
        conf -= 0.1
    if job.is_us is False:
        notes.append("location appears outside the US")
    if not job.location and job.workplace == "unknown":
        notes.append("location missing")
        conf -= 0.05
    if job.track == "contract" and not job.rate_min:
        notes.append("contract rate not stated")
    if job.posted_at is None:
        notes.append("posting date unverified (using first-seen)")
    elif utcnow() - job.posted_at > timedelta(days=60):
        notes.append("posted more than 60 days ago")
        conf -= 0.1
    quality_ok = conf >= 0.75 and not any("unconfirmed" in n or "conflicting" in n for n in notes)
    status = "verified" if quality_ok and job.availability in LIVE else "needs_review"
    return status, notes, round(max(conf, 0.0), 2)


@tool("verify.check_links", category="verify", description="Check application links of non-ATS jobs (polite, robots-aware)")
def check_links(ctx, limit: int = 30) -> dict:
    """GET each link once per LINK_RECHECK_HOURS, no retries, per-host throttled; robots.txt respected."""
    counts = {"checked": 0, "link_live": 0, "link_blocked": 0, "dead": 0, "unchecked": 0}
    cutoff = utcnow() - timedelta(hours=LINK_RECHECK_HOURS)
    with session_scope() as s:
        rows = [(j.id, j.apply_url) for j in s.scalars(
            select(Job).where(Job.status == "open", Job.board_id.is_(None), Job.apply_url.like("http%"),
                              or_(Job.availability_checked_at.is_(None), Job.availability_checked_at < cutoff))
            .order_by(Job.availability_checked_at.is_not(None), Job.first_seen_at.desc()).limit(limit))]
    results = {}
    for jid, url in rows:
        try:
            if not ctx.http.allowed_by_robots(url):
                results[jid] = ("unchecked", None)
                continue
            r = ctx.http.request("GET", url, ok_statuses=tuple(range(200, 600)))  # any answer is an answer: no retries
            code = r.status_code
            state = "link_live" if code < 400 else ("dead" if code in (404, 410) else
                                                     "link_blocked" if code in BLOCKED_STATUSES else "unchecked")
            results[jid] = (state, code)
        except Exception:  # noqa: BLE001 - network trouble is "unchecked", never "dead"
            results[jid] = ("unchecked", None)
    now = utcnow()
    with session_scope() as s:
        for jid, (state, code) in results.items():
            j = s.get(Job, jid)
            j.availability, j.availability_checked_at, j.link_http_status = state, now, code
            counts["checked"] += 1
            counts[state] += 1
            if state == "dead":
                j.status, j.removed_at, j.verification_status = "closed", now, "stale"
                j.verification_notes = list(j.verification_notes or []) + [f"application link returned HTTP {code}; closed"]
            else:
                st, notes, conf = verify_job(j, None, ctx.cfg)
                j.verification_status, j.verification_notes, j.confidence = st, notes, conf
    return counts


def _company_key(j: Job) -> str:
    return normalize_company_name(j.company_name or "")


def _as_dup_input(j: Job) -> dict:
    return {"company": j.company_name, "title": j.title, "location": j.location, "source": j.source,
            "external_id": j.external_id, "board_id": j.board_id, "apply_url": j.apply_url, "description": j.description_text}


def regroup_duplicates(s, company_keys: set[str]) -> dict:
    """Recompute duplicate groups among open jobs of the given companies (union-find on is_duplicate).
    The primary is the best source (ATS > HN > email), live first, then earliest seen; when a primary closes,
    the next open listing is promoted."""
    out = {"duplicates": 0, "promoted": 0}
    if not company_keys:
        return out
    open_jobs = [j for j in s.scalars(select(Job).where(Job.status == "open")) if _company_key(j) in company_keys]
    by_company: dict[str, list[Job]] = {}
    for j in open_jobs:
        by_company.setdefault(_company_key(j), []).append(j)
    for jobs in by_company.values():
        parent = {j.id: j.id for j in jobs}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i, a in enumerate(jobs):
            da = _as_dup_input(a)
            for b in jobs[i + 1:]:
                if find(a.id) != find(b.id) and is_duplicate(da, _as_dup_input(b))[0]:
                    parent[find(b.id)] = find(a.id)
        groups: dict[int, list[Job]] = {}
        for j in jobs:
            groups.setdefault(find(j.id), []).append(j)
        for members in groups.values():
            members.sort(key=lambda m: (SOURCE_RANK.get(m.source, 9), m.availability not in LIVE, m.first_seen_at, m.id))
            gid = f"g{min(m.id for m in members)}" if len(members) > 1 else f"j{members[0].id}"
            for i, m in enumerate(members):
                was = m.is_primary
                m.dup_group, m.is_primary = gid, i == 0
                if was and not m.is_primary:
                    out["duplicates"] += 1
                if m.is_primary and not was:
                    out["promoted"] += 1
                    m.needs_scoring = True  # now visible: make sure it is scored
    return out


@tool("verify.process", category="verify", description="Verify jobs needing scoring; dedupe; staleness sweep", log_calls=True)
def process(ctx, changed_ids: list[int]) -> dict:
    cfg = ctx.cfg
    now = utcnow()
    stale_email = int(cfg["sources"]["email_inbox"].get("stale_after_days", 14))
    counts = {"verified": 0, "needs_review": 0, "duplicates": 0, "promoted": 0, "stale": 0, "to_score": 0}
    with session_scope() as s:
        # staleness sweep for sources we can't re-poll
        for job in s.scalars(select(Job).where(Job.status == "open", Job.source.in_(["hn", "email"]))):
            ref = job.posted_at or job.first_seen_at
            limit = 40 if job.source == "hn" else stale_email
            if now - ref > timedelta(days=limit):
                job.status, job.verification_status = "stale", "stale"
                counts["stale"] += 1
        # new/changed jobs, plus rows whose verification predates the availability rule (e.g. a v0.1.0
        # database): "verified" without live availability, or ATS jobs never availability-checked
        jobs = list(s.scalars(select(Job).where(Job.status == "open", or_(
            Job.needs_scoring.is_(True),
            (Job.verification_status == "verified") & (Job.availability.is_(None) | Job.availability.not_in(LIVE)),
            Job.board_id.is_not(None) & Job.availability_checked_at.is_(None)))))
        boards = {b.id: b for b in s.scalars(select(CareerBoard).where(CareerBoard.id.in_({j.board_id for j in jobs if j.board_id})))}
        for job in jobs:
            status, notes, conf = verify_job(job, boards.get(job.board_id), cfg)
            job.verification_status, job.verification_notes, job.confidence = status, notes, conf
            counts[status] += 1
        # duplicate groups for companies with new/changed jobs, and for groups whose primary is no longer open
        touched = {_company_key(j) for j in jobs}
        for gone in s.scalars(select(Job).where(Job.status != "open", Job.is_primary.is_(True), Job.dup_group.like("g%"))):
            touched.add(_company_key(gone))
            gone.is_primary = False
        s.flush()
        d = regroup_duplicates(s, touched)
        counts["duplicates"], counts["promoted"] = d["duplicates"], d["promoted"]
        s.flush()
        # same predicate the ranking agent uses, so routing never skips jobs ranking would rescore (D-09)
        counts["to_score"] = s.scalar(select(func.count(Job.id)).where(Job.status == "open", needs_rescore_clause(cfg))) or 0
    return counts


def run(ctx: AgentContext, state: dict) -> AgentResult:
    # parser or classification config changed since jobs were stored -> re-derive them first
    rp = ctx.call("intel.reparse_outdated")
    links = ctx.call("verify.check_links", int(ctx.cfg.get("verification", {}).get("link_checks_per_run", 30)))
    c = ctx.call("verify.process", list(state.get("changed_job_ids") or []))
    c["reparsed"], c["reparse_changed"], c["filtered"] = rp["reparsed"], rp["changed"], rp["filtered"]
    c["links"] = links
    extra = f"; re-derived {rp['changed']} of {rp['reparsed']} jobs (parser/config update), {rp['filtered']} no longer relevant" if rp["reparsed"] else ""
    link_note = (f"; links checked {links['checked']} (live {links['link_live']}, blocked {links['link_blocked']}, dead {links['dead']})"
                 if links.get("checked") else "")
    return AgentResult(agent=NAME, status="success",
                       summary=(f"verified {c['verified']}, needs review {c['needs_review']}, duplicates {c['duplicates']}, "
                                f"promoted {c['promoted']}, stale {c['stale']}{link_note}{extra}"),
                       metrics=c)
