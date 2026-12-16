"""Discovery source tools: Y Combinator (yc-oss), HN "Who is hiring?", email/text inbox."""

from __future__ import annotations

import email
import hashlib
import re
from datetime import datetime, timedelta, timezone
from email import policy
from pathlib import Path

from bs4 import BeautifulSoup

from radar.config import DATA_DIR
from radar.connectors.base import parse_iso
from radar.runtime import tool
from radar.tools.text import P_EMAIL, domain_of, html_to_text

# ---------------------------------------------------------------- Y Combinator


@tool("yc.fetch_hiring", category="source", description="Fetch YC companies currently hiring (yc-oss mirror)")
def yc_fetch_hiring(ctx) -> list[dict]:
    url = ctx.cfg["sources"]["yc"].get("url", "https://yc-oss.github.io/api/companies/hiring.json")
    data = ctx.http.get_json(url)
    return data if isinstance(data, list) else []


def yc_is_us_relevant(c: dict) -> bool:
    regions = set(c.get("regions") or [])
    locs = (c.get("all_locations") or "").lower()
    return c.get("status") == "Active" and bool(
        "United States of America" in regions or "America / Canada" in regions and "canada" not in locs
        or re.search(r"\b(usa|united states|, [a-z]{2}, usa)\b", locs)
        or ("Fully Remote" in regions and ("America / Canada" in regions or not regions - {"Remote", "Fully Remote", "Partly Remote"}))
    )


# ---------------------------------------------------------------- Hacker News


@tool("hn.find_hiring_threads", category="source", description="Find recent 'Ask HN: Who is hiring?' threads")
def hn_find_threads(ctx, months_back: int = 2) -> list[dict]:
    data = ctx.http.get_json("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=12")
    out = []
    for h in data.get("hits", []):
        if (h.get("title") or "").startswith("Ask HN: Who is hiring?"):
            out.append({"id": int(h["objectID"]), "title": h["title"], "created_at": h["created_at"]})
    return out[:months_back]


@tool("hn.fetch_thread", category="source", description="Fetch top-level posts of an HN thread")
def hn_fetch_thread(ctx, thread_id: int) -> list[dict]:
    item = ctx.http.get_json(f"https://hn.algolia.com/api/v1/items/{thread_id}")
    return [{"id": c["id"], "author": c.get("author"), "created_at": c.get("created_at"), "text": c.get("text")}
            for c in item.get("children", []) if c.get("text")]


HN_TAGS = {"remote", "onsite", "on-site", "hybrid", "visa", "full-time", "full time", "fulltime", "contract",
           "part-time", "intern", "interns", "contractor", "freelance"}


SEEKER = re.compile(r"^\W*(seeking work|seeking freelance|available for)|^\W*location\s*:.*\bremote\s*:|willing to relocate\s*:|r[ée]sum[ée]\s*/\s*cv\s*:", re.I | re.S)
CLOSED = re.compile(r"no longer (accepting|hiring|taking)|position(s)? (has been |have been )?filled|\b(closed|filled)\s*[\]*)]", re.I)


def hn_post_kind(header: str, body: str) -> str:
    """'job' | 'seeker' (person looking for work) | 'closed' (employer edited the post)."""
    if SEEKER.search(header) or SEEKER.search(body[:300]):
        return "seeker"
    if CLOSED.search(header[:200]):
        return "closed"
    return "job"


HN_ROLE = re.compile(r"engineer|developer|architect|\bsdet\b|\bqa\b|\btest|scientist|designer|manager|\blead\b|head of|"
                     r"director|analyst|devops|\bsre\b|programmer|specialist|consultant|founding|staff|principal", re.I)
HN_LOC = re.compile(r"remote|onsite|on-site|hybrid|,\s*[A-Z]{2}\b|\b(US|USA|NYC|SF|EU|UK)\b|york|francisco|anywhere", re.I)
# Not a title/location: pay, equity, links, bare domains, numbers (but "100% Remote" is a location)
HN_NOT_FIELD = re.compile(r"^\$|[€£]\s?\d|https?://|www\.|^[\w-]+\.(?:com|io|ai|co|us|dev|app|org|net)\b|^\d(?![\d.]*\s*%)|"
                          r"\bsalary\b|\bequity\b|\bbonus\b|\d+\s?k\b|\b(?:usd|eur|gbp)\b|citizen|clearance|\bvisa\b", re.I)
HN_GLOBAL = re.compile(r"worldwide|\bglobal\b|anywhere", re.I)
HN_PLACEHOLDER = re.compile(r"^\[[^\]]*\]$")


