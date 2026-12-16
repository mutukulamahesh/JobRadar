"""Deterministic text intelligence: normalization, role relevance, skills, sponsorship, requirements.

Everything here is pure (no I/O), so it is unit-testable and evaluated with golden datasets.
Every classification returns *evidence* (the matched span) so decisions are explainable.
"""

from __future__ import annotations

import hashlib
import html as htmllib
import re
from dataclasses import dataclass, field
from functools import lru_cache

from bs4 import BeautifulSoup

# ---------------------------------------------------------------- generic helpers


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    if "<" not in raw and "&" not in raw:
        return raw.strip()
    soup = BeautifulSoup(htmllib.unescape(raw) if "&lt;" in raw else raw, "lxml")
    for br in soup.find_all(["br", "p", "li", "div", "h1", "h2", "h3", "h4", "tr"]):
        br.insert_before("\n")
    text = soup.get_text(" ")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def content_hash(*parts: object) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p or "").encode("utf-8", "ignore"))
        h.update(b"\x1f")
    return h.hexdigest()


def sentences(text: str) -> list[str]:
    # don't split after abbreviations like "U.S." or "e.g." ("Must be a U.S. citizen" is one sentence)
    parts = re.split(r"(?<=[.!?])(?<![A-Z]\.[A-Z]\.)(?<!\be\.g\.)(?<!\bi\.e\.)\s+|\n+|\s\|\s|•", text or "")
    return [p.strip() for p in parts if p and p.strip()]


# ---------------------------------------------------------------- company names

LEGAL_SUFFIXES = {
    "inc", "incorporated", "llc", "l l c", "corp", "corporation", "co", "company", "ltd", "limited",
    "lp", "llp", "plc", "pc", "pllc", "gmbh", "sa", "ag", "bv", "pvt", "private", "holdings", "holding",
}


def normalize_company_name(name: str | None) -> str:
    """Conservative normalization: casefold, strip punctuation and trailing legal suffixes only.

    'Acme Software, Inc.' -> 'acme software'; 'Acme Software' and 'Acme' stay different.
    """
    if not name:
        return ""
    s = name.casefold()
    s = re.split(r"\b(d/?b/?a|doing business as)\b", s)[0]
    s = s.replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s.startswith("the "):
        s = s[4:]
    tokens = s.split()
    while tokens and (tokens[-1] in LEGAL_SUFFIXES or " ".join(tokens[-3:]) in LEGAL_SUFFIXES):
        if " ".join(tokens[-3:]) in LEGAL_SUFFIXES:
            tokens = tokens[:-3]
        else:
            tokens = tokens[:-1]
    return " ".join(tokens)


def dba_name(name: str | None) -> str | None:
    if not name:
        return None
    m = re.search(r"\b(?:d/?b/?a|doing business as)\b\s*(.+)$", name, re.I)
    return m.group(1).strip(" .,") if m else None


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    m = re.match(r"^(?:https?://)?(?:www\.)?([^/:?#]+)", url.strip().lower())
    return m.group(1) if m else None


def slug_candidates(name: str, domain: str | None = None) -> list[str]:
    """ATS board slug guesses, most likely first."""
    out: list[str] = []
    if domain:
        label = domain.split(".")[0]
        out += [label, label.replace("-", "")]
    norm = normalize_company_name(name)
    if norm:
        toks = norm.split()
        out += ["".join(toks), "-".join(toks)]
        if len(toks) > 1:
            out.append(toks[0])
    seen, uniq = set(), []
    for c in out:
        c = re.sub(r"[^a-z0-9-]", "", c)
        if c and len(c) >= 2 and c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


# ---------------------------------------------------------------- role relevance


@dataclass
class RoleMatch:
    family: str | None
    relevance: float
    evidence: str | None = None


@lru_cache(maxsize=8)
def _compiled_roles(roles_key: str, roles_items: tuple, excludes: tuple, boost: tuple, penalty: tuple):
    fams = [(fam, [re.compile(p, re.I) for p in pats]) for fam, pats in roles_items]
    return fams, [re.compile(p, re.I) for p in excludes], [re.compile(p, re.I) for p in boost], [re.compile(p, re.I) for p in penalty]


