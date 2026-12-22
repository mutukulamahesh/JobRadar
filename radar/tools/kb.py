"""Knowledge-base tools: the only way agents read/write shared memory (radar.db).

Identity resolution is conservative: strong keys (domain, FEIN, name+state) auto-link;
a bare name match across sources links with reduced confidence and is shown as "probable".
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from rapidfuzz import fuzz
from sqlalchemy import and_, func, or_, select

from radar.db import session_scope
from radar.models import (
    AgentControl, CareerBoard, Company, CompanyAlias, Job, MergeCandidate, SourceState, utcnow,
)
from radar.runtime import tool
from radar.tools.text import content_hash, domain_of, normalize_company_name

# ---------------------------------------------------------------- controls & source state


@tool("kb.agent_controls", category="kb", description="Paused/active flags per agent", log_calls=False)
def agent_controls(ctx) -> dict[str, bool]:
    with session_scope() as s:
        return {c.agent: c.paused for c in s.scalars(select(AgentControl))}


@tool("kb.source_state", category="kb", description="Read a source's sync state", log_calls=False)
def get_source_state(ctx, key: str) -> dict:
    with session_scope() as s:
        st = s.get(SourceState, key)
        if st is None:
            return {"key": key, "last_run_at": None, "last_success_at": None, "consecutive_failures": 0, "cursor": {}}
        return {"key": key, "last_run_at": st.last_run_at, "last_success_at": st.last_success_at,
                "consecutive_failures": st.consecutive_failures, "cursor": dict(st.cursor or {}), "last_error": st.last_error}


@tool("kb.save_source_cursor", category="kb", description="Checkpoint a source's sync cursor mid-run", log_calls=False)
def save_source_cursor(ctx, key: str, cursor: dict) -> None:
    """Progress checkpoint: keeps the cursor durable if the run is interrupted; does not count as a success."""
    with session_scope() as s:
        st = s.get(SourceState, key) or SourceState(key=key, cursor={})
        s.add(st)
        st.cursor = cursor


@tool("kb.update_source_state", category="kb", description="Record a source sync outcome", log_calls=False)
def update_source_state(ctx, key: str, *, success: bool, error: str | None = None, cursor: dict | None = None) -> None:
    with session_scope() as s:
        st = s.get(SourceState, key) or SourceState(key=key, cursor={})
        s.add(st)
        st.last_run_at = utcnow()
        if success:
            st.last_success_at = st.last_run_at
            st.consecutive_failures = 0
            st.last_error = None
        else:
            st.consecutive_failures = (st.consecutive_failures or 0) + 1
            st.last_error = (error or "")[:500]
        if cursor is not None:
            st.cursor = cursor


# ---------------------------------------------------------------- companies


def _find_company(s, *, norm: str, domain: str | None, fein: str | None, state: str | None,
                  source: str | None = None) -> tuple[Company | None, float, str]:
    if domain:
        c = s.scalars(select(Company).where(Company.domain == domain)).first()
        if c:
            return c, 1.0, "domain"
    if fein:
        a = s.scalars(select(CompanyAlias).where(CompanyAlias.fein == fein)).first()
        if a:
            return s.get(Company, a.company_id), 1.0, "fein"
    if norm:
        q = select(CompanyAlias).where(CompanyAlias.normalized == norm)
        aliases = list(s.scalars(q))
        if fein and any(a.fein and a.fein != fein for a in aliases):
            return None, 0.0, "different_fein"  # same name, different legal entity
        if state:
            # prefer an alias from the same family (government record vs other sources): it is the stronger link
            aliases.sort(key=lambda a: (a.source in GOV_SOURCES) != (source in GOV_SOURCES))
            for a in aliases:
                if a.state and a.state.upper() == state.upper():
                    return s.get(Company, a.company_id), 0.95, "name+state"
        if aliases:
            return s.get(Company, aliases[0].company_id), 0.7, "name_only"
        c = s.scalars(select(Company).where(Company.normalized_name == norm)).first()
        if c:
            return c, 0.7, "name_only"
    return None, 0.0, "none"


GOV_SOURCES = {"lca", "perm", "uscis"}
# company fields that feed ranking: a change must trigger rescoring of the company's open jobs
RANKING_FIELDS = {"sponsor_status", "sponsor_link_confidence", "perm_history", "team_size", "funding_stage",
                  "is_staffing_likely", "industry", "description"}


def mark_company_jobs_for_rescoring(s, company_ids) -> int:
    ids = [i for i in set(company_ids) if i]
    if not ids:
        return 0
    return s.query(Job).filter(Job.company_id.in_(ids), Job.status == "open").update(
        {Job.needs_scoring: True}, synchronize_session=False)


def _name_only_is_safe(s, company: Company, norm: str, source: str) -> bool:
    """A bare name match may only reuse a record when no sponsorship data is involved and the same source
    already used that exact name (e.g. the same HN employer posting again). Government records and any
    company carrying sponsorship history never link on name alone: a wrong link would show another
    employer's H-1B history as this one's."""
    if source in GOV_SOURCES or (company.sponsor_status or "unknown") != "unknown":
        return False
    return s.scalars(select(CompanyAlias).where(CompanyAlias.company_id == company.id, CompanyAlias.normalized == norm,
                                                CompanyAlias.source == source)).first() is not None


def _name_state_is_safe(s, company: Company, norm: str, state: str | None, source: str) -> bool:
    """Name + state links only (a) the same government employer record across files/years (both sides from
    government data), or (b) what a bare name match could link anyway. Never a government filer to a
    company known from elsewhere: that link needs FEIN, domain, or the user's confirmation."""
    if source in GOV_SOURCES:
        return s.scalars(select(CompanyAlias).where(
            CompanyAlias.company_id == company.id, CompanyAlias.normalized == norm,
            func.upper(CompanyAlias.state) == (state or "").upper(), CompanyAlias.source.in_(GOV_SOURCES))).first() is not None
    return _name_only_is_safe(s, company, norm, source)