def hn_header_fields(header: str) -> dict:
    """Company | Role | Location | tags... -> fields. Shared by ingest and re-parsing of stored posts."""
    from radar.tools.text import parse_location

    # markdown emphasis and template placeholders ("[Location / Remote Policy]") are not fields
    segs = [s.strip(" *_") for s in re.split(r"\s*\|\s*", header)]
    segs = [s for s in segs if s and not HN_PLACEHOLDER.match(s)]
    first = segs[0] if segs else "Unknown"
    hiring = re.match(r"^(.*?)\s+(?:is\s+)?hiring\s*[:\-–]\s*(.+)$", first, re.I)  # "Acme Is Hiring: AI Engineers"
    company = re.sub(r"\s*\(.*?\)\s*", " ", hiring.group(1) if hiring else first).strip()
    company = re.sub(r"https?://\S+", "", company).strip(" -–:") or first
    rest = ([hiring.group(2)] if hiring else []) + [s for s in segs[1:] if s.lower() not in HN_TAGS]
    candidates = [s for s in rest if not HN_NOT_FIELD.search(s)]

    def is_loc(s: str) -> bool:
        # short, and either looks like a location or names a place the gazetteer resolves ("Bangkok, Thailand")
        return len(s) <= 80 and bool(HN_LOC.search(s) or parse_location(s).is_us is not None or HN_GLOBAL.search(s))

    locish = {s for s in candidates if is_loc(s)}
    title = (next((s for s in candidates if HN_ROLE.search(s) and len(s) <= 120 and s not in locish), None)
             or next((s for s in candidates if HN_ROLE.search(s) and len(s) <= 120), None)
             or next((s for s in candidates if s not in locish and len(s) <= 120), None)
             or header[:120])
    loc_segs = [s for s in candidates if s != title and s in locish]
    tags = {s.lower() for s in segs if s.lower() in HN_TAGS}
    up = header.upper()
    return {
        "company": company[:200],
        "title": title[:300],
        "location": " | ".join(loc_segs)[:300] or None,
        "employment_type": "Contract" if tags & {"contract", "contractor", "freelance"}
        else ("Full-time" if tags & {"full-time", "full time", "fulltime"} else None),
        "workplace_hint": "remote" if "remote" in header.lower() else None,
        "hn_visa": bool(re.search(r"\bVISA\b", up)) and not re.search(r"\bNO\s+VISA", up),
    }


def parse_hn_post(post: dict) -> dict:
    """Split an HN hiring post into header fields per the thread convention: Company | Role | Location | ..."""
    raw = post.get("text") or ""
    header_html = raw.split("<p>")[0]
    header = html_to_text(header_html)
    body = html_to_text(raw)
    kind = hn_post_kind(header, body)
    hf = hn_header_fields(header)
    soup = BeautifulSoup(raw, "lxml")
    links = [a.get("href") for a in soup.find_all("a") if a.get("href")]
    links += re.findall(r"https?://[^\s<\"']+", header)
    links = [l.rstrip(".,)") for l in links if "ycombinator.com" not in l]
    website = None
    for l in links:
        d = domain_of(l)
        if d and not re.search(r"(greenhouse|lever\.co|ashbyhq|workable|linkedin|twitter|x\.com|github|google|notion|calendly|bit\.ly|forms)", d):
            website = f"https://{d}"
            break
    return {
        "kind": kind,
        **hf,
        "header": header[:500],
        "description": body,
        "apply_url": next((l for l in links if re.search(r"(greenhouse|lever\.co|ashbyhq|workable|/jobs|/careers|apply)", l)), None),
        "website": website,
        "links": links[:10],
        "posted_at": parse_iso(post.get("created_at")),
        "source_url": f"https://news.ycombinator.com/item?id={post['id']}",
    }


# ---------------------------------------------------------------- email / text inbox

JOB_LINK_HOSTS = r"(dice\.com/job-detail|linkedin\.com/(?:comm/)?jobs/view|indeed\.com/(?:viewjob|rc/clk|pagead)|ziprecruiter\.com/(?:c|k|jobs)|glassdoor\.com/job-listing|monster\.com/job-openings)"


def inbox_dir() -> Path:
    p = DATA_DIR / "inbox" / "email"
    p.mkdir(parents=True, exist_ok=True)
    return p