DEFAULT_ROLE_ORDER = ["ai_quality", "data_quality", "ai_engineering", "qa_architecture", "devops"]


def _role_cfg(cfg: dict):
    roles = cfg.get("roles", {})
    order = cfg.get("role_match_order") or DEFAULT_ROLE_ORDER
    fams = sorted(roles, key=lambda f: order.index(f) if f in order else len(order))  # specific families first
    items = tuple((fam, tuple(roles[fam].get("titles", []))) for fam in fams)
    return _compiled_roles(
        str(items), items, tuple(cfg.get("title_excludes", [])),
        tuple(cfg.get("seniority", {}).get("boost", [])), tuple(cfg.get("seniority", {}).get("penalty", [])),
    )


def classify_title(title: str, cfg: dict) -> RoleMatch:
    fams, excludes, boost, penalty = _role_cfg(cfg)
    t = title or ""
    if any(x.search(t) for x in excludes):
        return RoleMatch(None, 0.0, "excluded")
    for fam, pats in fams:
        for p in pats:
            m = p.search(t)
            if m:
                rel = 0.85
                if any(b.search(t) for b in boost):
                    rel = 1.0
                if any(pn.search(t) for pn in penalty):
                    rel = 0.6
                return RoleMatch(fam, rel, m.group(0))
    return RoleMatch(None, 0.0, None)


def classify_text_roles(text: str, cfg: dict) -> RoleMatch:
    """For free-text posts (HN) with several roles: best family mentioned anywhere (lower confidence)."""
    best = RoleMatch(None, 0.0)
    for line in sentences(text)[:60]:
        if len(line) > 220:
            continue
        m = classify_title(line, cfg)
        # Role found only somewhere in a multi-role post's body: weaker evidence than a title match.
        if m.family and m.relevance * 0.6 > best.relevance:
            best = RoleMatch(m.family, round(m.relevance * 0.6, 2), m.evidence)
    return best


# ---------------------------------------------------------------- skills


@lru_cache(maxsize=4)
def _compiled_skills(items: tuple) -> list[tuple[str, list[re.Pattern]]]:
    return [(k, [re.compile(p, re.I) for p in pats]) for k, pats in items]


def extract_skills(text: str, cfg: dict) -> list[str]:
    items = tuple((k, tuple(v)) for k, v in cfg.get("skills", {}).items())
    found = []
    for skill, pats in _compiled_skills(items):
        if any(p.search(text or "") for p in pats):
            found.append(skill)
    return sorted(found)


# ---------------------------------------------------------------- sponsorship classification

