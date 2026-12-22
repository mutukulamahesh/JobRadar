"""Knowledge base schema (shared memory for all agents). All timestamps are naive UTC."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}


# ---------------------------------------------------------------- employers
class Company(Base):
    __tablename__ = "company"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), index=True)
    website: Mapped[str | None] = mapped_column(String(500))
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    industry: Mapped[str | None] = mapped_column(String(200))
    hq_location: Mapped[str | None] = mapped_column(String(300))
    hq_state: Mapped[str | None] = mapped_column(String(50))
    team_size: Mapped[int | None] = mapped_column(Integer)
    employee_range_source: Mapped[str | None] = mapped_column(String(50))
    funding_stage: Mapped[str | None] = mapped_column(String(100))
    yc_batch: Mapped[str | None] = mapped_column(String(50))
    description: Mapped[str | None] = mapped_column(Text)
    is_staffing_likely: Mapped[bool] = mapped_column(Boolean, default=False)
    staffing_reason: Mapped[str | None] = mapped_column(String(300))
    watch_status: Mapped[str] = mapped_column(String(20), default="none")  # none | watch | ignore
    sources: Mapped[list] = mapped_column(JSON, default=list)  # ["yc", "lca", "hn", ...]
    discovered_via: Mapped[str] = mapped_column(String(50))
    first_discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # career discovery state
    career_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|found|not_found|error
    career_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    career_priority: Mapped[float] = mapped_column(Float, default=0.0)
    # employer-level sponsorship summary (historical; never a statement about a current job)
    sponsor_status: Mapped[str] = mapped_column(String(30), default="unknown")
    sponsor_summary: Mapped[str | None] = mapped_column(String(500))
    sponsor_link_confidence: Mapped[float | None] = mapped_column(Float)  # how sure we are LCA employer == this company
    perm_history: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)


class CompanyAlias(Base):
    __tablename__ = "company_alias"
    __table_args__ = (UniqueConstraint("normalized", "fein", "state", "source", name="uq_alias"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), index=True)
    alias: Mapped[str] = mapped_column(String(300))
    normalized: Mapped[str] = mapped_column(String(300), index=True)
    fein: Mapped[str | None] = mapped_column(String(20), index=True)
    state: Mapped[str | None] = mapped_column(String(50))
    source: Mapped[str] = mapped_column(String(30))


class MergeCandidate(Base):
    __tablename__ = "merge_candidate"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_a: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    company_b: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"))
    score: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")


class CompanyMergeLog(Base):
    """Audit trail of human identity decisions (merge / keep separate) and what moved (D-12)."""
    __tablename__ = "company_merge_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    decision: Mapped[str] = mapped_column(String(20))  # merge | separate
    keep_id: Mapped[int] = mapped_column(Integer)
    drop_id: Mapped[int | None] = mapped_column(Integer)
    keep_name: Mapped[str] = mapped_column(String(300))
    drop_name: Mapped[str | None] = mapped_column(String(300))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SponsorStat(Base):
    __tablename__ = "sponsor_stat"
    __table_args__ = (UniqueConstraint("company_id", "program", "fiscal_year", name="uq_sponsor_stat"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), index=True)
    program: Mapped[str] = mapped_column(String(20))  # LCA | PERM | USCIS
    fiscal_year: Mapped[int] = mapped_column(Integer)
    filings: Mapped[int] = mapped_column(Integer, default=0)
    certified_or_approved: Mapped[int] = mapped_column(Integer, default=0)
    denied: Mapped[int] = mapped_column(Integer, default=0)
    withdrawn: Mapped[int] = mapped_column(Integer, default=0)
    initial_approvals: Mapped[int | None] = mapped_column(Integer)
    continuing_approvals: Mapped[int | None] = mapped_column(Integer)
    relevant_title_count: Mapped[int] = mapped_column(Integer, default=0)
    median_relevant_wage: Mapped[float | None] = mapped_column(Float)
    max_relevant_wage: Mapped[float | None] = mapped_column(Float)
    worksite_states: Mapped[int | None] = mapped_column(Integer)
    h1b_dependent_share: Mapped[float | None] = mapped_column(Float)
    latest_decision_date: Mapped[str | None] = mapped_column(String(20))
    source_file: Mapped[str] = mapped_column(String(300))  # "gov:<employer key>;..." (see tools/sponsorship.py)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SponsorEvidence(Base):
    __tablename__ = "sponsor_evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), index=True)
    program: Mapped[str] = mapped_column(String(20))
    case_number: Mapped[str] = mapped_column(String(50), unique=True)
    job_title: Mapped[str] = mapped_column(String(300))
    soc_code: Mapped[str | None] = mapped_column(String(20))
    wage_annual: Mapped[float | None] = mapped_column(Float)
    worksite: Mapped[str | None] = mapped_column(String(200))
    decision_date: Mapped[str | None] = mapped_column(String(20))
    case_status: Mapped[str | None] = mapped_column(String(50))
    source_file: Mapped[str] = mapped_column(String(300))


class GovFile(Base):
    __tablename__ = "gov_file"
    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String(500))
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(20))  # LCA | PERM | USCIS
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    rows: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))  # processing | ingested | failed | skipped
    error: Mapped[str | None] = mapped_column(Text)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # import visibility + safe retry
    stage: Mapped[str | None] = mapped_column(String(30))  # detected|converting|validating|aggregating|linking|done
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    retry_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    rows_accepted: Mapped[int | None] = mapped_column(Integer)
    rejected: Mapped[dict] = mapped_column(JSON, default=dict)  # reason -> count
    validation: Mapped[dict] = mapped_column(JSON, default=dict)  # check -> {ok, detail}
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class CompanyEvent(Base):
    __tablename__ = "company_event"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(40))
    date: Mapped[str | None] = mapped_column(String(20))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(40))
    source_url: Mapped[str | None] = mapped_column(String(500))


# ---------------------------------------------------------------- career boards & jobs
class CareerBoard(Base):
    __tablename__ = "career_board"
    __table_args__ = (UniqueConstraint("ats", "board_id", name="uq_board"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), index=True)
    ats: Mapped[str] = mapped_column(String(30))
    board_id: Mapped[str] = mapped_column(String(200))
    careers_url: Mapped[str | None] = mapped_column(String(500))
    discovered_by: Mapped[str] = mapped_column(String(30))  # website_link | slug_probe | manual
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    validation_status: Mapped[str] = mapped_column(String(20), default="auto_ok")  # auto_ok|needs_review|rejected
    validation_note: Mapped[str | None] = mapped_column(String(300))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=30)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_poll_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_job_total: Mapped[int | None] = mapped_column(Integer)
    last_relevant_total: Mapped[int | None] = mapped_column(Integer)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Job(Base):
    __tablename__ = "job"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_job_source_ext"),
        Index("ix_job_track_status_score", "track", "status", "score"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(30))  # greenhouse|lever|ashby|hn|email|manual
    external_id: Mapped[str] = mapped_column(String(200))
    board_id: Mapped[int | None] = mapped_column(ForeignKey("career_board.id", ondelete="SET NULL"), index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id", ondelete="SET NULL"), index=True)
    company_name: Mapped[str] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(400))
    role_family: Mapped[str | None] = mapped_column(String(40))
    role_relevance: Mapped[float] = mapped_column(Float, default=0.0)
    track: Mapped[str] = mapped_column(String(20), default="fulltime")  # fulltime | contract
    arrangement: Mapped[str] = mapped_column(String(30), default="unknown")
    employment_type_raw: Mapped[str | None] = mapped_column(String(100))
    location: Mapped[str | None] = mapped_column(String(400))
    workplace: Mapped[str] = mapped_column(String(20), default="unknown")  # remote|hybrid|onsite|unknown
    is_us: Mapped[bool | None] = mapped_column(Boolean)
    is_dfw: Mapped[bool] = mapped_column(Boolean, default=False)
    salary_min: Mapped[float | None] = mapped_column(Float)
    salary_max: Mapped[float | None] = mapped_column(Float)
    rate_min: Mapped[float | None] = mapped_column(Float)
    rate_max: Mapped[float | None] = mapped_column(Float)
    comp_text: Mapped[str | None] = mapped_column(String(200))
    duration: Mapped[str | None] = mapped_column(String(100))
    duration_months: Mapped[float | None] = mapped_column(Float)
    description_text: Mapped[str | None] = mapped_column(Text)
    skills: Mapped[list] = mapped_column(JSON, default=list)
    apply_url: Mapped[str | None] = mapped_column(String(800))
    source_url: Mapped[str | None] = mapped_column(String(800))
    contact_name: Mapped[str | None] = mapped_column(String(200))
    contact_email: Mapped[str | None] = mapped_column(String(200))
    contact_phone: Mapped[str | None] = mapped_column(String(50))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    posted_at_source: Mapped[str] = mapped_column(String(30), default="unknown")  # ats_field|hn_comment|email_date|unknown
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime)
    missed_polls: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|closed|stale
    content_hash: Mapped[str] = mapped_column(String(64))
    dup_group: Mapped[str | None] = mapped_column(String(64), index=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)  # False for duplicates of another job
    # ambiguous matches (D-16): job ids this listing may duplicate; it stays visible, labelled "possible duplicate"
    dup_candidates: Mapped[list] = mapped_column(JSON, default=list)
    reposted_from_id: Mapped[int | None] = mapped_column(Integer)
    # sponsorship (job level; separate from employer history)
    sponsorship_status: Mapped[str] = mapped_column(String(30), default="unknown")
    sponsorship_flags: Mapped[dict] = mapped_column(JSON, default=dict)
    sponsorship_evidence: Mapped[list] = mapped_column(JSON, default=list)
    # verification
    verification_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|verified|needs_review|stale
    verification_notes: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[float | None] = mapped_column(Float)
    # matching + ranking (current values; history in job_score)
    best_profile: Mapped[str | None] = mapped_column(String(50))
    match_score: Mapped[float | None] = mapped_column(Float)
    score: Mapped[float | None] = mapped_column(Float, index=True)
    score_components: Mapped[dict] = mapped_column(JSON, default=dict)
    score_explanation: Mapped[str | None] = mapped_column(Text)
    eligibility_blocker: Mapped[str | None] = mapped_column(String(100))
    scored_config: Mapped[str | None] = mapped_column(String(32))
    needs_scoring: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    scored_at: Mapped[datetime | None] = mapped_column(DateTime)  # freshness decays: periodic rescoring
    match_basis: Mapped[str | None] = mapped_column(String(20))  # resume | template
    # availability is separate from verification: was the opening itself confirmed, and how?
    # open_confirmed | link_accessible | unknown | closed (D-17); availability_note says why
    availability: Mapped[str] = mapped_column(String(20), default="unknown")
    availability_note: Mapped[str | None] = mapped_column(String(300))
    availability_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    link_http_status: Mapped[int | None] = mapped_column(Integer)
    c2c_status: Mapped[str | None] = mapped_column(String(20))  # confirmed|conditional|excluded|unknown (contract track)
    c2c_evidence: Mapped[list] = mapped_column(JSON, default=list)  # exact text the C2C status is based on (D-19)
    c2c_condition: Mapped[str | None] = mapped_column(String(200))  # e.g. "approved vendors only"
    message_ref: Mapped[str | None] = mapped_column(String(300))  # original email reference (provider:id)
    # Phase 1: QA-focused discovery. qa_class: qa | ai_quality | uncertain | non_qa (feeds hide non_qa by default)
    qa_class: Mapped[str | None] = mapped_column(String(20), index=True)
    qa_reasons: Mapped[list] = mapped_column(JSON, default=list)
    # Employer/recruiter exclusions (config `exclusions`): none | excluded | review, with the matched evidence
    exclusion_status: Mapped[str | None] = mapped_column(String(20), index=True)
    exclusion_reason: Mapped[str | None] = mapped_column(String(300))
    # email headers needed to pick a safe recipient (read-only): from/reply-to/list-id/message-id/thread-id/subject
    mail_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    requirement_key: Mapped[str | None] = mapped_column(String(64), index=True)  # same requirement across vendors
    # Phase 2: resume selection (one of your active resumes, or none -> manual)
    resume_id: Mapped[int | None] = mapped_column(Integer)
    resume_score: Mapped[float | None] = mapped_column(Float)
    resume_confidence: Mapped[str | None] = mapped_column(String(10))  # high | medium | low
    resume_reason: Mapped[str | None] = mapped_column(Text)
    resume_matched: Mapped[list] = mapped_column(JSON, default=list)
    resume_missing: Mapped[list] = mapped_column(JSON, default=list)
    resume_recommendation: Mapped[str | None] = mapped_column(String(20))  # auto | manual | missing


class JobMatch(Base):
    __tablename__ = "job_match"
    __table_args__ = (UniqueConstraint("job_id", "profile", name="uq_job_match"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), index=True)
    profile: Mapped[str] = mapped_column(String(50))
    resume_id: Mapped[int | None] = mapped_column(Integer)
    skill_score: Mapped[float] = mapped_column(Float)
    role_score: Mapped[float] = mapped_column(Float)
    total: Mapped[float] = mapped_column(Float)
    matched_skills: Mapped[list] = mapped_column(JSON, default=list)
    missing_skills: Mapped[list] = mapped_column(JSON, default=list)
    explanation: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(String(40), default="deterministic_v1")
    basis: Mapped[str | None] = mapped_column(String(20))  # resume (uploaded file) | template (config profile)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class JobScore(Base):
    __tablename__ = "job_score"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), index=True)
    track: Mapped[str] = mapped_column(String(20))
    total: Mapped[float] = mapped_column(Float)
    components: Mapped[dict] = mapped_column(JSON)
    explanation: Mapped[str] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(String(32))
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Resume(Base):
    __tablename__ = "resume"
    id: Mapped[int] = mapped_column(primary_key=True)
    profile: Mapped[str] = mapped_column(String(50))
    filename: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    skills: Mapped[list] = mapped_column(JSON, default=list)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Phase 2: several resumes, each for some QA role families; files stay in data/resumes (git-ignored)
    label: Mapped[str | None] = mapped_column(String(100))
    role_families: Mapped[list] = mapped_column(JSON, default=list)  # qa_architect | qa_lead | qa_engineer | sdet | test_automation | ai_qa
    seniority: Mapped[str | None] = mapped_column(String(20))  # architect | lead | senior | mid | junior
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    file_path: Mapped[str | None] = mapped_column(String(500))  # relative to the data directory
    replaced_by: Mapped[int | None] = mapped_column(Integer)
    skills_key: Mapped[str | None] = mapped_column(String(32))  # skill taxonomy the skills were extracted with


# ---------------------------------------------------------------- applications & outreach
class Application(Base):
    __tablename__ = "application"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"), unique=True)  # no duplicates
    status: Mapped[str] = mapped_column(String(30), default="shortlisted")
    profile: Mapped[str | None] = mapped_column(String(50))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_followup_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # Phase 3: Application Center
    mode: Mapped[str | None] = mapped_column(String(20))  # manual | approval (auto is not enabled)
    requirement_key: Mapped[str | None] = mapped_column(String(64), index=True)  # one application per requirement
    resume_id: Mapped[int | None] = mapped_column(Integer)
    recipient_email: Mapped[str | None] = mapped_column(String(200))
    recipient_name: Mapped[str | None] = mapped_column(String(200))
    recipient_source: Mapped[str | None] = mapped_column(String(30))  # reply_to | from_header | body
    subject: Mapped[str | None] = mapped_column(String(400))
    attachment_sha256: Mapped[str | None] = mapped_column(String(64))
    validation: Mapped[dict] = mapped_column(JSON, default=dict)
    reject_reason: Mapped[str | None] = mapped_column(String(300))
    response_note: Mapped[str | None] = mapped_column(Text)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime)
    interview_at: Mapped[datetime | None] = mapped_column(DateTime)
    confirmed_title: Mapped[str | None] = mapped_column(String(300))  # job title you confirmed for the email


class ApplicationEvent(Base):
    __tablename__ = "application_event"
    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"), index=True)
    from_status: Mapped[str | None] = mapped_column(String(30))
    to_status: Mapped[str] = mapped_column(String(30))
    note: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OutreachDraft(Base):
    __tablename__ = "outreach_draft"
    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(30))  # email | linkedin
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending_approval")  # pending_approval|approved|rejected
    thread_id: Mapped[str] = mapped_column(String(100))
    method: Mapped[str] = mapped_column(String(40), default="template_v1")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    subject: Mapped[str | None] = mapped_column(String(400))
    recipient: Mapped[str | None] = mapped_column(String(200))
    resume_id: Mapped[int | None] = mapped_column(Integer)
    checks: Mapped[dict] = mapped_column(JSON, default=dict)  # composer quality/safety checks
    attach_resume: Mapped[bool] = mapped_column(Boolean, default=True)  # False: C2C clarification first


class SendAttempt(Base):
    """Phase 4: one row per send attempt (real or dry run). Claimed *before* the Gmail call, so a crash or an
    unknown result leaves a visible 'claimed' / 'uncertain' row that blocks any repeat until you resolve it.
    idempotency_key is unique: one real send per application and kind (clarification | application)."""
    __tablename__ = "send_attempt"
    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"), index=True)
    draft_id: Mapped[int] = mapped_column(Integer, index=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    requirement_key: Mapped[str | None] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # clarification (no resume) | application (resume attached)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default="claimed")  # claimed|sent|uncertain|failed|dry_run|void
    from_address: Mapped[str | None] = mapped_column(String(200))
    recipient: Mapped[str | None] = mapped_column(String(200), index=True)
    subject: Mapped[str | None] = mapped_column(String(400))
    gmail_thread_id: Mapped[str | None] = mapped_column(String(100))
    in_reply_to: Mapped[str | None] = mapped_column(String(300))
    attachment_name: Mapped[str | None] = mapped_column(String(300))
    attachment_sha256: Mapped[str | None] = mapped_column(String(64))
    marker: Mapped[str] = mapped_column(String(64))  # X-Radar-Attempt header value, used to find the message in Gmail
    gmail_message_id: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)
    checks: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_note: Mapped[str | None] = mapped_column(String(300))


class NotificationLog(Base):
    __tablename__ = "notification_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    dedup_key: Mapped[str] = mapped_column(String(200), unique=True)
    channel: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))  # sent | written | skipped_unconfigured | failed
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- orchestration & observability
class SourceState(Base):
    __tablename__ = "source_state"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))
    cursor: Mapped[dict] = mapped_column(JSON, default=dict)


class AgentControl(Base):
    __tablename__ = "agent_control"
    agent: Mapped[str] = mapped_column(String(50), primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class RunRequest(Base):
    __tablename__ = "run_request"
    id: Mapped[int] = mapped_column(primary_key=True)
    agents: Mapped[list] = mapped_column(JSON, default=list)  # empty = full cycle
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    workflow_run_id: Mapped[int | None] = mapped_column(Integer)


class WorkflowRun(Base):
    __tablename__ = "workflow_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    workflow: Mapped[str] = mapped_column(String(50))
    trigger: Mapped[str] = mapped_column(String(20))
    plan: Mapped[list] = mapped_column(JSON, default=list)
    plan_reasons: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|success|partial|failed
    summary: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class AgentRun(Base):
    __tablename__ = "agent_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    workflow_run_id: Mapped[int | None] = mapped_column(ForeignKey("workflow_run.id", ondelete="CASCADE"), index=True)
    agent: Mapped[str] = mapped_column(String(50), index=True)
    task: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|success|partial|failed|skipped
    input_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    output_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[str | None] = mapped_column(Text)
    companies_discovered: Mapped[int] = mapped_column(Integer, default=0)
    jobs_discovered: Mapped[int] = mapped_column(Integer, default=0)
    jobs_changed: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list] = mapped_column(JSON, default=list)
    llm_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    llm_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    llm_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class ToolCall(Base):
    __tablename__ = "tool_call"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_run_id: Mapped[int | None] = mapped_column(ForeignKey("agent_run.id", ondelete="CASCADE"), index=True)
    tool: Mapped[str] = mapped_column(String(80), index=True)
    status: Mapped[str] = mapped_column(String(20))  # success | failed
    args_summary: Mapped[str | None] = mapped_column(String(500))
    result_summary: Mapped[str | None] = mapped_column(String(500))
    error: Mapped[str | None] = mapped_column(String(500))
    retries: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)


class EvalRun(Base):
    __tablename__ = "eval_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    suite: Mapped[str] = mapped_column(String(50), index=True)
    dataset_version: Mapped[str] = mapped_column(String(32))
    metrics: Mapped[dict] = mapped_column(JSON)
    failures: Mapped[list] = mapped_column(JSON, default=list)
    passed: Mapped[bool] = mapped_column(Boolean)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
