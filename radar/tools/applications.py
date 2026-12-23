"""Application Center logic (Phase 3): deterministic readiness, recipient safety and duplicate requirements.

Every rule here is deterministic and explainable; nothing is sent by the radar. "Ready to apply" means an
approved draft (or a portal job) that *you* send or submit yourself.

Categories (in the order they are decided):
  interview_scheduled / recruiter_responded / applied    your recorded progress
  blocked_excluded       excluded employer or sender, rejected by you, ineligible, W-2 only, requirement already handled
  needs_manual_review    uncertain QA fit or exclusion, same requirement from another vendor, unsafe recipient,
                         resume choice to confirm
  resume_missing         no active resume fits
  drafts_awaiting_approval   a draft waits for you (also when it asks about C2C or states the H-1B need)
  needs_clarification    C2C not stated (contract) or sponsorship not stated (full-time), no draft yet
  ready_to_apply
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CATEGORIES = {
    "ready_to_apply": "Ready to apply",
    "needs_clarification": "Needs clarification",
    "needs_manual_review": "Needs manual review",
    "resume_missing": "Resume missing",
    "drafts_awaiting_approval": "Drafts awaiting approval",
    "applied": "Applied",
    "recruiter_responded": "Recruiter responded",
    "interview_scheduled": "Interview scheduled",
    "blocked_excluded": "Blocked and excluded",
}
APPLIED = {"applied", "recruiter_contacted"}
RESPONDED = {"recruiter_responded", "screening"}
INTERVIEW = {"interview", "offer"}
CLOSED_BY_YOU = {"rejected", "withdrawn"}
# resume selection outcomes that need you (radar/tools/resumes.py); "missing" -> Resume missing
REVIEW_RECOMMENDATIONS = {"manual": "confirm the resume", "weak_fit": "resume available but weak fit",
                          "ambiguous": "several resumes fit equally: choose one"}
P_NOREPLY = re.compile(r"(no-?reply|do-?not-?reply|notifications?@|alerts?@|mailer-daemon|postmaster|bounce)", re.I)
P_FROM_TERM = re.compile(r"-from:\(?([^\s)]+)\)?", re.I)


@dataclass
class Readiness:
    category: str
    reasons: list[str] = field(default_factory=list)
    channel: str = "email"  # email | portal
    asks: str | None = None  # c2c | sponsorship: the draft asks / states it


# ---------------------------------------------------------------- recipients


def own_addresses(cfg: dict, session=None) -> set[str]:
    """Your mailboxes: configured list + Gmail query '-from:' terms + the connected Gmail address (if known)."""
    out = {a.lower() for a in (cfg.get("application") or {}).get("own_addresses") or [] if a}
    q = ((cfg.get("sources") or {}).get("gmail") or {}).get("query") or ""
    out |= {t.lower() for t in P_FROM_TERM.findall(q) if "@" in t}
    if session is not None:
        from radar.models import SourceState

        st = session.get(SourceState, "gmail_profile")
        if st and (st.cursor or {}).get("email"):
            out.add(st.cursor["email"].lower())
    return out


def recipient(job, cfg: dict, own: set[str], app=None) -> dict:
    """-> {email, name, source, ok, channel, reason, candidates}. Only header addresses are trusted automatically,
    and only when nothing conflicts: a Reply-To on another domain, a job-board relay address, or a different
    contact domain in the email body all need your confirmation (Application Center -> Confirm recipient)."""
    from radar.tools.email_parse import is_relay, registrable

    if job.source != "email":
        return {"email": None, "name": None, "source": "portal", "ok": False, "channel": "portal", "candidates": [],
                "reason": "employer portal: apply on the website (no recruiter email)"}
    meta = job.mail_meta or {}
    blocked = {s.lower() for s in (cfg.get("exclusions") or {}).get("blocked_senders") or []}

    def usable(a: str | None) -> str | None:
        if not a:
            return "no address"
        if a.lower() in own:
            return f"{a} is your own address"
        if P_NOREPLY.search(a):
            return f"{a} is a no-reply / notification address"
        if a.lower() in blocked:
            return f"{a} is a blocked sender"
        return None

    dom = lambda a: registrable(a.split("@", 1)[1]) if a and "@" in a else ""  # noqa: E731
    cands = []
    body = re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", getattr(job, "description_text", None) or "")[:20]
    body = [a.rstrip(".") for a in body if not is_relay(a.split("@", 1)[1])]  # e.g. the recruiter's signature behind a relay
    for a in (meta.get("reply_to"), meta.get("from_email"), job.contact_email, *body):
        if a and usable(a) is None and a.lower() not in {c.lower() for c in cands}:
            cands.append(a)
    cands = cands[:6]
    if app is not None and getattr(app, "recipient_source", None) == "confirmed" and app.recipient_email:
        why = usable(app.recipient_email)
        if why is None:
            return {"email": app.recipient_email, "name": app.recipient_name or meta.get("from_name"), "source": "confirmed",
                    "ok": True, "channel": "email", "candidates": cands, "reason": "recipient confirmed by you"}
    if not meta:
        return {"email": job.contact_email, "name": job.contact_name, "source": "unverified", "ok": False, "channel": "email",
                "candidates": cands, "reason": "email headers not captured yet (run `python -m radar.cli mail-meta-backfill`)"}
    if meta.get("list_id"):
        return {"email": None, "name": None, "source": "list", "ok": False, "channel": "email", "candidates": cands,
                "reason": f"sent through a mailing list ({meta['list_id'][:60]}): a reply would go to the list"}
    sender = meta.get("reply_to") or meta.get("from_email") or ""
    if sender and P_NOREPLY.search(sender) and job.apply_url:  # job alert (LinkedIn, Indeed, ...): not a recruiter
        return {"email": None, "name": None, "source": "alert", "ok": False, "channel": "portal", "candidates": [],
                "reason": "job alert from a no-reply sender: apply through the posting link"}
    for src, addr in (("reply_to", meta.get("reply_to")), ("from_header", meta.get("from_email"))):
        if not addr or usable(addr) is not None:
            continue
        name = meta.get("from_name")
        note = " (Reply-To header)" if src == "reply_to" else ""
        problems = []
        frm = meta.get("from_email")
        if src == "reply_to" and frm and dom(frm) != dom(addr):
            problems.append(f"the Reply-To ({addr}) is on another domain than the sender ({dom(frm)})")
        if is_relay(addr.split("@", 1)[1]):
            problems.append(f"{addr} is a job-board relay address ({dom(addr)})")
        if job.contact_email and usable(job.contact_email) is None and dom(job.contact_email) != dom(addr):
            problems.append(f"the email body names {job.contact_email}")
        if problems:
            return {"email": addr, "name": name, "source": src, "ok": False, "channel": "email", "candidates": cands,
                    "reason": "; ".join(problems) + ": confirm the recipient"}
        return {"email": addr, "name": name, "source": src, "ok": True, "channel": "email", "candidates": cands,
                "reason": f"recruiter address from the email headers{note}"}
    why = usable(sender)
    if job.contact_email and usable(job.contact_email) is None:
        return {"email": job.contact_email, "name": job.contact_name, "source": "body", "ok": False, "channel": "email",
                "candidates": cands, "reason": f"{why}; {job.contact_email} appears only in the email body: confirm it is the recruiter"}
    return {"email": None, "name": None, "source": None, "ok": False, "channel": "email", "candidates": cands,
            "reason": why or "no recruiter address"}


# ---------------------------------------------------------------- duplicate requirements


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9+#]{2,}", (text or "").lower()))


def _title_tokens(title: str) -> frozenset[str]:
    from radar.tools.compose import clean_title
    from radar.tools.scoring import core_title, seniority_of

    return frozenset(core_title(clean_title(title)).split()) | {f"lvl:{x}" for x in seniority_of(title)}


def same_requirement(a, b) -> bool:
    """Same client requirement from two vendors / recruiters: near-identical title (incl. seniority) and largely
    the same description text. Location is not compared: vendors format it differently ("Atlanta, GA (Remote)" / "GA")."""
    ta, tb = _title_tokens(a.title), _title_tokens(b.title)
    if not ta or not tb or len(ta & tb) / len(ta | tb) < 0.75:
        return False
    da, db = _tokens(a.description_text), _tokens(b.description_text)
    return bool(da and db) and len(da & db) / min(len(da), len(db)) >= 0.6


def assign_requirement_keys(session) -> int:
    """Group open jobs that are the same requirement (union-find over similar pairs); key = r<lowest job id>.
    One application per requirement (B-01)."""
    from sqlalchemy import select

    from radar.models import Job

    jobs = sorted(session.scalars(select(Job).where(Job.status == "open", Job.is_primary.is_(True))), key=lambda j: j.id)
    parent = {j.id: j.id for j in jobs}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(jobs):
        for b in jobs[i + 1:]:
            if find(a.id) != find(b.id) and same_requirement(a, b):
                parent[max(find(a.id), find(b.id))] = min(find(a.id), find(b.id))
    changed = 0
    for j in jobs:
        rk = f"r{find(j.id)}"
        if j.requirement_key != rk:
            j.requirement_key = rk
            changed += 1
    return changed


# ---------------------------------------------------------------- readiness


def assess(job, app, draft, cfg: dict, own: set[str], group: list | None = None) -> Readiness:
    """job: Job; app: Application | None; draft: latest OutreachDraft | None; group: other open jobs with the
    same requirement_key as (job, application, latest draft) triples."""
    reasons: list[str] = []
    status = app.status if app else None
    if status in INTERVIEW:
        return Readiness("interview_scheduled", [f"status: {status}"])
    if status in RESPONDED:
        return Readiness("recruiter_responded", [f"status: {status}"])
    if status in APPLIED:
        return Readiness("applied", [f"applied {app.applied_at:%Y-%m-%d}" if app.applied_at else "applied"])
    if status in CLOSED_BY_YOU:
        return Readiness("blocked_excluded", [f"rejected by you: {app.reject_reason or 'no reason given'}"])
    if job.exclusion_status == "excluded":
        return Readiness("blocked_excluded", [f"excluded: {job.exclusion_reason}"])
    if job.eligibility_blocker:
        return Readiness("blocked_excluded", [f"ineligible: {job.eligibility_blocker}"])
    if job.track == "contract" and job.c2c_status == "excluded":
        return Readiness("blocked_excluded", ["C2C not accepted (W-2 only)"])
    for other, oapp, odraft in group or []:
        if oapp and oapp.status in APPLIED | RESPONDED | INTERVIEW:
            return Readiness("blocked_excluded", [f"same requirement already applied for via job #{other.id} "
                                                  f"({other.company_name}): one application per requirement"])
    for other, oapp, odraft in group or []:
        if odraft is not None and odraft.status in ("pending_approval", "approved") and oapp.status not in CLOSED_BY_YOU:
            reasons.append(f"same requirement as job #{other.id} ({other.company_name}), which already has a draft: "
                           "only one application per requirement")
            break
    if group and not reasons:
        best = max([job, *[o for o, _, _ in group]], key=lambda j: (j.score or 0, -j.id))
        if best.id != job.id:
            reasons.append(f"same requirement as job #{best.id} from another vendor ({best.company_name}): "
                           "only one application per requirement")
    if job.exclusion_status == "review":
        reasons.append(f"possible excluded employer: {job.exclusion_reason}")
    if job.qa_class == "uncertain":
        reasons.append("QA fit uncertain: " + "; ".join((job.qa_reasons or [])[:2]))
    rec = recipient(job, cfg, own, app)
    if rec["channel"] == "email" and not rec["ok"]:
        reasons.append(f"recipient: {rec['reason']}")
    if rec["channel"] == "email":
        from radar.tools.compose import title_status

        _, tprob = title_status(job.title or "", (job.mail_meta or {}).get("subject"), getattr(app, "confirmed_title", None))
        if tprob:
            reasons.append(f"title: {tprob}")
    resume_id = (app.resume_id if app and app.resume_id else None) or job.resume_id
    chosen_by_you = bool(app and app.resume_id)
    if not resume_id and job.resume_recommendation == "missing":
        if reasons:
            return Readiness("needs_manual_review", reasons + [f"resume: {job.resume_reason}"], rec["channel"])
        return Readiness("resume_missing", [f"resume: {job.resume_reason}"], rec["channel"])
    if job.resume_recommendation in REVIEW_RECOMMENDATIONS and not chosen_by_you:
        reasons.append(f"{REVIEW_RECOMMENDATIONS[job.resume_recommendation]}: {job.resume_reason}")
    if reasons:
        return Readiness("needs_manual_review", reasons, rec["channel"])
    asks, clar = None, None
    portal = rec["channel"] == "portal"
    if job.track == "contract" and job.c2c_status not in ("confirmed", "conditional") and job.arrangement != "c2c":
        asks = "c2c"
        clar = ("C2C not stated: check the posting or ask the employer before applying" if portal else
                "C2C not stated: the draft asks whether C2C is an option (no resume attached)")
    elif job.track != "contract" and job.sponsorship_status in ("unknown", "conflicting", None):
        asks = "sponsorship"
        clar = ("sponsorship not stated: check the posting or the employer's H-1B history before applying" if portal else
                "sponsorship not stated: the draft says you need an H-1B transfer")
    ok = [f"resume: {job.resume_reason}" if not chosen_by_you else "resume chosen by you"]
    if rec["channel"] == "portal":
        ok.append(rec["reason"])
    else:
        ok.append(f"to {rec['email']} ({rec['reason']})")
    if draft is not None and draft.status == "approved":
        return Readiness("ready_to_apply", ["draft approved: send it yourself"] + ([clar] if clar else []) + ok, rec["channel"], asks)
    if draft is not None and draft.status == "pending_approval":  # your approval is the next step, also for a question
        return Readiness("drafts_awaiting_approval", ([clar] if clar else []) + ok, rec["channel"], asks)
    if clar:
        return Readiness("needs_clarification", [clar] + ok, rec["channel"], asks)
    if rec["channel"] == "portal":
        return Readiness("ready_to_apply", ok, "portal", asks)
    return Readiness("ready_to_apply", ["no draft yet (generated on the next run, or click Generate draft)"] + ok, "email", asks)


def center_rows(cfg: dict) -> list[dict]:
    """Everything the Application Center shows: QA jobs of the active search profile plus every job you track."""
    from sqlalchemy import or_, select

    from radar.db import session_scope
    from radar.models import Application, Job, OutreachDraft, Resume
    from radar.tools.qa_relevance import active_classes

    classes = [c for c in active_classes(cfg) if c != "non_qa"]
    rows = []
    with session_scope() as s:
        own = own_addresses(cfg, s)
        apps = {a.job_id: a for a in s.scalars(select(Application))}
        jobs = list(s.scalars(select(Job).where(
            or_(Job.id.in_(list(apps)), (Job.status == "open") & Job.is_primary.is_(True) & Job.qa_class.in_(classes)))))
        drafts = {}
        for d in s.scalars(select(OutreachDraft).order_by(OutreachDraft.id)):
            drafts[d.application_id] = d
        resumes = {r.id: r for r in s.scalars(select(Resume))}
        by_req: dict[str, list] = {}
        for j in jobs:
            if j.requirement_key and j.status == "open":
                by_req.setdefault(j.requirement_key, []).append(j)
        for j in jobs:
            app = apps.get(j.id)
            draft = drafts.get(app.id) if app else None
            group = [(o, apps.get(o.id), drafts.get(apps[o.id].id) if o.id in apps else None)
                     for o in by_req.get(j.requirement_key or "", []) if o.id != j.id]
            r = assess(j, app, draft, cfg, own, group)
            rid = (app.resume_id if app and app.resume_id else None) or j.resume_id
            rec = recipient(j, cfg, own, app)
            rows.append({
                "job_id": j.id, "category": r.category, "reasons": r.reasons, "channel": rec["channel"], "asks": r.asks,
                "title": j.title, "company": j.company_name, "track": j.track, "score": j.score, "location": j.location,
                "workplace": j.workplace, "c2c": j.c2c_status, "sponsorship": j.sponsorship_status, "qa_class": j.qa_class,
                "resume_id": rid, "resume": (resumes[rid].label or resumes[rid].filename) if rid in resumes else None,
                "resume_score": j.resume_score, "resume_confidence": j.resume_confidence,
                "resume_recommendation": j.resume_recommendation, "recipient": rec.get("email"),
                "app_id": app.id if app else None, "app_status": app.status if app else None,
                "draft_id": draft.id if draft else None, "draft_status": draft.status if draft else None,
                "first_seen": j.first_seen_at, "source": j.source, "requirement_key": j.requirement_key,
            })
    return rows


def presend_check(application_id: int, cfg: dict) -> list[str]:
    """Problems that must stop a send (Phase 3: before you mark it sent; Phase 4: before any automated send)."""
    import hashlib

    from sqlalchemy import select

    from radar.config import DATA_DIR
    from radar.db import session_scope
    from radar.models import Application, Job, OutreachDraft, Resume
    from radar.tools import exclusions

    problems = []
    with session_scope() as s:
        app = s.get(Application, application_id)
        job = s.get(Job, app.job_id)
        if app.status in {"applied"} | INTERVIEW:  # a clarification ("recruiter_contacted") may be followed by the application
            problems.append(f"already applied (status: {app.status})")
        ex = exclusions.check(exclusions.job_dict(job), cfg)
        if ex.status != "none":
            problems.append(f"exclusion: {ex.reason}")
        d = s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == app.id).order_by(OutreachDraft.id.desc())).first()
        if job.source == "email":
            if d is None or d.status != "approved":
                problems.append("the draft is not approved")
            own = own_addresses(cfg, s)
            rec = recipient(job, cfg, own, app)
            to = (d.recipient if d else None) or rec.get("email")
            if not rec["ok"]:
                problems.append(f"recipient: {rec['reason']}")
            if not to:
                problems.append(f"no recipient: {rec['reason']}")
            elif to.lower() in own:
                problems.append(f"recipient {to} is your own address")
            elif to.lower() in {x.lower() for x in (cfg.get("exclusions") or {}).get("blocked_senders") or []}:
                problems.append(f"recipient {to} is blocked")
        rid = (d.resume_id if d is not None and d.resume_id else None) or app.resume_id or job.resume_id
        r = s.get(Resume, rid) if rid else None
        if r is None or r.active is False:
            problems.append("no active resume selected")
        elif r.file_path:
            p = DATA_DIR / r.file_path
            if not p.exists():
                problems.append(f"resume file missing: {r.file_path}")
            elif hashlib.sha256(p.read_bytes()).hexdigest() != r.sha256:
                problems.append("resume file changed since upload")
        if job.requirement_key:
            others = s.scalars(select(Application).join(Job, Job.id == Application.job_id).where(
                Job.requirement_key == job.requirement_key, Application.id != app.id,
                Application.status.in_(sorted(APPLIED | RESPONDED | INTERVIEW)))).all()
            if others:
                problems.append(f"already applied for this requirement (application #{others[0].id})")
    return problems