NEG = r"(?:\bno\b|\bnot\b|\bunable\b|\bcannot\b|\bcan ?not\b|\bcan'?t\b|\bwon'?t\b|\bwithout\b|\bineligible\b|\bdo(?:es)? not\b|\bdon'?t\b|\bdoesn'?t\b|\bnor\b)"
VISA_WORD = r"(?:visa|h-?1-?b|sponsor\w*|immigration)"
P_NO_SPONSOR = re.compile(rf"{NEG}[^.;\n]{{0,80}}{VISA_WORD}|{VISA_WORD}[^.;\n]{{0,40}}\b(?:(?:is|are)\s+not|will\s+not\s+be|won'?t\s+be)\s+(?:available|offered|provided|possible|supported)", re.I)
P_AUTH_WITHOUT = re.compile(r"(?:authori[sz]ed|eligible|able)\s+to\s+work[^.;\n]{0,80}\bwithout\b[^.;\n]{0,40}sponsor", re.I)
P_FUTURE = re.compile(r"(?:now or in the future|(?:currently|current) or (?:in the )?future|now or at any time in the future)", re.I)
P_YES = re.compile(
    r"(?:visa|h-?1-?b|immigration)\s+sponsorship\s+(?:is\s+)?(?:available|offered|provided|supported|possible)"
    r"|\bsponsorship\s+(?:is\s+)?(?:available|offered|provided)\b"
    r"|\bwe\s+(?:will|can|do|are able to|are happy to|are open to|are willing to)\s+(?:sponsor|support)\b[^.;\n]{0,40}(?:visa|h-?1-?b|sponsorship)"
    r"|\b(?:will|can|happy to|open to|willing to)\s+sponsor(?:ing)?\b(?:\s+(?:visas?|h-?1-?bs?))?"
    r"|\bvisa sponsorship\b\s*[:\-]\s*yes"
    r"|\bwe\s+sponsor\s+(?:work\s+)?(?:visas?|h-?1-?bs?)\b"
    r"|\b(?:offers?|provides?)\s+(?:visa|h-?1-?b)\s+sponsorship",
    re.I,
)
P_TRANSFER = re.compile(
    r"h-?1-?b\s+transfers?\b(?![^.;\n]{0,15}\bnot\b)|transfer\s+(?:of\s+)?(?:an?\s+)?(?:existing\s+)?(?:h-?1-?b|visa)"
    r"|sponsorship\s+(?:may|can|will|could)\s+be\s+considered|considered?\s+(?:for\s+)?(?:visa\s+)?sponsorship"
    r"|case[- ]by[- ]case[^.;\n]{0,40}sponsor|sponsor[^.;\n]{0,40}case[- ]by[- ]case",
    re.I,
)
P_CITIZEN = re.compile(
    r"\b(?:u\.?s\.?|united states)\s+citizen(?:s|ship)?\b[^.;\n]{0,40}\b(?:required|only|must|mandatory)\b"
    r"|\bmust\s+be\s+(?:an?\s+)?(?:u\.?s\.?\s+)?citizen"
    r"|\b(?:only\s+)?(?:usc|us citizens?)\s*(?:/|or|and|,)\s*(?:gc|green card(?: holders?)?|permanent residents?)\b"
    r"|\b(?:gc|green card)\s*(?:/|or)\s*(?:usc|us citizens?)\b"
    r"|\busc\s+only\b"
    r"|\bcitizenship\s+(?:is\s+)?required\b",
    re.I,
)
P_CLEARANCE = re.compile(
    r"\b(?:active|current|ability to obtain|must (?:have|hold|obtain)|requires?|required)\b[^.;\n]{0,50}\b(?:security clearance|secret clearance|ts/sci|top secret|public trust|clearance)\b"
    r"|\b(?:ts/sci|top secret|secret|public trust|sci|ts)\s+clearance\b"
    r"|\bclearance\b[^.;\n]{0,40}\brequired\b",
    re.I,
)
P_NO_H1B = re.compile(r"\bno\s+(?:h-?1-?b|opt|cpt|ead)\b(?:\s*(?:/|,|or)\s*(?:h-?1-?b|opt|cpt|ead|tn))*", re.I)
P_GC = re.compile(r"green\s*card\s+(?:sponsorship|process|filing)|\bperm\b\s+(?:sponsorship|process)|permanent residency sponsorship", re.I)


@dataclass
class SponsorshipResult:
    status: str  # explicit_yes | explicit_no | conditional_transfer | unknown | conflicting
    flags: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)


def classify_sponsorship(text: str, *, hn_visa_tag: bool = False) -> SponsorshipResult:
    yes, no, transfer = [], [], []
    flags: dict[str, bool] = {}
    ev: list[dict] = []
    for sent in sentences(text or ""):
        if len(sent) > 600:
            sent = sent[:600]
        if P_CITIZEN.search(sent):
            flags["citizenship_required"] = True
            ev.append({"rule": "citizenship_required", "text": sent[:300]})
            no.append(sent)
            continue
        if P_CLEARANCE.search(sent):
            flags["clearance_required"] = True
            ev.append({"rule": "clearance_required", "text": sent[:300]})
        if P_NO_H1B.search(sent):
            flags["no_h1b"] = True
            ev.append({"rule": "no_h1b", "text": sent[:300]})
            no.append(sent)
            continue
        if P_GC.search(sent):
            flags["gc_sponsorship_mentioned"] = True
            ev.append({"rule": "gc_mentioned", "text": sent[:300]})
        has_visa_word = re.search(r"sponsor|visa|h-?1-?b|immigration|work authori", sent, re.I)
        if not has_visa_word:
            continue
        if P_TRANSFER.search(sent):
            transfer.append(sent)
            ev.append({"rule": "transfer_or_considered", "text": sent[:300]})
            continue
        if P_AUTH_WITHOUT.search(sent) or P_NO_SPONSOR.search(sent):
            no.append(sent)
            if P_FUTURE.search(sent):
                flags["no_future_sponsorship"] = True
            ev.append({"rule": "no_sponsorship", "text": sent[:300]})
            continue
        if P_YES.search(sent):
            yes.append(sent)
            ev.append({"rule": "sponsorship_available", "text": sent[:300]})
    if hn_visa_tag:
        yes.append("HN header tag: VISA")
        ev.append({"rule": "hn_visa_tag", "text": "VISA (Hacker News convention: visa sponsorship offered)"})
    if transfer and not yes:
        # "We can't sponsor new visas, but H-1B transfers are considered" => conditional
        status = "conditional_transfer" if not no or all(re.search(r"\bnew\b", n, re.I) for n in no) else "conflicting"
    elif yes and no:
        status = "conflicting"
    elif yes:
        status = "explicit_yes"
    elif no:
        status = "explicit_no"
    else:
        status = "unknown"
    return SponsorshipResult(status, flags, ev[:8])