@tool("kb.upsert_company", category="kb", description="Create or enrich a company with identity resolution", log_calls=False)
def upsert_company(ctx, *, name: str, source: str, website: str | None = None, fein: str | None = None,
                   state: str | None = None, fields: dict[str, Any] | None = None, alias: str | None = None) -> dict:
    fields = dict(fields or {})
    norm = normalize_company_name(name)
    domain = domain_of(website)
    with session_scope() as s:
        company, conf, how = _find_company(s, norm=norm, domain=domain, fein=fein, state=state, source=source)
        uncertain_match, reason = None, None
        if company is not None and how == "name_only" and not _name_only_is_safe(s, company, norm, source):
            uncertain_match, company, reason = company, None, "same normalized name only"
        elif company is not None and how == "name+state" and not _name_state_is_safe(s, company, norm, state, source):
            # name + state is not proof of the same legal employer (D-12): keep separate, ask the user
            uncertain_match, company, reason = company, None, "same normalized name and state only"
        created = company is None
        if created:
            company = Company(name=name.strip(), normalized_name=norm, website=website, domain=domain,
                              discovered_via=source, sources=[source], career_priority=fields.pop("career_priority", 0.0))
            s.add(company)
            s.flush()
            conf, how = 1.0, "new"
            if uncertain_match is not None:
                how = "new_pending_review"
                s.add(MergeCandidate(company_a=uncertain_match.id, company_b=company.id, score=100.0,
                                     evidence={"a": uncertain_match.name, "b": company.name, "reason": reason,
                                               "a_sources": uncertain_match.sources, "b_source": source,
                                               "b_fein": fein, "b_state": state}))
            else:
                _maybe_merge_candidate(s, company)
        else:
            if source not in (company.sources or []):
                company.sources = list(company.sources or []) + [source]
            if website and not company.website:
                company.website, company.domain = website, domain
            if "career_priority" in fields:
                company.career_priority = max(company.career_priority or 0, fields.pop("career_priority"))
        changed_ranking = False
        for k, v in fields.items():
            if v is not None and hasattr(company, k) and (getattr(company, k) in (None, "", 0) or k in _OVERWRITE):
                if getattr(company, k) != v and k in RANKING_FIELDS:
                    changed_ranking = True
                setattr(company, k, v)
        if changed_ranking and not created:
            mark_company_jobs_for_rescoring(s, [company.id])
        exists = s.scalars(select(CompanyAlias).where(
            CompanyAlias.company_id == company.id, CompanyAlias.normalized == norm,
            CompanyAlias.source == source, CompanyAlias.fein.is_(fein) if fein is None else CompanyAlias.fein == fein)).first()
        if not exists and norm:
            s.add(CompanyAlias(company_id=company.id, alias=alias or name, normalized=norm, fein=fein, state=state, source=source))
        return {"company_id": company.id, "created": created, "match": how, "confidence": conf}


