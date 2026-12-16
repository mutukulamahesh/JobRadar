"""Career page discovery: company website -> ATS board id, plus validated slug probing."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from radar.connectors.base import load_all
from radar.runtime import tool
from radar.tools.http import HttpError
from radar.tools.text import normalize_company_name, slug_candidates

CAREER_LINK = re.compile(r"career|jobs|join[- ]?us|work[- ]with[- ]us|open[- ]roles|hiring", re.I)


def _detect_all(text: str, wanted: list[str]) -> list[tuple[str, str]]:
    conns = load_all()
    found = []
    for name in wanted:
        c = conns.get(name)
        if c:
            found += [(name, bid) for bid in c.detect(text)]
    return found


@tool("careers.scan_website", category="careers", description="Fetch homepage (+careers page) and detect ATS board links")
def scan_website(ctx, website: str) -> dict:
    wanted = ctx.cfg["sources"].get("connectors", ["greenhouse", "lever", "ashby"])
    url = website if website.startswith("http") else f"https://{website}"
    if not ctx.http.allowed_by_robots(url):
        return {"boards": [], "checked": [url], "note": "robots_disallow"}
    checked = [url]
    try:
        html = ctx.http.get_text(url)
    except (HttpError, Exception) as exc:  # noqa: BLE001 - website errors are data, not failures
        return {"boards": [], "checked": checked, "note": f"homepage_error:{type(exc).__name__}"}
    boards = _detect_all(html, wanted)
    if boards:
        return {"boards": boards, "checked": checked, "careers_url": url}
    soup = BeautifulSoup(html[:2_000_000], "lxml")
    host = urlsplit(url).netloc.split(":")[0].removeprefix("www.")
    candidates = []
    for a in soup.find_all("a", href=True):
        href, text = a["href"], a.get_text(" ", strip=True)
        if CAREER_LINK.search(href) or CAREER_LINK.search(text or ""):
            full = urljoin(url, href)
            boards = _detect_all(full, wanted)
            if boards:
                return {"boards": boards, "checked": checked, "careers_url": full}
            h = urlsplit(full).netloc.removeprefix("www.")
            if h.endswith(host) and full not in candidates:
                candidates.append(full)
    for cand in candidates[:2]:
        if not ctx.http.allowed_by_robots(cand):
            continue
        checked.append(cand)
        try:
            page = ctx.http.get_text(cand)
        except Exception:  # noqa: BLE001
            continue
        boards = _detect_all(page, wanted)
        if boards:
            return {"boards": boards, "checked": checked, "careers_url": cand}
    return {"boards": [], "checked": checked, "note": "no_ats_link"}


@tool("careers.probe_slugs", category="careers", description="Probe ATS APIs for likely board slugs and validate identity")
def probe_slugs(ctx, name: str, domain: str | None, max_candidates: int = 3) -> list[dict]:
    """Returns validated boards: [{ats, board_id, confidence, validation_status, note, job_count}]."""
    conns = load_all()
    wanted = ctx.cfg["sources"].get("connectors", ["greenhouse", "lever", "ashby"])
    norm = normalize_company_name(name)
    label = domain.split(".")[0] if domain else None
    results = []
    for slug in slug_candidates(name, domain)[:max_candidates]:
        for ats in wanted:
            conn = conns.get(ats)
            if not conn:
                continue
            try:
                info = conn.probe(ctx.http, slug)
            except HttpError:
                continue
            if not info:
                continue
            v = validate_board(norm=norm, domain_label=label, slug=slug, ats=ats, board_name=info.name)
            if v["status"] != "rejected":
                results.append({"ats": ats, "board_id": slug, "confidence": v["confidence"],
                                "validation_status": v["status"], "note": v["note"], "job_count": info.job_count})
        if results:
            break
    return results


def validate_board(*, norm: str, domain_label: str | None, slug: str, ats: str, board_name: str | None) -> dict:
    """Identity check so a guessed slug doesn't attach another company's jobs."""
    if board_name:
        score = fuzz.token_sort_ratio(norm, normalize_company_name(board_name))
        if score >= 85:
            return {"status": "auto_ok", "confidence": 0.9, "note": f"board name '{board_name}' matches ({score:.0f})"}
        return {"status": "rejected", "confidence": 0.0, "note": f"board name '{board_name}' != company ({score:.0f})"}
    if domain_label and slug == domain_label.lower():
        return {"status": "auto_ok", "confidence": 0.8, "note": "slug equals website domain label"}
    joined = norm.replace(" ", "")
    if slug == joined and len(joined) >= 6:
        return {"status": "needs_review", "confidence": 0.6, "note": "slug equals full company name; ATS exposes no name"}
    return {"status": "rejected", "confidence": 0.0, "note": "weak slug match"}