# ---------------------------------------------------------------- location

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho",
    "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana",
    "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan", "MN": "minnesota",
    "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas",
    "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming", "DC": "district of columbia",
}
US_CITIES = ["new york", "nyc", "san francisco", "sf bay", "bay area", "seattle", "austin", "boston", "chicago",
             "los angeles", "denver", "atlanta", "palo alto", "mountain view", "menlo park", "sunnyvale", "san jose",
             "washington dc", "philadelphia", "miami", "portland", "san diego", "pittsburgh", "salt lake",
             "dallas", "houston", "phoenix", "raleigh", "minneapolis", "detroit", "nashville", "charlotte"]
NON_US = ["canada", "toronto", "vancouver", "montreal", "united kingdom", "uk", "london", "england", "ireland",
          "dublin", "germany", "berlin", "munich", "france", "paris", "india", "bangalore", "bengaluru",
          "hyderabad", "pune", "chennai", "singapore", "australia", "sydney", "japan", "tokyo", "netherlands",
          "amsterdam", "spain", "madrid", "barcelona", "poland", "warsaw", "brazil", "mexico", "israel", "tel aviv",
          "emea", "apac", "latam", "europe", "switzerland", "zurich", "sweden", "stockholm", "denmark", "portugal",
          "lisbon", "philippines", "argentina", "colombia", "korea", "seoul", "china", "hong kong", "taiwan", "uae",
          "dubai", "new zealand", "romania", "ukraine", "czech", "austria", "belgium", "italy", "milan", "norway",
          "finland", "estonia", "lithuania", "nigeria", "kenya", "south africa", "egypt", "pakistan", "vietnam",
          "eu", "cet", "cest", "gmt", "bst", "ist", "qatar", "doha", "saudi", "riyadh", "costa rica", "tallinn",
          "karnataka", "delhi", "new delhi", "noida", "gurgaon", "gurugram", "mumbai", "kolkata", "uruguay", "chile",
          "peru", "malaysia", "indonesia", "thailand", "turkey", "istanbul", "greece", "hungary", "budapest",
          "bulgaria", "serbia", "croatia", "slovakia", "latvia", "cyprus", "malta", "luxembourg", "scotland", "wales",
          "kuwait", "bahrain", "oman", "jordan", "lebanon", "morocco", "tunisia", "ghana", "ethiopia", "rwanda", "uganda",
          "bangladesh", "sri lanka", "nepal", "cairo", "lagos", "nairobi", "cape town", "johannesburg", "abu dhabi",
          "shanghai", "beijing", "shenzhen", "osaka", "manila", "jakarta", "kuala lumpur", "bangkok", "ho chi minh",
          "hanoi", "sao paulo", "são paulo", "buenos aires", "bogota", "bogotá", "lima", "santiago", "montevideo",
          "guadalajara", "mexico city", "ontario", "quebec", "british columbia", "alberta", "calgary", "ottawa",
          "edinburgh", "manchester", "cambridge, uk", "oxford", "belfast", "cork", "galway", "krakow", "kraków",
          "wroclaw", "prague", "vienna", "copenhagen", "oslo", "helsinki", "reykjavik", "athens", "rome", "turin",
          "lyon", "hamburg", "frankfurt", "cologne", "rotterdam", "the hague", "brussels", "antwerp", "geneva",
          "lausanne", "basel", "porto", "valencia", "seville", "bucharest", "sofia", "kyiv", "kiev", "minsk",
          "vilnius", "riga", "auckland", "wellington", "melbourne", "brisbane", "perth", "adelaide", "canberra"]