_OVERWRITE = {"team_size", "funding_stage", "is_staffing_likely", "staffing_reason", "sponsor_status",
              "sponsor_summary", "perm_history", "sponsor_link_confidence", "yc_batch"}


def merge_companies(keep_id: int, drop_id: int, *, latest_fy: int | None = None) -> dict:
    """Human-approved merge, in one transaction (D-12): every record of `drop` moves to `keep`.

    Sponsorship statistics of both companies are reconciled (tools/sponsorship.combine_stats): records of
    the same government employer are counted once, different employers are summed, nothing is dropped
    silently. Case-level evidence always moves (case numbers are unique, so it cannot double count). The
    outcome is written to company_merge_log."""
    from radar.models import CareerBoard as CB, CompanyEvent, CompanyMergeLog, SponsorEvidence, SponsorStat
    from radar.tools.sponsorship import combine_stats, source_from_keys, sponsor_status, stat_to_dict

    with session_scope() as s:  # commits only if everything below succeeds; any error rolls back the whole merge
        keep, drop = s.get(Company, keep_id), s.get(Company, drop_id)
        if keep is None or drop is None or keep_id == drop_id:
            return {"ok": False, "reason": "company not found"}
        moved = {}
        for model in (CB, Job, CompanyEvent, SponsorEvidence):
            moved[model.__tablename__] = s.query(model).filter(model.company_id == drop_id).update(
                {model.company_id: keep_id}, synchronize_session=False)
        old = list(s.scalars(select(SponsorStat).where(SponsorStat.company_id.in_([keep_id, drop_id]))))
        rows = [stat_to_dict(st) for st in old]
        combined, report = combine_stats(rows)
        for st in old:
            s.delete(st)
        s.flush()
        for st in combined:
            s.add(SponsorStat(
                company_id=keep_id, program=st["program"], fiscal_year=st.get("fiscal_year") or 0,
                filings=st.get("filings") or 0, certified_or_approved=st.get("certified") or 0, denied=st.get("denied") or 0,
                withdrawn=st.get("withdrawn") or 0, initial_approvals=st.get("initial"), continuing_approvals=st.get("continuing"),
                relevant_title_count=st.get("relevant") or 0, median_relevant_wage=st.get("median"), max_relevant_wage=st.get("max"),
                worksite_states=st.get("worksite_states"), h1b_dependent_share=st.get("dep_share"),
                latest_decision_date=str(st.get("latest") or "")[:20] or None, source_file=source_from_keys(st["keys"])))
        if combined:
            fy = latest_fy or max((st.get("fiscal_year") or 0) for st in combined)
            keep.sponsor_status, keep.sponsor_summary = sponsor_status(combined, fy)
            keep.sponsor_summary = keep.sponsor_summary[:500]
            keep.sponsor_link_confidence = 1.0  # user-confirmed identity
        keep.perm_history = bool(keep.perm_history or drop.perm_history)
        aliases_moved = 0
        for a in s.scalars(select(CompanyAlias).where(CompanyAlias.company_id == drop_id)):
            dup = s.scalars(select(CompanyAlias).where(CompanyAlias.company_id == keep_id, CompanyAlias.normalized == a.normalized,
                                                       CompanyAlias.source == a.source, CompanyAlias.fein.is_(a.fein) if a.fein is None
                                                       else CompanyAlias.fein == a.fein)).first()
            if dup is None:
                a.company_id = keep_id
                aliases_moved += 1
            else:
                s.delete(a)
        keep.sources = sorted(set(keep.sources or []) | set(drop.sources or []))
        for f in ("website", "domain", "team_size", "funding_stage", "hq_state", "hq_location", "industry", "description"):
            if not getattr(keep, f) and getattr(drop, f):
                setattr(keep, f, getattr(drop, f))
        s.query(MergeCandidate).filter(or_(MergeCandidate.company_a == drop_id, MergeCandidate.company_b == drop_id)).delete(
            synchronize_session=False)
        s.add(CompanyMergeLog(decision="merge", keep_id=keep_id, drop_id=drop_id, keep_name=keep.name, drop_name=drop.name,
                              details={"moved": moved, "aliases_moved": aliases_moved, "stats_before": len(rows),
                                       "stats_after": len(combined), **report}))
        s.flush()
        s.delete(drop)
        n = mark_company_jobs_for_rescoring(s, [keep_id])
    return {"ok": True, "jobs_rescored": n, "stats": report, "moved": moved}


