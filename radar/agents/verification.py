"""Data Verification Agent: links, identity, duplicates, staleness, conflicting/missing information."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta

from sqlalchemy import func, or_, select

from radar.config import config_hash
from radar.db import session_scope
from radar.models import CareerBoard, Job, utcnow
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.scoring import dedup_key

NAME = "data_verification"
PURPOSE = "Validate links, company identity and sponsorship statements; dedupe; flag stale or missing data"
ALLOWED_TOOLS = ["verify.*", "intel.reparse_outdated"]

ATS_HOSTS = {"greenhouse": r"greenhouse\.io", "lever": r"lever\.co", "ashby": r"ashbyhq\.com"}
SOURCE_RANK = {"greenhouse": 0, "lever": 0, "ashby": 0, "hn": 1, "email": 2, "manual": 3}


def verify_job(job: Job, board: CareerBoard | None, cfg: dict) -> tuple[str, list[str], float]:
    notes, conf = [], 1.0
    url = job.apply_url or ""
    if not re.match(r"^https?://", url):
        notes.append("no direct application link")
        conf -= 0.2
    elif job.source in ATS_HOSTS and not re.search(ATS_HOSTS[job.source], url):
        notes.append("apply link is not on the ATS host")
        conf -= 0.1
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
    status = "verified" if conf >= 0.75 and not any("unconfirmed" in n or "conflicting" in n for n in notes) else "needs_review"
    return status, notes, round(max(conf, 0.0), 2)


@tool("verify.process", category="verify", description="Verify jobs needing scoring; dedupe; staleness sweep", log_calls=True)
def process(ctx, changed_ids: list[int]) -> dict:
    cfg = ctx.cfg
    now = utcnow()
    stale_email = int(cfg["sources"]["email_inbox"].get("stale_after_days", 14))
    counts = {"verified": 0, "needs_review": 0, "duplicates": 0, "stale": 0, "to_score": 0}
    with session_scope() as s:
        # staleness sweep for sources we can't re-poll
        for job in s.scalars(select(Job).where(Job.status == "open", Job.source.in_(["hn", "email"]))):
            ref = job.posted_at or job.first_seen_at
            limit = 40 if job.source == "hn" else stale_email
            if now - ref > timedelta(days=limit):
                job.status, job.verification_status = "stale", "stale"
                counts["stale"] += 1
        q = select(Job).where(Job.needs_scoring.is_(True), Job.status == "open")
        jobs = list(s.scalars(q))
        boards = {b.id: b for b in s.scalars(select(CareerBoard).where(CareerBoard.id.in_({j.board_id for j in jobs if j.board_id})))}
        for job in jobs:
            status, notes, conf = verify_job(job, boards.get(job.board_id), cfg)
            job.verification_status, job.verification_notes, job.confidence = status, notes, conf
            counts[status] += 1
            key = hashlib.sha1(dedup_key(job.company_name, job.title, job.location).encode()).hexdigest()[:16]
            job.dup_group = key
        s.flush()
        # duplicate groups: keep the best source as primary (ATS > HN > email), earliest first
        groups = {j.dup_group for j in jobs}
        for g in groups:
            members = list(s.scalars(select(Job).where(Job.dup_group == g, Job.status == "open")))
            if len(members) < 2:
                for m in members:
                    m.is_primary = True
                continue
            members.sort(key=lambda m: (SOURCE_RANK.get(m.source, 9), m.first_seen_at))
            for i, m in enumerate(members):
                was = m.is_primary
                m.is_primary = i == 0
                if not m.is_primary and was:
                    counts["duplicates"] += 1
        h = config_hash(cfg, "ranking", "tracks", "search", "profiles")
        counts["to_score"] = s.scalar(select(func.count(Job.id)).where(Job.status == "open", or_(
            Job.needs_scoring.is_(True), Job.scored_config.is_(None), Job.scored_config != h))) or 0
    return counts


def run(ctx: AgentContext, state: dict) -> AgentResult:
    # parser or classification config changed since jobs were stored -> re-derive them first
    rp = ctx.call("intel.reparse_outdated")
    c = ctx.call("verify.process", list(state.get("changed_job_ids") or []))
    c["reparsed"], c["reparse_changed"], c["filtered"] = rp["reparsed"], rp["changed"], rp["filtered"]
    extra = f"; re-derived {rp['changed']} of {rp['reparsed']} jobs (parser/config update), {rp['filtered']} no longer relevant" if rp["reparsed"] else ""
    return AgentResult(agent=NAME, status="success",
                       summary=f"verified {c['verified']}, needs review {c['needs_review']}, duplicates {c['duplicates']}, stale {c['stale']}{extra}",
                       metrics=c)