NON_US_TZ = re.compile(r"\butc\s*[+]\s*\d|\bgmt\s*[+]\s*\d", re.I)


@dataclass
class LocationInfo:
    workplace: str  # remote | hybrid | onsite | unknown
    is_us: bool | None
    is_dfw: bool


def parse_location(location: str | None, extra_text: str = "", cfg: dict | None = None) -> LocationInfo:
    loc = (location or "").strip()
    low = loc.lower()
    blob = f"{low} {extra_text.lower()[:400]}"
    if re.search(r"\b(not|no)\s+remote\b", blob):
        workplace = "onsite"
    elif re.search(r"\bhybrid\b", blob):
        workplace = "hybrid"
    elif re.search(r"\bremote\b|\banywhere\b|\bwfh\b|work from home|distributed", blob):
        workplace = "remote"
    elif re.search(r"\bon[- ]?site\b|\bin[- ]office\b|\bin[- ]person\b", blob):
        workplace = "onsite"
    elif loc:
        workplace = "onsite"
    else:
        workplace = "unknown"
    local = [c.lower() for c in (cfg or {}).get("search", {}).get("local_cities", ["Dallas", "Plano", "Frisco", "Irving", "Richardson"])]
    is_dfw = any(re.search(rf"\b{re.escape(c)}\b", low) for c in local) or bool(re.search(r"\bdfw\b|dallas[- ]fort worth", low))
    us_hit = bool(
        re.search(r"\b(united states|usa|u\.s\.a?\.?|us only|us-based|us based|\bus\b|remote[- ,(]*us\b|americas|north america)", low)
        or any(re.search(rf",\s*{abbr}\b", loc) for abbr in US_STATES)
        or any(re.search(rf"\b{name}\b", low) for name in US_STATES.values() if name not in ("washington", "georgia"))
        or any(c in low for c in US_CITIES)
        or is_dfw
    )
    non_us_hit = any(re.search(rf"\b{re.escape(c)}\b", low) for c in NON_US) or bool(NON_US_TZ.search(low))
    if us_hit:
        is_us: bool | None = True
    elif non_us_hit:
        is_us = False
    else:
        is_us = None
    return LocationInfo(workplace, is_us, is_dfw)


# ---------------------------------------------------------------- compensation

P_SAL_K = re.compile(r"\$\s?(\d{2,3}(?:[.,]\d{1,3})?)\s?[kK]\s*(?:-|–|—|to)\s*\$?\s?(\d{2,3}(?:[.,]\d{1,3})?)\s?[kK]")
P_SAL_FULL = re.compile(r"\$\s?(\d{2,3},\d{3})(?:\.\d+)?\s*(?:-|–|—|to)\s*\$?\s?(\d{2,3},\d{3})")
P_SAL_SINGLE_K = re.compile(r"\$\s?(\d{2,3})\s?[kK]\b")
P_RATE_RANGE = re.compile(r"\$?\s?(\d{2,3}(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$?\s?(\d{2,3}(?:\.\d{1,2})?)\s*(?:usd\s*)?(?:/|per\s*|an\s*|p)\s*(?:hr|hour|h)\b", re.I)
P_RATE_SINGLE = re.compile(r"\$\s?(\d{2,3}(?:\.\d{1,2})?)\s*(?:usd\s*)?(?:/\s*|per\s*|an\s*)(?:hr|hour)\b|\$\s?(\d{2,3})\s?/?\s?hr\b", re.I)
P_RATE_LABEL = re.compile(r"\brate\s*[:\-]?\s*\$?\s?(\d{2,3}(?:\.\d{1,2})?)(?:\s*(?:-|–|to)\s*\$?\s?(\d{2,3}(?:\.\d{1,2})?))?", re.I)