def resolve_merge_candidate(candidate_id: int, decision: str) -> dict:
    """decision: 'merge' (b into a) or 'separate'. Both are logged."""
    from radar.models import CompanyMergeLog

    with session_scope() as s:
        mc = s.get(MergeCandidate, candidate_id)
        if mc is None or mc.status != "pending":
            return {"ok": False, "reason": "no pending candidate"}
        a, b = mc.company_a, mc.company_b
        if decision != "merge":
            mc.status = "separate"
            ca, cb = s.get(Company, a), s.get(Company, b)
            s.add(CompanyMergeLog(decision="separate", keep_id=a, drop_id=b, keep_name=ca.name if ca else "?",
                                  drop_name=cb.name if cb else None, details={"evidence": mc.evidence}))
            return {"ok": True}
    return merge_companies(a, b)


def _maybe_merge_candidate(s, company: Company) -> None:
    """Record fuzzy look-alikes for human review; never auto-merge on similarity."""
    if not company.normalized_name or len(company.normalized_name) < 4:
        return
    first = company.normalized_name.split()[0]
    rows = s.scalars(select(Company).where(Company.id != company.id, Company.normalized_name.like(f"{first}%")).limit(25))
    for other in rows:
        score = fuzz.token_sort_ratio(company.normalized_name, other.normalized_name)
        if score >= 92 and other.normalized_name != company.normalized_name:
            s.add(MergeCandidate(company_a=other.id, company_b=company.id, score=score,
                                 evidence={"a": other.name, "b": company.name}))


@tool("kb.companies_needing_careers", category="kb", description="Companies whose career page is unknown, by priority", log_calls=False)
def companies_needing_careers(ctx, limit: int) -> list[dict]:
    retry_before = utcnow() - timedelta(days=14)
    with session_scope() as s:
        q = (select(Company).where(Company.watch_status != "ignore")
             .where(or_(Company.career_status == "pending",
                        and_(Company.career_status.in_(["not_found", "error"]), Company.career_checked_at < retry_before)))
             .order_by(Company.career_priority.desc(), Company.id).limit(limit))
        return [{"id": c.id, "name": c.name, "website": c.website, "domain": c.domain, "sources": c.sources} for c in s.scalars(q)]


@tool("kb.set_career_status", category="kb", description="Record career discovery outcome", log_calls=False)
def set_career_status(ctx, company_id: int, status: str) -> None:
    with session_scope() as s:
        c = s.get(Company, company_id)
        c.career_status, c.career_checked_at = status, utcnow()


# ---------------------------------------------------------------- boards


@tool("kb.upsert_board", category="kb", description="Register a validated ATS board for a company", log_calls=False)
def upsert_board(ctx, *, company_id: int, ats: str, board_id: str, careers_url: str, discovered_by: str,
                 confidence: float, validation_status: str, validation_note: str | None, interval_minutes: int) -> dict:
    with session_scope() as s:
        b = s.scalars(select(CareerBoard).where(CareerBoard.ats == ats, CareerBoard.board_id == board_id)).first()
        if b:
            if b.company_id != company_id and confidence <= b.confidence:
                return {"board_pk": b.id, "created": False, "conflict": True}
            return {"board_pk": b.id, "created": False}
        b = CareerBoard(company_id=company_id, ats=ats, board_id=board_id, careers_url=careers_url,
                        discovered_by=discovered_by, confidence=confidence, validation_status=validation_status,
                        validation_note=validation_note, interval_minutes=interval_minutes, next_poll_at=utcnow())
        s.add(b)
        s.flush()
        return {"board_pk": b.id, "created": True}


@tool("kb.boards_due", category="kb", description="Boards due for polling", log_calls=False)
def boards_due(ctx, limit: int) -> list[dict]:
    with session_scope() as s:
        q = (select(CareerBoard, Company.name).join(Company, Company.id == CareerBoard.company_id)
             .where(_board_due_clause())
             .order_by(CareerBoard.next_poll_at).limit(limit))
        return [{"pk": b.id, "ats": b.ats, "board_id": b.board_id, "company_id": b.company_id, "company_name": n,
                 "interval": b.interval_minutes, "failures": b.consecutive_failures} for b, n in s.execute(q)]


@tool("kb.count_boards_due", category="kb", description="How many boards are due", log_calls=False)
def count_boards_due(ctx) -> int:
    with session_scope() as s:
        return s.scalar(select(func.count(CareerBoard.id)).where(_board_due_clause())) or 0


BOARD_RECHECK_DAYS = 7  # circuit-open (disabled) boards get one half-open trial poll after this long


