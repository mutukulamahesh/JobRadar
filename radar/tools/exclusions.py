"""Employer / recruiter exclusions (Phase 1), enforced at discovery, ranking, draft creation and before sending.

Configured in `exclusions` (Settings; the real lists live only in data/settings.override.yaml, git-ignored).
Domains and addresses are never guessed: only configured ones count as certain.

Matching uses identity fields only, so a passing mention never excludes a job:
  company name, sender / reply-to / contact address and domain, "Vendor: / Client: / Employer:" lines,
  forwarded-message "From:" lines, "Greetings from ..." lines, and the signature block.
Results:
  excluded  certain: a configured address or domain, or an alias in an identity field
  review    uncertain: an alias inside an unconfigured email domain -> manual review, never automatic
  none      no identity match (a mention elsewhere is recorded in the reason, not acted on)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

P_EMAIL = re.compile(r"[\w.+'-]+@([\w-]+(?:\.[\w-]+)+)", re.I)
P_IDENTITY_LINE = re.compile(
    r"^\s*(?:[*>\-•]\s*)?(?:(?:end\s+|prime\s+|staffing\s+|sub[- ]?|tier[- ]?[12]\s+)?(?:vendor|client|employer|company|"
    r"implementation partner|partner|supplier|staffing (?:firm|agency|partner)|"
    r"organi[sz]ation)\s*(?:name)?\s*[:\-–]|from\s*:|sent by\s*:|reply-to\s*:|on behalf of\b|greetings from\b|"
    r"(?:i am|i'm|this is)\b.{0,40}\bfrom\b).{0,200}$", re.I | re.M)
# the employer / vendor role stated in a sentence: "through our vendor X", "X is the prime vendor", "on behalf of X"
ROLE_WORDS = r"(?:prime\s+|staffing\s+|implementation\s+|sub[- ]?)?(?:vendor|partner|supplier|employer|staffing (?:firm|agency))"
P_ROLE_BEFORE = re.compile(rf"(?:\b{ROLE_WORDS}\s*(?:is|:|-|–|,)?\s*(?:our\s+)?|\b(?:through|via|on behalf of|representing|employed by|"
                           rf"hired by|payroll(?: of| with)?)\s+(?:our\s+|the\s+)?(?:{ROLE_WORDS}\s+)?|"
                           rf"\bwith\s+(?:our\s+|the\s+)?{ROLE_WORDS}\s+)$", re.I)
P_ROLE_AFTER = re.compile(rf"^\s*(?:llc|inc\.?|corp\.?)?\s*(?:\(|,)?\s*(?:is|are|will be|as)\s+(?:the|our|a|an)?\s*{ROLE_WORDS}\b"
                          rf"|^\s*\((?:the\s+)?{ROLE_WORDS}\)", re.I)
P_SIGNOFF = re.compile(r"^\s*(?:thanks|thank you|regards|best regards|warm regards|sincerely|best|cheers)\b[\s,!.]*$", re.I | re.M)


@dataclass
class ExclusionResult:
    status: str  # excluded | review | none
    reason: str | None = None
    employer: str | None = None


def _alias_pattern(alias: str) -> str:
    parts = []
    for word in re.split(r"[\s\-_.,]+", alias.strip()):
        # "NovaStar" -> "Nova", "Star" so "Nova Star" / "Nova-Star" match too; "ABCTech" -> "ABC", "Tech"
        parts += [p for p in re.split(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", word) if p]
    return r"(?<![a-z0-9])" + r"[\s\-_.]*".join(re.escape(p) for p in parts) + r"(?![a-z0-9])"


@lru_cache(maxsize=16)
def _compiled(key: str, employers: tuple, senders: tuple, companies: tuple):
    emps = []
    for name, aliases, domains, emails in employers:
        names = [a for a in (name, *aliases) if a and a.strip()]
        rx = re.compile("|".join(_alias_pattern(a) for a in names), re.I) if names else None
        squash = {re.sub(r"[^a-z0-9]", "", a.lower()) for a in names}
        emps.append((name, rx, {d.lower().lstrip("@") for d in domains if d}, {e.lower() for e in emails if e},
                     {s for s in squash if len(s) >= 4}))
    comp = [(c, re.compile(_alias_pattern(c), re.I)) for c in companies if c and c.strip()]
    return emps, {s.lower() for s in senders if s}, comp


def _rules(cfg: dict):
    ex = cfg.get("exclusions") or {}
    emps = tuple((e.get("name") or "", tuple(e.get("aliases") or ()), tuple(e.get("domains") or ()), tuple(e.get("emails") or ()))
                 for e in ex.get("employers") or [] if isinstance(e, dict))
    senders, companies = tuple(ex.get("blocked_senders") or ()), tuple(ex.get("blocked_companies") or ())
    return _compiled(str((emps, senders, companies)), emps, senders, companies)


def identity_text(job: dict) -> dict:
    """The fields that say who the job (or the email about it) comes from."""
    desc = job.get("description_text") or ""
    lines = [m.group(0).strip() for m in P_IDENTITY_LINE.finditer(desc)]
    body = desc.rstrip()
    sig = None
    so = list(P_SIGNOFF.finditer(body))
    if so:
        sig = body[so[-1].start():][:800]
    else:  # no sign-off line: only the tail of a long email can be a signature (a short text is all body)
        lines_ = [ln for ln in body.splitlines() if ln.strip()]
        sig = "\n".join(lines_[-6:]) if len(lines_) >= 12 else ""
    meta = job.get("mail_meta") or {}
    addresses = {a.lower() for a in (job.get("contact_email"), meta.get("from_email"), meta.get("reply_to")) if a}
    addresses |= {m.group(0).lower() for ln in lines for m in P_EMAIL.finditer(ln)}
    names = [n for n in (job.get("company_name"), job.get("contact_name"), meta.get("from_name")) if n]
    return {"addresses": addresses, "names": names, "lines": lines, "signature": sig or ""}


def check(job: dict, cfg: dict) -> ExclusionResult:
    emps, senders, companies = _rules(cfg)
    if not emps and not senders and not companies:
        return ExclusionResult("none")
    ident = identity_text(job)
    domains = {a.split("@", 1)[1] for a in ident["addresses"] if "@" in a}
    for a in sorted(ident["addresses"]):
        if a in senders:
            return ExclusionResult("excluded", f"blocked sender {a}")
    for c, rx in companies:
        for field in [*ident["names"][:1], *ident["lines"]]:
            if rx.search(field):
                return ExclusionResult("excluded", f"blocked company “{c}” in “{field[:80]}”", c)
    review = None
    mention = None
    for name, rx, edomains, emails, squash in emps:
        for a in sorted(ident["addresses"]):
            if a in emails:
                return ExclusionResult("excluded", f"{name}: configured address {a}", name)
        for d in sorted(domains):
            if any(d == x or d.endswith("." + x) for x in edomains):
                return ExclusionResult("excluded", f"{name}: configured domain {d}", name)
        if rx is None:
            continue
        for field in [*ident["names"], *ident["lines"]]:
            m = rx.search(field)
            if m:
                return ExclusionResult("excluded", f"{name}: “{m.group(0)}” in “{field[:80]}”", name)
        m = rx.search(ident["signature"])
        if m:
            return ExclusionResult("excluded", f"{name}: “{m.group(0)}” in the email signature", name)
        desc = job.get("description_text") or ""
        for m in rx.finditer(desc):
            before, after = desc[max(0, m.start() - 60):m.start()], desc[m.end():m.end() + 50]
            if P_ROLE_BEFORE.search(before) or P_ROLE_AFTER.search(after):
                ctx = re.sub(r"\s+", " ", desc[max(0, m.start() - 40):m.end() + 30]).strip()
                return ExclusionResult("excluded", f"{name}: named as employer / vendor in “{ctx[:90]}”", name)
        for d in sorted(domains):
            if any(s in re.sub(r"[^a-z0-9]", "", d) for s in squash):
                review = review or ExclusionResult("review", f"{name}? address domain {d} looks related but is not in "
                                                             "your configured domains: check and add it in Settings", name)
        if not mention and rx.search(job.get("description_text") or ""):
            mention = f"{name} is mentioned in the description (not as the employer or sender): not excluded"
    return review or ExclusionResult("none", mention)


def job_dict(j) -> dict:
    return {k: getattr(j, k) for k in ("company_name", "contact_email", "contact_name", "description_text", "mail_meta")}


def apply_all(cfg: dict) -> dict:
    """(Re)evaluate every open/filtered job; cheap, so it runs every ranking cycle and on Settings save."""
    from sqlalchemy import select

    from radar.db import session_scope
    from radar.models import Job

    counts = {"excluded": 0, "review": 0, "none": 0, "changed": 0}
    with session_scope() as s:
        for j in s.scalars(select(Job).where(Job.status.in_(["open", "filtered"]))):
            r = check(job_dict(j), cfg)
            counts[r.status] += 1
            if (j.exclusion_status, j.exclusion_reason) != (r.status, r.reason):
                j.exclusion_status, j.exclusion_reason = r.status, r.reason
                j.needs_scoring = True
                counts["changed"] += 1
    return counts