@dataclass
class Compensation:
    salary_min: float | None = None
    salary_max: float | None = None
    rate_min: float | None = None
    rate_max: float | None = None
    text: str | None = None


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse_compensation(text: str | None) -> Compensation:
    t = text or ""
    c = Compensation()
    m = P_SAL_K.search(t)
    if m:
        lo, hi = _num(m.group(1)) * 1000, _num(m.group(2)) * 1000
        if 30_000 <= lo <= hi <= 900_000:
            c.salary_min, c.salary_max, c.text = lo, hi, m.group(0)
    if c.salary_min is None:
        m = P_SAL_FULL.search(t)
        if m:
            lo, hi = _num(m.group(1)), _num(m.group(2))
            if 30_000 <= lo <= hi <= 900_000:
                c.salary_min, c.salary_max, c.text = lo, hi, m.group(0)
    if c.salary_min is None:
        m = P_SAL_SINGLE_K.search(t)
        if m and 30 <= int(m.group(1)) <= 900:
            c.salary_min = c.salary_max = float(m.group(1)) * 1000
            c.text = m.group(0)
    m = P_RATE_RANGE.search(t)
    if m:
        lo, hi = float(m.group(1)), float(m.group(2))
        if 15 <= lo <= hi <= 400:
            c.rate_min, c.rate_max = lo, hi
            c.text = c.text or m.group(0)
    if c.rate_min is None:
        m = P_RATE_SINGLE.search(t)
        if m:
            v = float(m.group(1) or m.group(2))
            if 15 <= v <= 400:
                c.rate_min = c.rate_max = v
                c.text = c.text or m.group(0)
    if c.rate_min is None:
        m = P_RATE_LABEL.search(t)
        if m:
            lo = float(m.group(1))
            hi = float(m.group(2)) if m.group(2) else lo
            if 15 <= lo <= hi <= 400:
                c.rate_min, c.rate_max = lo, hi
                c.text = c.text or m.group(0)
    return c


# ---------------------------------------------------------------- contract requirement parsing

CONTRACT_ARRANGEMENTS = {"c2c", "c2h", "w2_contract", "1099", "contract_unspecified"}
P_NO_C2C = re.compile(r"\b(?:no|not)\s+(?:c2c|corp[- ]?to[- ]?corp|third[- ]part(?:y|ies))\b|\bw-?2\s+only\b|\bonly\s+w-?2\b", re.I)
P_C2C = re.compile(r"\b(?:c2c|corp[- ]?to[- ]?corp|corp\s*2\s*corp)\b", re.I)
P_C2H = re.compile(r"\b(?:c2h|contract[- ]to[- ]hire|contract[- ]to[- ]perm(?:anent)?|temp[- ]to[- ]perm)\b", re.I)
P_W2 = re.compile(r"\bw-?2\b", re.I)
P_1099 = re.compile(r"\b1099\b")
P_CONTRACT = re.compile(r"\b(?:contract(?:or|ual)?|consult(?:ant|ing) (?:role|position|engagement)|freelance|temporary|temp role|hourly)\b", re.I)
P_FULLTIME = re.compile(r"\b(?:full[- ]?time|fte|permanent|perm role|direct hire)\b", re.I)
P_DURATION = re.compile(r"(\d{1,2})\s*\+?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(months?|mos?\.?|mo|years?|yrs?)\b(?![- ]?(?:of\s+)?(?:experience|exp))", re.I)
P_LONG_TERM = re.compile(r"\blong[- ]term\b", re.I)
P_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
P_PHONE = re.compile(r"(?:\+1[\s.-]?)?\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b")
P_SIGNOFF = re.compile(r"(?:thanks|thank you|regards|best regards|best|sincerely|cheers)\s*,?\s*\n+\s*([A-Z][a-zA-Z.'-]+(?:\s+[A-Z][a-zA-Z.'-]+){0,2})\s*(?:\n|$)", re.I)