def _board_due_clause():
    now = utcnow()
    return and_(
        CareerBoard.validation_status != "rejected",
        or_(and_(CareerBoard.enabled.is_(True), CareerBoard.next_poll_at <= now),
            and_(CareerBoard.enabled.is_(False), CareerBoard.last_polled_at < now - timedelta(days=BOARD_RECHECK_DAYS))))


@tool("kb.count_companies_pending_careers", category="kb", description="Companies awaiting career discovery", log_calls=False)
def count_pending_careers(ctx) -> int:
    with session_scope() as s:
        return s.scalar(select(func.count(Company.id)).where(Company.career_status == "pending", Company.watch_status != "ignore")) or 0


@tool("kb.record_board_poll", category="kb", description="Record board poll result and schedule next poll", log_calls=False)
def record_board_poll(ctx, board_pk: int, *, success: bool, total: int | None = None, relevant: int | None = None,
                      error: str | None = None) -> None:
    with session_scope() as s:
        b = s.get(CareerBoard, board_pk)
        now = utcnow()
        b.last_polled_at = now
        if success:
            b.last_success_at, b.consecutive_failures, b.last_error = now, 0, None
            b.enabled = True  # recovered after a half-open trial
            b.last_job_total, b.last_relevant_total = total, relevant
            b.next_poll_at = now + timedelta(minutes=b.interval_minutes)
        else:
            b.consecutive_failures += 1
            b.last_error = (error or "")[:500]
            backoff = min(24 * 60, b.interval_minutes * (2 ** min(b.consecutive_failures, 6)))
            b.next_poll_at = now + timedelta(minutes=backoff)
            if b.consecutive_failures >= 8:
                b.enabled = False  # circuit open; visible in Agent Ops
            if error and "HTTP 404" in error:
                b.enabled = False


# ---------------------------------------------------------------- jobs


@tool("kb.upsert_job", category="kb", description="Insert or update a job; returns change type", log_calls=False)
def upsert_job(ctx, fields: dict) -> dict:
    """fields must include source, external_id, title, company_name. Returns {'job_id', 'change'}.
    change: new | changed | unchanged | reopened."""
    h = content_hash(fields.get("title"), fields.get("location"), fields.get("description_text"),
                     fields.get("comp_text"), fields.get("employment_type_raw"))
    now = utcnow()
    with session_scope() as s:
        job = s.scalars(select(Job).where(Job.source == fields["source"], Job.external_id == fields["external_id"])).first()
        if job is None:
            job = Job(**fields, content_hash=h, first_seen_at=now, last_seen_at=now, last_changed_at=now, needs_scoring=True)
            # repost detection: same company + title closed within 30 days
            if fields.get("company_id"):
                prev = s.scalars(select(Job).where(
                    Job.company_id == fields["company_id"], Job.title == fields["title"], Job.status == "closed",
                    Job.removed_at >= now - timedelta(days=30))).first()
                if prev:
                    job.reposted_from_id = prev.id
            s.add(job)
            s.flush()
            return {"job_id": job.id, "change": "new"}
        change = "unchanged"
        if job.status != "open":
            job.status, job.removed_at, change = "open", None, "reopened"
        job.last_seen_at, job.missed_polls = now, 0
        if fields.get("mail_meta") and job.mail_meta != fields["mail_meta"]:
            job.mail_meta = fields["mail_meta"]  # header facts (recipient safety) even when the content is unchanged
        if job.content_hash != h:
            for k, v in fields.items():
                setattr(job, k, v)
            job.content_hash, job.last_changed_at, job.needs_scoring = h, now, True
            change = "changed" if change == "unchanged" else change
        elif change == "reopened":
            job.needs_scoring = True
        return {"job_id": job.id, "change": change}


@tool("kb.mark_missing_jobs", category="kb", description="Close board jobs missing from 2 consecutive successful polls", log_calls=False)
def mark_missing_jobs(ctx, board_pk: int, seen_external_ids: list[str], source: str) -> int:
    closed = 0
    now = utcnow()
    with session_scope() as s:
        rows = s.scalars(select(Job).where(Job.board_id == board_pk, Job.source == source, Job.status == "open"))
        seen = set(seen_external_ids)
        for job in rows:
            if job.external_id in seen:
                continue
            job.missed_polls += 1
            if job.missed_polls >= 2:
                job.status, job.removed_at, job.needs_scoring = "closed", now, False
                closed += 1
    return closed
