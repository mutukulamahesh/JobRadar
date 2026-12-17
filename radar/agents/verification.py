"""Data Verification Agent: availability, identity, duplicates, staleness, conflicting/missing information.

Availability (D-05, D-17) is separate from data quality. HTTP 200 alone never means "open":
  open_confirmed   the opening is in the employer's ATS feed and that poll is recent, or the job page itself
                   shows the job (its title plus an apply action, or schema.org JobPosting still valid)
  link_accessible  the page loads, but nothing on it confirms the opening is still open
  unknown          not checked, blocked by the site / robots.txt, stale ATS evidence, network trouble, no
                   application link, or a link we refuse to fetch (unsafe destination)
  closed           404/410, an explicit "no longer accepting applications / position filled / expired" message,
                   a JobPosting whose validThrough has passed, or a redirect from the job to a generic careers page
A job is "verified" only with open_confirmed availability and no data-quality problems.

Link checks (D-18): only validated application URLs (radar.tools.urls.is_application_url) are fetched, never
unsubscribe/tracking/sign-in links; every request and every redirect hop must resolve to a public address;
robots.txt is respected; at most once per LINK_RECHECK_HOURS per job; no retries on HTTP answers.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select

from radar.db import session_scope
from radar.models import CareerBoard, Job, utcnow
from radar.rescoring import needs_rescore_clause
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.scoring import core_title, duplicate_verdict
from radar.tools.text import html_to_text, normalize_company_name
from radar.tools.urls import UnsafeURL, is_application_url, job_identity, robots_allowed, safe_get, unsafe_reason

NAME = "data_verification"
PURPOSE = "Check availability, company identity and sponsorship statements; dedupe; flag stale or missing data"
ALLOWED_TOOLS = ["verify.*", "intel.reparse_outdated"]

ATS_HOSTS = {"greenhouse": r"greenhouse\.io", "lever": r"lever\.co", "ashby": r"ashbyhq\.com"}
SOURCE_RANK = {"greenhouse": 0, "lever": 0, "ashby": 0, "hn": 1, "email": 2, "manual": 3}
LINK_RECHECK_HOURS = 24
BLOCKED_STATUSES = {401, 403, 429, 451, 999}
MAX_PAGE_CHARS = 400_000

CLOSED_TEXT = re.compile(
    r"no longer (?:accepting (?:applications|applicants|candidates)|available|open|active|posted|listed)|"
    r"(?:this |the )?(?:position|job|role|posting|opening|requisition|vacancy) (?:has been|is|was|is now) "
    r"(?:filled|closed|expired|removed|archived|deactivated|cancel+ed)|"
    r"(?:this |the )?job (?:posting |listing |ad )?(?:has )?expired|"
    r"applications? (?:are|is|have been) (?:now )?closed|"
    r"the job you(?:'re| are) looking for (?:is no longer|was not found|could not be found|does(?:n't| not) exist)|"
    r"job (?:not found|no longer exists)|position (?:not found|no longer exists)|"
    r"we(?:'re| are) no longer (?:hiring|recruiting) for this", re.I)
APPLY = re.compile(r"\bapply\b|\bsubmit (?:your )?application\b|\binterested\?|\bapplication form\b", re.I)
JOB_TOKEN = re.compile(r"\d{4,}|[0-9a-f]{8}-[0-9a-f]{4}|(?:^|[?&])(?:jk|gh_jid|jobid|job_id|id|req\w*)=", re.I)
# pages that are where a job was MENTIONED, not where it is posted: they can never confirm (or close) an opening
DISCUSSION_HOSTS = re.compile(r"(?:^|\.)(?:news\.ycombinator\.com|reddit\.com|groups\.google\.com)$", re.I)
GENERIC_PATH = re.compile(r"^/?(?:careers?|jobs?|search|openings|positions|join(?:-us)?|work-with-us|en(?:-us)?)?/?$", re.I)


# ---------------------------------------------------------------- availability


def availability_from_board(job: Job, board: CareerBoard | None, max_age_hours: float = 24) -> tuple[str, str] | None:
    """ATS jobs: (state, note) from the board feed, or None when the job has no board."""
    if board is None or job.board_id is None:
        return None
    if board.last_success_at is None:
        return "unknown", "ATS board never polled successfully"
    age = utcnow() - board.last_success_at
    if age > timedelta(hours=max_age_hours):
        return "unknown", f"ATS evidence is stale (last successful poll {age.total_seconds() / 3600:.0f} h ago)"
    if job.status == "open" and job.last_seen_at and job.last_seen_at >= board.last_success_at - timedelta(minutes=5):
        return "open_confirmed", "in the employer's ATS feed at the latest poll"
    return "unknown", "not in the latest ATS poll"


def _json_ld_postings(html: str) -> list[dict]:
    out = []
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html or "", re.I | re.S):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        out += [i for i in items if isinstance(i, dict) and "JobPosting" in str(i.get("@type"))]
    return out


def _parse_date(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo is None else d.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _looks_generic(final_url: str, original_url: str) -> bool:
    """A redirect from a specific job URL to a careers home / search / board root."""

    if job_identity(final_url) == job_identity(original_url):
        return False
    o, f = urlsplit(original_url), urlsplit(final_url)
    had_id = bool(JOB_TOKEN.search(o.path + "?" + o.query))
    has_id = bool(JOB_TOKEN.search(f.path + "?" + f.query.replace("error=true", "")))
    return had_id and (not has_id or "error=true" in f.query.lower() or bool(GENERIC_PATH.match(f.path)))


def assess_page(status: int, html: str, *, title: str, original_url: str, final_url: str) -> tuple[str, str]:
    """(availability, note) from one page fetch. Pure function: unit-tested with recorded pages."""
    if status in (404, 410):
        return "closed", f"application link returned HTTP {status}"
    if status in BLOCKED_STATUSES:
        return "unknown", f"site blocks automated checks (HTTP {status})"
    if status >= 400:
        return "unknown", f"HTTP {status}"
    if final_url != original_url and _looks_generic(final_url, original_url):
        return "closed", "the job link now redirects to a generic careers page"
    if DISCUSSION_HOSTS.search(urlsplit(final_url).netloc or ""):
        # the post itself (e.g. an HN "Who is hiring" comment): it staying up says nothing about the opening, and
        # replies on the same page ("is this still open?", "we filled ours") must not decide it either way
        return "link_accessible", "the original post is still up; it does not confirm the opening (no employer link)"
    html = (html or "")[:MAX_PAGE_CHARS]
    now = utcnow()
    for p in _json_ld_postings(html):
        vt = _parse_date(p.get("validThrough")) if p.get("validThrough") else None
        if vt and vt < now:
            return "closed", f"posting expired (validThrough {vt:%Y-%m-%d})"
    text = html_to_text(html)[:20000]
    m = CLOSED_TEXT.search(text)
    if m:
        return "closed", f'page says: "{m.group(0)[:80]}"'
    tokens = [t for t in core_title(title).split() if len(t) > 1]
    low = text.lower()
    title_on_page = bool(tokens) and all(t in low for t in tokens)
    if title_on_page and APPLY.search(text):
        return "open_confirmed", "job page shows the title and an apply action"
    for p in _json_ld_postings(html):
        if core_title(str(p.get("title", ""))) == core_title(title):
            return "open_confirmed", "job page has a current JobPosting record"
    return "link_accessible", "page loads, but it does not confirm the opening is still open"


def verify_job(job: Job, board: CareerBoard | None, cfg: dict) -> tuple[str, list[str], float]:
    notes, conf = [], 1.0
    max_age = float((cfg.get("verification") or {}).get("ats_max_age_hours", 24))
    fb = availability_from_board(job, board, max_age)
    if fb:
        job.availability, job.availability_note = fb
        job.availability_checked_at = board.last_success_at if board else utcnow()
    url = job.apply_url or ""
    if not re.match(r"^https?://", url):
        notes.append("no direct application link" + (" (reply to the recruiter)" if job.source == "email" else ""))
        conf -= 0.2
    elif job.source in ATS_HOSTS and not re.search(ATS_HOSTS[job.source], url):
        notes.append("apply link is not on the ATS host")
        conf -= 0.1
    if job.availability != "open_confirmed":
        notes.append(f"availability {job.availability or 'unknown'}: {job.availability_note or 'not checked yet'}")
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
    if job.dup_candidates:
        notes.append("possible duplicate of job " + ", ".join(f"#{i}" for i in job.dup_candidates))
    if job.posted_at is None:
        notes.append("posting date unverified (using first-seen)")
    elif utcnow() - job.posted_at > timedelta(days=60):
        notes.append("posted more than 60 days ago")
        conf -= 0.1
    quality_ok = conf >= 0.75 and not any("unconfirmed" in n or "conflicting" in n for n in notes)
    status = "verified" if quality_ok and job.availability == "open_confirmed" else "needs_review"
    return status, notes, round(max(conf, 0.0), 2)


@tool("verify.check_links", category="verify", description="Check application links of non-ATS jobs (validated, robots-aware)")
def check_links(ctx, limit: int = 30, resolver=None) -> dict:
    """resolver: URL safety check (tests inject one that needs no DNS); default radar.tools.urls.unsafe_reason."""
    resolver = resolver or unsafe_reason
    counts = {"checked": 0, "open_confirmed": 0, "link_accessible": 0, "unknown": 0, "closed": 0, "not_fetched": 0}
    cutoff = utcnow() - timedelta(hours=LINK_RECHECK_HOURS)
    with session_scope() as s:
        rows = [(j.id, j.apply_url, j.title) for j in s.scalars(
            select(Job).where(Job.status == "open", Job.board_id.is_(None), Job.apply_url.like("http%"),
                              or_(Job.availability_checked_at.is_(None), Job.availability_checked_at < cutoff))
            .order_by(Job.availability_checked_at.is_not(None), Job.first_seen_at.desc()).limit(limit))]
    results = {}
    for jid, url, title in rows:
        if not is_application_url(url):
            results[jid] = ("unknown", "the link is not an application link; not fetched", None)
            counts["not_fetched"] += 1
            continue
        try:
            if not robots_allowed(ctx.http, url, resolver=resolver):
                results[jid] = ("unknown", "robots.txt disallows checking this page", None)
                continue
            r, final, _hops = safe_get(ctx.http, url, resolver=resolver)
            text = r.text if "html" in (r.headers.get("content-type") or "html") else ""
            state, note = assess_page(r.status_code, text, title=title, original_url=url, final_url=final)
            results[jid] = (state, note, r.status_code)
        except UnsafeURL as exc:
            results[jid] = ("unknown", f"not checked: unsafe destination ({exc})"[:300], None)
            counts["not_fetched"] += 1
        except Exception as exc:  # noqa: BLE001 - network trouble is "unknown", never "closed"
            results[jid] = ("unknown", f"check failed ({type(exc).__name__})", None)
    now = utcnow()
    with session_scope() as s:
        for jid, (state, note, code) in results.items():
            j = s.get(Job, jid)
            j.availability, j.availability_note, j.availability_checked_at, j.link_http_status = state, note, now, code
            counts["checked"] += 1
            counts[state] += 1
            if state == "closed":
                j.status, j.removed_at, j.verification_status = "closed", now, "stale"
                j.verification_notes = list(j.verification_notes or []) + [f"closed: {note}"]
            else:
                st, notes, conf = verify_job(j, None, ctx.cfg)
                j.verification_status, j.verification_notes, j.confidence = st, notes, conf
    return counts


# ---------------------------------------------------------------- duplicates (D-03, D-16)


def _company_key(j: Job) -> str:
    return normalize_company_name(j.company_name or "")


def _as_dup_input(j: Job) -> dict:
    return {"company": j.company_name, "title": j.title, "location": j.location, "source": j.source,
            "external_id": j.external_id, "board_id": j.board_id, "apply_url": j.apply_url, "description": j.description_text}


def group_listings(jobs: list, inputs: dict[int, dict]) -> tuple[dict[int, int], dict[int, set[int]]]:
    """Constrained grouping. -> (root of every job id, ambiguous job id -> candidate roots).

    1. 'same' pairs are merged, unless the two groups would then contain a 'distinct' pair (two openings)
       anywhere, so a weak third listing can never chain two requisitions together.
    2. a listing that only 'possibly' matches is merged when all its candidate groups are compatible with
       each other and with it; if two candidates are distinct openings it is ambiguous: kept visible and
       labelled as a possible duplicate of each."""
    ids = [j.id for j in jobs]
    verdict = {}
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            v = duplicate_verdict(inputs[a], inputs[b])[0]
            verdict[(a, b)] = verdict[(b, a)] = v
    parent = {i: i for i in ids}
    members = {i: {i} for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def conflict(r1, r2):
        return any(verdict.get((x, y)) == "distinct" for x in members[r1] for y in members[r2])

    def union(r1, r2):
        if r1 == r2:
            return
        parent[r2] = r1
        members[r1] |= members.pop(r2)

    for (a, b), v in sorted(verdict.items()):
        if a < b and v == "same":
            ra, rb = find(a), find(b)
            if ra != rb and not conflict(ra, rb):
                union(ra, rb)
    # ambiguity is decided on the groups formed by strong matches only, so the result does not depend on
    # which listing is looked at first (an ATS opening must not "absorb" an email another opening also fits)
    ambiguous: dict[int, set[int]] = {}
    for x in ids:
        cands = {find(y) for y in ids if verdict.get((x, y)) == "possible"} - {find(x)}
        roots = list(cands) + [find(x)]
        if cands and any(conflict(r1, r2) for i, r1 in enumerate(roots) for r2 in roots[i + 1:]):
            ambiguous[x] = cands
    tainted = lambda r: any(m in ambiguous for m in members[r])  # noqa: E731
    for x in ids:
        if x in ambiguous:
            continue
        for y in ids:
            if verdict.get((x, y)) != "possible" or y in ambiguous:
                continue
            rx, ry = find(x), find(y)
            if rx != ry and not tainted(rx) and not tainted(ry) and not conflict(rx, ry):
                union(rx, ry)
    return {i: find(i) for i in ids}, {x: {find(r) for r in c} for x, c in ambiguous.items()}


def regroup_duplicates(s, company_keys: set[str]) -> dict:
    """Recompute duplicate groups among open jobs of the given companies. The primary is the best source
    (ATS > HN > email), confirmed open first, then earliest seen; when a primary closes, the next open listing
    is promoted."""
    out = {"duplicates": 0, "promoted": 0, "possible_duplicates": 0}
    if not company_keys:
        return out
    open_jobs = [j for j in s.scalars(select(Job).where(Job.status == "open")) if _company_key(j) in company_keys]
    by_company: dict[str, list[Job]] = {}
    for j in open_jobs:
        by_company.setdefault(_company_key(j), []).append(j)
    for jobs in by_company.values():
        jobs.sort(key=lambda j: j.id)
        roots, ambiguous = group_listings(jobs, {j.id: _as_dup_input(j) for j in jobs})
        groups: dict[int, list[Job]] = {}
        for j in jobs:
            groups.setdefault(roots[j.id], []).append(j)
        primary_of = {}
        for root, mem in groups.items():
            mem.sort(key=lambda m: (SOURCE_RANK.get(m.source, 9), m.availability != "open_confirmed", m.first_seen_at, m.id))
            primary_of[root] = mem[0].id
            gid = f"g{min(m.id for m in mem)}" if len(mem) > 1 else f"j{mem[0].id}"
            for i, m in enumerate(mem):
                was = m.is_primary
                m.dup_group, m.is_primary = gid, i == 0
                if was and not m.is_primary:
                    out["duplicates"] += 1
                if m.is_primary and not was:
                    out["promoted"] += 1
                    m.needs_scoring = True  # now visible: make sure it is scored
        for j in jobs:
            cands = sorted(primary_of[r] for r in ambiguous.get(j.id, set()))
            if cands != list(j.dup_candidates or []):
                j.dup_candidates = cands
            out["possible_duplicates"] += bool(cands)
    return out


@tool("verify.process", category="verify", description="Verify jobs needing scoring; dedupe; staleness sweep", log_calls=True)
def process(ctx, changed_ids: list[int]) -> dict:
    cfg = ctx.cfg
    now = utcnow()
    stale_email = int(cfg["sources"]["email_inbox"].get("stale_after_days", 14))
    counts = {"verified": 0, "needs_review": 0, "rechecked": 0, "duplicates": 0, "promoted": 0, "possible_duplicates": 0,
              "stale": 0, "to_score": 0}
    with session_scope() as s:
        # staleness sweep for sources we can't re-poll
        for job in s.scalars(select(Job).where(Job.status == "open", Job.source.in_(["hn", "email"]))):
            ref = job.posted_at or job.first_seen_at
            limit = 40 if job.source == "hn" else stale_email
            if now - ref > timedelta(days=limit):
                job.status, job.verification_status = "stale", "stale"
                counts["stale"] += 1
        # new/changed jobs; ATS jobs (their availability depends on how recent the feed is); and rows whose
        # "verified" predates the availability rule (e.g. a v0.1.0 database)
        jobs = list(s.scalars(select(Job).where(Job.status == "open", or_(
            Job.needs_scoring.is_(True), Job.board_id.is_not(None),
            (Job.verification_status == "verified") & (Job.availability.is_(None) | (Job.availability != "open_confirmed"))))))
        boards = {b.id: b for b in s.scalars(select(CareerBoard).where(CareerBoard.id.in_({j.board_id for j in jobs if j.board_id})))}
        new_or_changed = []
        for job in jobs:
            before = (job.verification_status, job.availability)
            status, notes, conf = verify_job(job, boards.get(job.board_id), cfg)
            job.verification_status, job.verification_notes, job.confidence = status, notes, conf
            if job.needs_scoring:
                counts[status] += 1
                new_or_changed.append(job)
            elif before != (status, job.availability):
                counts["rechecked"] += 1
                job.needs_scoring = True  # availability feeds the dashboard and alerts: refresh
        # duplicate groups for companies with new/changed jobs, and for groups whose primary is no longer open
        touched = {_company_key(j) for j in new_or_changed}
        for gone in s.scalars(select(Job).where(Job.status != "open", Job.is_primary.is_(True), Job.dup_group.like("g%"))):
            touched.add(_company_key(gone))
            gone.is_primary = False
        s.flush()
        d = regroup_duplicates(s, touched)
        counts.update(d)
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
    link_note = (f"; links checked {links['checked']} (open {links['open_confirmed']}, accessible {links['link_accessible']}, "
                 f"unknown {links['unknown']}, closed {links['closed']})" if links.get("checked") else "")
    return AgentResult(agent=NAME, status="success",
                       summary=(f"verified {c['verified']}, needs review {c['needs_review']}, duplicates {c['duplicates']}, "
                                f"possible duplicates {c['possible_duplicates']}, promoted {c['promoted']}, stale {c['stale']}"
                                f"{link_note}{extra}"),
                       metrics=c)