@dataclass
class Requirement:
    arrangement: str = "unknown"
    arrangements_found: list = field(default_factory=list)
    no_c2c: bool = False
    track: str = "fulltime"
    rate_min: float | None = None
    rate_max: float | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    comp_text: str | None = None
    duration: str | None = None
    duration_months: float | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    contact_name: str | None = None


def classify_arrangement(text: str, employment_type: str | None = None) -> tuple[str, list[str], bool]:
    t = f"{employment_type or ''}\n{text or ''}"
    found = []
    no_c2c = bool(P_NO_C2C.search(t))
    t_wo_neg = P_NO_C2C.sub(" ", t)
    if P_C2C.search(t_wo_neg):
        found.append("c2c")
    if P_C2H.search(t):
        found.append("c2h")
    if P_W2.search(t):
        found.append("w2")
    if P_1099.search(t):
        found.append("1099")
    et = (employment_type or "").lower()
    is_contract_type = bool(re.search(r"contract|temporary|freelance|consult", et))
    if P_CONTRACT.search(t) or is_contract_type:
        found.append("contract")
    if P_FULLTIME.search(t) or re.search(r"full", et):
        found.append("fulltime")
    if "c2c" in found:
        arr = "c2c"
    elif "c2h" in found:
        arr = "c2h"
    elif "w2" in found and "contract" in found:
        arr = "w2_contract"
    elif "1099" in found:
        arr = "1099"
    elif is_contract_type or ("contract" in found and "fulltime" not in found):
        arr = "contract_unspecified"
    elif "fulltime" in found or "w2" in found:
        arr = "fulltime"
    elif "contract" in found:
        arr = "contract_unspecified"
    else:
        arr = "unknown"
    return arr, found, no_c2c


def parse_duration(text: str) -> tuple[str | None, float | None]:
    for m in P_DURATION.finditer(text or ""):
        ctx = text[max(0, m.start() - 40): m.end() + 40].lower()
        if not re.search(r"contract|duration|project|assignment|term|engagement|extension|month", ctx):
            continue
        lo = float(m.group(1))
        unit = m.group(3).lower()
        months = lo * 12 if unit.startswith("y") else lo
        if 1 <= months <= 60:
            return m.group(0).strip(), months
    if P_LONG_TERM.search(text or ""):
        return "long term", None
    return None, None


def parse_requirement(text: str, *, employment_type: str | None = None, sender: str | None = None) -> Requirement:
    r = Requirement()
    r.arrangement, r.arrangements_found, r.no_c2c = classify_arrangement(text, employment_type)
    r.track = "contract" if r.arrangement in CONTRACT_ARRANGEMENTS else "fulltime"
    comp = parse_compensation(text)
    r.rate_min, r.rate_max = comp.rate_min, comp.rate_max
    r.salary_min, r.salary_max, r.comp_text = comp.salary_min, comp.salary_max, comp.text
    r.duration, r.duration_months = parse_duration(text)
    # "No C2C, only W2. 6+ months. $50/hr" never says "contract", but W-2 + hourly rate/duration
    # without any full-time wording is a W-2 contract.
    if (r.arrangement == "fulltime" and "w2" in r.arrangements_found and "fulltime" not in r.arrangements_found
            and (r.rate_min or r.duration_months)):
        r.arrangement = "w2_contract"
        r.track = "contract"
    emails = [e for e in P_EMAIL.findall(text or "") if not re.search(r"(noreply|no-reply|donotreply|example\.(com|org))", e, re.I) or "example" in e]
    if sender:
        m = P_EMAIL.search(sender)
        if m:
            emails.insert(0, m.group(0))
        name = sender.split("<")[0].strip().strip('"') if "<" in sender else None
        if name and "@" not in name:
            r.contact_name = name
    r.contact_email = emails[0] if emails else None
    pm = P_PHONE.search(text or "")
    r.contact_phone = pm.group(0) if pm else None
    if not r.contact_name:
        sm = P_SIGNOFF.search(text or "")
        if sm:
            r.contact_name = sm.group(1).strip()
    return r


def grounded(value: str | None, source: str) -> bool:
    """Hallucination guard: an extracted string value must literally appear in the source text."""
    if value is None:
        return True
    return value.lower() in (source or "").lower()
