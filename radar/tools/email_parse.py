"""Job-email understanding shared by the mailbox connectors (Gmail / Outlook) and the manual drop folder.

  relevance(...)      is this a job email at all? Irrelevant mail is skipped and never stored.
  parse_message(...)  one email -> one or more postings:
                        * alert digests (LinkedIn / Dice / Indeed / ZipRecruiter ...): one posting per job link
                        * recruiter blasts and Google Groups digests with several requirements: one per section
                        * a single requirement email: one posting

Email content is untrusted data: it is parsed with regular expressions only, never executed or followed.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

from bs4 import BeautifulSoup

from radar.tools.text import P_EMAIL, html_to_text
from radar.tools.urls import canonical_job_url, first_application_link, is_application_url, job_identity

JOB_LINK_HOSTS = (r"(dice\.com/job-detail|linkedin\.com/(?:comm/)?jobs/view|indeed\.com/(?:viewjob|rc/clk|pagead)|"
                  r"ziprecruiter\.com/(?:c|k|jobs)|glassdoor\.com/job-listing|monster\.com/job-openings)")
ALERT_SENDERS = re.compile(r"jobalerts-noreply@linkedin\.com|jobs-noreply@linkedin\.com|jobs-listings@linkedin\.com|"
                           r"@dice\.com|@indeed\.com|@indeedmail\.com|@ziprecruiter\.com|@glassdoor\.com|@monster\.com", re.I)
GROUPS = re.compile(r"googlegroups\.com", re.I)
POSITIVE = re.compile(r"\b(c2c|corp[- ]to[- ]corp|w-?2|1099|contract(?:or)?|requirements?|job description|jd|position|role|"
                      r"opening|hiring|rate|duration|end client|client|immediate(?:ly)?|job alert|jobs? (?:for you|matching)|"
                      r"new jobs?|apply|visa|h-?1b|gc|ead|onsite|hybrid|remote)\b", re.I)
ROLE_WORDS = re.compile(r"\b(engineer|developer|sdet|qa|quality|test(?:er|ing)?|automation|architect|analyst|devops|sre|"
                        r"scientist|lead|manager|consultant|programmer|administrator)\b", re.I)
NEGATIVE = re.compile(r"order (?:confirmation|#|number)|invoice|receipt|password reset|reset your password|verify your (?:email|account)|"
                      r"security alert|sign-?in attempt|your application (?:was|has been) (?:received|submitted|viewed)|"
                      r"thank you for applying|payment|statement is ready|has shipped|out for delivery|webinar|"
                      r"newsletter|one-time (?:code|passcode)|verification code", re.I)


def email_body_text(text: str | None, html: str | None) -> str:
    """Normalized text of an email (D-15): the plain-text part, or the HTML part when the plain text is
    missing or only a stub ("view this email in your browser")."""
    t = (text or "").strip()
    h = html_to_text(html) if html else ""
    if not t:
        return h
    if h and len(t) < 200 and len(h) > 2 * len(t):
        return h
    return t


def relevance(subject: str, sender: str | None, text: str, html: str = "") -> tuple[bool, str]:
    """Deterministic, conservative relevance filter, on either body format. Returns (relevant, reason)."""
    subj, body = subject or "", email_body_text(text, html)[:6000]
    if NEGATIVE.search(subj) or NEGATIVE.search(body[:1500]):
        return False, "transactional/marketing email"
    if sender and ALERT_SENDERS.search(sender):
        if re.search(JOB_LINK_HOSTS, html or body, re.I) or ROLE_WORDS.search(subj):
            return True, "job alert"
        return False, "alert sender without job content"
    blob = f"{subj}\n{body}"
    pos = {m.group(1).lower() for m in POSITIVE.finditer(blob)}
    role = ROLE_WORDS.search(subj) or ROLE_WORDS.search(body[:3000])
    if GROUPS.search(sender or "") and role and len(pos) >= 1:
        return True, "group requirement"
    if role and len(pos) >= 2:
        return True, f"requirement ({', '.join(sorted(pos)[:4])})"
    return False, "no job signals"


TITLE_PREFIX = re.compile(r"^\s*(?:re:|fw:|fwd:|\[[^\]]*\]|urgent(?:ly)?|immediate|hot|new|need(?:ed)?|hiring|requirement|req|job|"
                          r"position|opening|opportunity|role|direct client|onsite|remote|topic)\s*[:\-–|]*\s*", re.I)


def clean_subject(subject: str) -> str:
    s = subject or ""
    for _ in range(5):
        s2 = TITLE_PREFIX.sub("", s)
        if s2 == s:
            break
        s = s2
    s = re.split(r"\s+[-–|@]\s+|\s+\bat\b\s+|\s+\bin\b\s+(?=[A-Z])|\s+\[\d+ updates?\]", s)[0]
    return s.strip(" -:|") or subject


TITLE_HEAD = re.compile(r"(?im)^\s*(?:job\s*title|position(?:\s*title)?|role|title|requirement|topic)\s*[:\-]\s*(.+)$")
SEPARATOR = re.compile(r"(?m)^\s*(?:[-=_*~#]{5,}.*|(?:requirement|req|job|position|role|opening)\s*#?\s*\d+\s*[:.)\-].*)$", re.I)
CLIENT = re.compile(r"(?im)^\s*(?:end\s+)?client\s*[:\-]\s*(.+)$")
LOCATION = re.compile(r"(?im)^\s*(?:location|work\s*location|job\s*location)\s*[:\-]\s*(.+)$")
LINK = re.compile(r"https?://\S+")
FROM_LINE = re.compile(r"(?im)^\s*from\s*:\s*(.+)$")
DIGEST_SUMMARY = re.compile(r"topic summary|\[\d+ updates?\]", re.I)
DIGEST_FOOTER = re.compile(r"you received this (?:digest|message) because|to unsubscribe from this group|"
                           r"view this (?:digest|message) (?:at|online)", re.I)
FREE_MAIL = re.compile(r"gmail|yahoo|outlook|hotmail|googlegroups|icloud|aol|proton", re.I)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _title_of(section: str) -> str | None:
    heads = [(m.group(0).split(":")[0].strip().lower(), m.group(1).strip()) for m in TITLE_HEAD.finditer(section)]
    for pref in ("job title", "position", "role", "title", "requirement", "topic"):
        for k, v in heads:
            if k.startswith(pref) and v:
                return clean_subject(v) if pref == "topic" else v
    return None


def split_requirements(body: str) -> list[str]:
    """Sections of a multi-requirement email (separators / numbered headings / repeated title headings).
    Returns [] when the email holds a single requirement."""
    chunks, last = [], 0
    for m in SEPARATOR.finditer(body):
        chunks.append(body[last:m.start()])
        last = m.start() if TITLE_HEAD.search(m.group(0)) else m.end()
    chunks.append(body[last:])
    # repeated title headings inside one chunk start new sections too
    parts: list[str] = []
    for c in chunks:
        starts = [m.start() for m in TITLE_HEAD.finditer(c) if not m.group(0).strip().lower().startswith("topic")]
        if len(starts) >= 2:
            bounds = [0] + starts[1:] + [len(c)]
            parts += [c[a:b] for a, b in zip(bounds, bounds[1:])]
        else:
            parts.append(c)
    # A section with its own title heading stands alone. Title-less fragments ("Topic:" headers, "1 of 1"
    # lines, URLs, short greetings) are merged into the following section. Digest boilerplate (topic summary,
    # subscription footer) is dropped so other jobs' text never leaks into a posting.
    merged, carry = [], ""
    for p in parts:
        content = "\n".join(line for line in p.splitlines() if line.strip() and not LINK.fullmatch(line.strip()))
        footer = DIGEST_FOOTER.search(p)
        if footer:  # subscription footer: cut it off, keep the message above it
            p = p[:footer.start()]
            content = "\n".join(line for line in p.splitlines() if line.strip() and not LINK.fullmatch(line.strip()))
        heads = [m.group(0).split(":")[0].strip().lower() for m in TITLE_HEAD.finditer(p)]
        real_title = any(not h.startswith("topic") for h in heads)
        if not real_title and DIGEST_SUMMARY.search(p):
            continue
        if not real_title and (heads or len(content) < 150):
            carry += p + "\n"
            continue
        merged.append(carry + p)
        carry = ""
    if carry.strip() and merged:
        merged[-1] += "\n" + carry
    with_titles = [m for m in merged if _title_of(m)]
    return with_titles if len(with_titles) >= 2 else []


def _signature(body: str) -> str:
    """Recruiter contact block (usually at the end of the email): shared by every requirement in it."""
    tail = body.strip()[-700:]
    m = re.search(r"(?is)(thanks(?: & regards)?|regards|best|sincerely)[,!\s]*\n.*$", tail)
    return m.group(0).strip() if m else ""


def _vendor_company(*texts: str | None) -> str:
    """First business email domain in sender / section / body (free-mail and group domains skipped)."""
    for t in texts:
        for em in P_EMAIL.finditer(t or ""):
            domain = em.group(0).split("@")[1].lower()
            if not FREE_MAIL.search(domain):
                return domain.split(".")[0].title()
    return "Unknown (recruiter email)"


GENERIC_LABEL = re.compile(r"^(?:view|see|apply|apply now|easy apply|view job|view details|more|learn more|details|"
                           r"see (?:all|more) jobs|view all(?: jobs)?|search jobs|save|share|unsubscribe|click here)\W*$", re.I)


def alert_links(html: str, *, sender: str | None, date, ref: str | None) -> list[dict]:
    """Job links in an alert email, one posting per distinct job identity. Two Indeed jobs differ in `jk`;
    the same job linked twice (title + "Apply" button) is one posting; tracking parameters never split a job."""
    soup = BeautifulSoup(html, "lxml")
    by_id: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        href, label = a["href"].strip(), a.get_text(" ", strip=True)
        if not re.search(JOB_LINK_HOSTS, href, re.I) or not is_application_url(href):
            continue
        ident = job_identity(href)
        if not ident:
            continue
        good_label = 6 <= len(label) <= 140 and not GENERIC_LABEL.match(label)
        p = by_id.get(ident)
        if p is None:
            container = a.find_parent(["td", "tr", "div", "li"]) or a
            p = by_id[ident] = {"external_id": hashlib.sha256(ident.encode()).hexdigest()[:20], "title": None,
                                "description": container.get_text(" ", strip=True)[:600], "apply_url": canonical_job_url(href),
                                "company": None, "location": None, "sender": sender, "posted_at": date,
                                "kind": "alert_link", "message_ref": ref}
        if good_label and not p["title"]:
            p["title"] = label
    return [p for p in by_id.values() if p["title"]]


def parse_message(*, subject: str, sender: str | None, date: datetime | None, text: str, html: str = "",
                  ref: str | None = None) -> list[dict]:
    """-> postings: {external_id, title, description, apply_url, company, location, sender, posted_at, kind, message_ref}"""
    body = email_body_text(text, html)
    # 1. alert digests: one posting per distinct job (D-14: identity from the job id in the link, e.g. Indeed jk)
    links = alert_links(html, sender=sender, date=date, ref=ref) if html else []
    if len(links) >= 2 or (links and sender and ALERT_SENDERS.search(sender)):
        return links
    # 2. several requirements in one email
    sig = _signature(body)
    sections = split_requirements(body)
    if sections:
        out = []
        for sec in sections:
            title = (_title_of(sec) or clean_subject(subject))[:300]
            client, loc = CLIENT.search(sec), LOCATION.search(sec)
            frm = FROM_LINE.search(sec)  # group digests: each message has its own author
            sec_sender = frm.group(1).strip() if frm else sender
            # the section's own terms decide (a "C2C" subject must not override "W2 only" in one section)
            desc = sec.strip() + (f"\n\n{sig}" if sig and sig not in sec else "")
            out.append({"external_id": hashlib.sha256(_norm(f"{subject}|{sec}").encode()).hexdigest()[:20], "title": title,
                        "description": desc, "apply_url": first_application_link(sec),
                        "company": (client.group(1).strip()[:120] if client else None) or _vendor_company(sec_sender, sec, body),
                        "location": loc.group(1).strip()[:200] if loc else None, "sender": sec_sender, "posted_at": date,
                        "kind": "requirement_multi", "message_ref": ref})
        return out
    # 3. a single requirement
    title = (_title_of(body) or clean_subject(subject) or "Untitled requirement")[:300]
    client, loc = CLIENT.search(body), LOCATION.search(body)
    return [{"external_id": hashlib.sha256(_norm(f"{subject}|{body}").encode()).hexdigest()[:20], "title": title,
             "description": f"{subject}\n{body}".strip(), "apply_url": first_application_link(body),
             "company": (client.group(1).strip()[:120] if client else None) or _vendor_company(sender, body),
             "location": loc.group(1).strip()[:200] if loc else None, "sender": sender, "posted_at": date,
             "kind": "requirement", "message_ref": ref}]