@tool("email.scan_inbox", category="source", description="List unprocessed .eml/.txt files in the email drop folder", log_calls=False)
def email_scan_inbox(ctx, processed_hashes: list[str]) -> list[dict]:
    seen = set(processed_hashes)
    out = []
    for f in sorted(inbox_dir().glob("*")):
        if f.suffix.lower() not in (".eml", ".txt") or not f.is_file():
            continue
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        if digest not in seen:
            out.append({"path": str(f), "sha256": digest})
    return out


TITLE_PREFIX = re.compile(r"^\s*(?:re:|fw:|fwd:|\[[^\]]*\]|urgent(?:ly)?|immediate|hot|new|need(?:ed)?|hiring|requirement|req|job|position|opening|opportunity|role|direct client|onsite|remote)\s*[:\-–|]*\s*", re.I)


def _clean_subject(subject: str) -> str:
    s = subject or ""
    for _ in range(4):
        s2 = TITLE_PREFIX.sub("", s)
        if s2 == s:
            break
        s = s2
    s = re.split(r"\s+[-–|@]\s+|\s+\bat\b\s+|\s+\bin\b\s+(?=[A-Z])", s)[0]
    return s.strip(" -:|") or subject


@tool("email.parse_file", category="source", description="Parse an alert/requirement email or text file into raw postings", log_calls=False)
def email_parse_file(ctx, path: str) -> list[dict]:
    p = Path(path)
    raw = p.read_bytes()
    subject, sender, date, body_text, body_html = "", None, None, "", ""
    if p.suffix.lower() == ".eml":
        msg = email.message_from_bytes(raw, policy=policy.default)
        subject = str(msg.get("Subject", ""))
        sender = str(msg.get("From", "")) or None
        try:
            date = email.utils.parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc).replace(tzinfo=None) if msg.get("Date") else None
        except (TypeError, ValueError):
            date = None
        plain = msg.get_body(preferencelist=("plain",))
        html_part = msg.get_body(preferencelist=("html",))
        body_text = plain.get_content() if plain else ""
        body_html = html_part.get_content() if html_part else ""
        if not body_text:
            body_text = html_to_text(body_html)
    else:
        txt = raw.decode("utf-8", errors="replace")
        first, _, rest = txt.partition("\n")
        m = re.match(r"(?i)subject\s*:\s*(.+)", first)
        subject, body_text = (m.group(1), rest) if m else ("", txt)
        date = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).replace(tzinfo=None)
    digest = hashlib.sha256(raw).hexdigest()[:16]
    # Multi-job alert digests (Dice / LinkedIn / Indeed ...): one posting per job link.
    postings = []
    if body_html:
        soup = BeautifulSoup(body_html, "lxml")
        for a in soup.find_all("a", href=True):
            href, text = a["href"], a.get_text(" ", strip=True)
            if re.search(JOB_LINK_HOSTS, href, re.I) and 6 <= len(text) <= 140:
                container = a.find_parent(["tr", "td", "div", "table"]) or a
                ctx_text = container.get_text(" ", strip=True)[:600]
                postings.append({"external_id": hashlib.sha256(href.split("?")[0].encode()).hexdigest()[:20],
                                 "title": text, "description": ctx_text, "apply_url": href, "company": None,
                                 "sender": sender, "posted_at": date, "kind": "alert_link"})
    if len(postings) >= 2:
        uniq = {p["external_id"]: p for p in postings}
        return list(uniq.values())
    # Single requirement email.
    body = body_text or ""
    title = None
    m = re.search(r"(?im)^\s*(?:job\s*title|position|role|title|requirement)\s*[:\-]\s*(.+)$", body)
    if m:
        title = m.group(1).strip()
    title = (title or _clean_subject(subject) or "Untitled requirement")[:300]
    client = re.search(r"(?im)^\s*(?:end\s+)?client\s*[:\-]\s*(.+)$", body)
    vendor_domain = None
    em = P_EMAIL.search(sender or "") or P_EMAIL.search(body)
    if em:
        vendor_domain = em.group(0).split("@")[1].lower()
    company = (client.group(1).strip()[:120] if client else None) or (vendor_domain.split(".")[0].title() if vendor_domain and not re.search(r"gmail|yahoo|outlook|hotmail", vendor_domain) else "Unknown (recruiter email)")
    loc = re.search(r"(?im)^\s*(?:location|work\s*location|job\s*location)\s*[:\-]\s*(.+)$", body)
    link = re.search(r"https?://\S+", body)
    return [{"external_id": digest, "title": title, "description": f"{subject}\n{body}".strip(), "apply_url": link.group(0).rstrip(".,)") if link else None,
             "company": company, "location": loc.group(1).strip()[:200] if loc else None, "sender": sender,
             "posted_at": date, "kind": "requirement"}]
