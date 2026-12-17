"""Offline geographic resolution for job locations (no network).

Gazetteer: geonamescache (252 countries, ~34k cities with population >= 15k) plus US states, Canadian
provinces, region words and time zones. Returns US eligibility as True / False / None, where None means
"unknown" and is never the same as "confirmed US".

Rules, per location part (split on | ; / " or "):
  * explicit country, US state or Canadian province wins;
  * "City, XX" uses XX to pick among same-named cities (Berlin, DE vs a US Berlin);
  * a bare city resolves to a country only if that country's city clearly dominates by population
    (Paris -> France); otherwise it is ambiguous (Cambridge, Vancouver) and stays unknown;
  * region words (EU, EMEA, LATAM, APAC, EEA) are non-US; AMER / Americas / North America are US;
    worldwide / global / anywhere is "global" (unknown, not blocked);
  * working hours and time zones ("US hours", "EST", "CET +/- 2h", "AMER time zones") say when someone
    works, not where they may be employed: they are removed before resolution (D-08);
  * explicit exclusions ("US excluded", "outside the US") and restrictions ("Canada only", "must be
    based in India") override incidental US references.
Overall: exclusion/non-US restriction -> False; US restriction or any US part -> True; otherwise any
resolved non-US part and no global/ambiguous part -> False; otherwise None.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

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
CA_PROVINCES = {"ON": "ontario", "QC": "quebec", "BC": "british columbia", "AB": "alberta", "MB": "manitoba",
                "SK": "saskatchewan", "NS": "nova scotia", "NB": "new brunswick", "NL": "newfoundland", "PE": "prince edward island"}

US_REGION = ["united states of america", "united states", "usa", "u.s.a.", "u.s.a", "u.s.", "us", "america", "americas",
             "amer", "north america", "stateside", "nationwide", "us-based", "us based", "nyc", "sf bay", "bay area", "silicon valley",
             "dfw", "socal", "norcal", "pnw"]
NON_US_REGION = ["eu", "europe", "european union", "eea", "emea", "apac", "asia", "latam", "latin america", "south america",
                 "africa", "oceania", "mena", "middle east", "dach", "nordics", "benelux", "uk", "anz"]

# Working hours / time zones say WHEN someone works, not WHERE they may be employed (D-08). These phrases are
# removed before any place is resolved, so "India (Remote, US hours)" is India and "Remote (EST hours)" is unknown.
_TZW = (r"(?:u\.?s\.?a?|american?|americas|amer|emea|apac|latam|european?|eu|uk|north|south|east|west|eastern|central|"
        r"pacific|mountain|atlantic|est|edt|cst|cdt|pst|pdt|mst|mdt|et|ct|pt|mt|cet|cest|gmt|bst|ist|utc|aest|sgt|jst|eet|wet)")
HOURS_PHRASE = re.compile(
    rf"(?<![\w.]){_TZW}(?:\s*(?:[/,&+-]|\bor\b|\band\b)?\s*{_TZW})*\.?\s*(?:[+±-]\s*\d+(?::\d\d)?\s*h?\s*)?"
    r"(?:business\s+|working\s+|office\s+|core\s+|work\s+)?(?:hours?|time\s*zones?|timezones?|tz|time|overlap)\b", re.I)
TZ_ABBR = re.compile(r"(?<![\w.])(?:est|edt|cst|cdt|pst|pdt|mst|mdt|cet|cest|gmt|bst|aest|sgt|jst|eet|wet|utc)\b"
                     r"(?:\s*(?:[+±-]|\+/-)\s*\d+(?::\d\d)?\s*h?)?", re.I)
_USW = r"(?:the\s+)?(?:u\.?s\.?a?\.?|united\s+states(?:\s+of\s+america)?|america)"
# Explicit exclusion of the US overrides any incidental US mention
US_EXCLUDED = re.compile(
    rf"(?<![\w.]){_USW}\s*(?:-\s*)?(?:is\s+|are\s+)?(?:excluded|not\s+(?:eligible|included|available|supported|allowed)|ineligible)|"
    rf"\b(?:excluding|except(?:\s+for)?|exclude[sd]?|not\s+(?:open\s+to\s+|available\s+(?:in|to)\s+)?(?:candidates\s+)?(?:in|from)|"
    rf"outside(?:\s+of)?|non[- ]?)\s*{_USW}(?![\w])(?!\s*(?:citizens?|visa|sponsor))", re.I)
# "Canada only", "only in India", "must be based in Canada"
ONLY = re.compile(r"\b([a-z][a-z .]{1,40}?)\s*(?:-\s*)?(?:residents?\s+)?only\b|"
                  r"\bonly\s+(?:in|from|within|candidates\s+(?:in|from))\s+([a-z][a-z .]{1,40})|"
                  r"\bmust\s+(?:be\s+)?(?:based|located|reside|residing|live|living)\s+in\s+([a-z][a-z .]{1,40})", re.I)


def _restriction_country(phrase: str) -> str | None:
    """Country named in a restriction phrase: 'US' for US words, an ISO2 code, else None."""
    low = _fold(phrase).strip(" .")
    if re.search(rf"(?<![\w.]){_USW}(?![\w])", low) or re.search(r"(?<![a-z])us(?![a-z])", low):
        return "US"
    countries, _, _ = _gaz()
    hits = [code for name, code in countries.items() if (len(name) >= 4 or name in COUNTRY_ALIASES)
            and re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", low)]
    return hits[-1] if hits else None
GLOBAL = ["worldwide", "world", "global", "globally", "anywhere", "any timezone", "any time zone", "international"]
COUNTRY_ALIASES = {"uk": "GB", "u.k.": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "great britain": "GB",
                   "britain": "GB", "northern ireland": "GB", "uae": "AE", "emirates": "AE", "korea": "KR", "south korea": "KR",
                   "czechia": "CZ", "czech republic": "CZ", "holland": "NL", "the netherlands": "NL", "russia": "RU",
                   "vietnam": "VN", "viet nam": "VN", "turkiye": "TR", "taiwan": "TW", "hong kong": "HK", "macau": "MO",
                   "ivory coast": "CI", "bolivia": "BO", "venezuela": "VE", "iran": "IR", "syria": "SY", "laos": "LA",
                   "moldova": "MD", "tanzania": "TZ", "palestine": "PS", "kosovo": "XK"}
CITY_ALIASES = {"bangalore": "IN", "bengaluru": "IN", "gurgaon": "IN", "gurugram": "IN", "bombay": "IN", "noida": "IN",
                "sao paulo": "BR", "bogota": "CO", "krakow": "PL", "kyiv": "UA", "kiev": "UA", "tel aviv": "IL",
                "new delhi": "IN", "ho chi minh": "VN", "saigon": "VN", "the hague": "NL", "zurich": "CH", "munchen": "DE",
                "sf": "US", "la": None, "nyc": "US", "dc": "US", "philly": "US"}
# capitalised words that are also city names but almost never mean a city in a job location
CITY_STOP = {"remote", "hybrid", "onsite", "office", "mobile", "nice", "split", "central", "eastern", "western", "northern",
             "southern", "global", "world", "home", "union", "victoria", "independence", "commerce", "industry", "university",
             "opportunity", "orange", "temple", "college", "enterprise", "liberty", "progress", "eagle", "phoenix park",
             "sale", "march", "bath", "reading", "mesa", "ra", "of", "and", "or", "the", "full", "time", "time zones",
             "senior", "staff", "lead", "data", "cloud", "boston consulting", "salem", "jackson", "lincoln", "florence",
             "manchester united", "georgia", "washington", "jersey", "york", "hamilton", "richmond", "dover", "kent"}


def _fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()


@lru_cache(maxsize=1)
def _gaz() -> tuple[dict[str, str], dict[str, list[tuple[str, int, str]]], set[str]]:
    import geonamescache

    gc = geonamescache.GeonamesCache()
    countries: dict[str, str] = {}
    iso2 = set()
    for code, c in gc.get_countries().items():
        countries[_fold(c["name"])] = code
        iso2.add(code)
    for alias, code in COUNTRY_ALIASES.items():
        countries[alias] = code
    countries.pop("united states", None)  # handled as a US region word (also "united states of america")
    cities: dict[str, list[tuple[str, int, str]]] = {}
    for c in gc.get_cities().values():
        cities.setdefault(_fold(c["name"]), []).append((c["countrycode"], int(c["population"] or 0), c.get("admin1code") or ""))
    return countries, cities, iso2


@dataclass
class GeoResult:
    is_us: bool | None
    countries: set = field(default_factory=set)  # resolved ISO2 codes, "US" included
    ambiguous: list = field(default_factory=list)  # place names we could not pin to one country
    is_global: bool = False
    us_excluded: bool = False  # "US excluded", "outside the US", "non-US"
    restricted_to: set = field(default_factory=set)  # "Canada only" -> {"CA"}
    hours_requirement: bool = False  # a working-hours / time-zone phrase was present (not eligibility)


def _phrase(text: str, words: list[str]) -> bool:
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text) for w in words)


def _city_country(name: str, hint: str | None) -> tuple[str | None, bool]:
    """-> (country, ambiguous). hint = ISO2 / US-state code that followed the city ("City, XX")."""
    _, cities, _ = _gaz()
    key = _fold(name)
    if key in CITY_ALIASES:
        return CITY_ALIASES[key], CITY_ALIASES[key] is None
    cands = cities.get(key)
    if not cands:
        return None, False
    if hint:
        for cc, _, admin in cands:
            if cc == hint:
                return cc, False
        if hint in US_STATES and any(cc == "US" and admin == hint for cc, _, admin in cands):
            return "US", False
        if hint in US_STATES and any(cc == "US" for cc, _, _ in cands):
            return "US", False
        if hint in CA_PROVINCES and any(cc == "CA" for cc, _, _ in cands):
            return "CA", False
    best: dict[str, int] = {}
    for cc, pop, _ in cands:
        best[cc] = max(best.get(cc, 0), pop)
    if len(best) == 1:
        return next(iter(best)), False
    ranked = sorted(best.items(), key=lambda kv: -kv[1])
    (top_cc, top_pop), (_, second_pop) = ranked[0], ranked[1]
    if top_pop >= 3 * second_pop:  # Paris (FR 2.1M vs US 25k) -> France; Cambridge / Vancouver stay ambiguous
        return top_cc, False
    return None, True


def _span_mask(low: str, pat: str) -> list[bool]:
    mask = [False] * len(low)
    for m in re.finditer(pat, low):
        for k in range(m.start(), m.end()):
            mask[k] = True
    return mask


CAP_PHRASE = re.compile(r"[A-ZÀ-Ý][\w'’.-]*(?:\s+(?:[A-ZÀ-Ý][\w'’.-]*|de|del|la|el|am|an|upon|on|of))*")


def resolve(location: str | None) -> GeoResult:
    res = GeoResult(None)
    if not location or not location.strip():
        return res
    text = re.sub(r"https?://\S+", " ", location)
    # 1. explicit exclusions and "X only" restrictions decide before anything else
    if US_EXCLUDED.search(text):
        res.us_excluded = True
        text = US_EXCLUDED.sub(" ", text)
    for m in ONLY.finditer(text):
        cc = _restriction_country(next(g for g in m.groups() if g))
        if cc:
            res.restricted_to.add(cc)
    # 2. working hours / time zones are not eligibility
    stripped = TZ_ABBR.sub(" ", HOURS_PHRASE.sub(" ", text))
    res.hours_requirement = stripped != text
    text = stripped
    countries, _, iso2 = _gaz()
    parts = [p for p in re.split(r"\s*\|\s*|;|\s+/\s+|\s+or\s+|\n", text) if p.strip()]
    us = non_us = False
    for part in parts:
        low = _fold(part)
        found: set[str] = set()
        if _phrase(low, US_REGION) or re.search(r"\bu\.s\.", low) or re.search(r"(?<![a-z])us(?![a-z])", low):
            found.add("US")
        # country, state and province names are blanked after matching so their words are not re-read as
        # cities ("Czech Republic" -> Republic, MO; "Ontario, Canada" -> Ontario, CA)
        masked = part
        named = ([(n, "US") for n in US_STATES.values()] + [(n, "CA") for n in CA_PROVINCES.values()]
                 + [(n, c) for n, c in countries.items() if len(n) >= 4 or n in COUNTRY_ALIASES])
        for name, code in named:
            pat = rf"(?<![a-z]){re.escape(name)}(?![a-z])"
            if re.search(pat, low):
                found.add(code)
                if len(masked) == len(low):
                    masked = "".join(" " if m else ch for ch, m in zip(masked, _span_mask(low, pat)))
        # (XX) or ", XX" codes
        for m in re.finditer(r"(?:\(|,\s*|\s)([A-Z]{2})(?=\)|\s|$|,|/)", part):
            c = m.group(1)
            before = part[: m.start()].strip(" ,(")
            city = re.split(r",", before)[-1].strip() if before else ""
            if c in US_STATES and m.group(0).lstrip().startswith(","):
                cc, _amb = _city_country(city, c) if city else ("US", False)
                found.add(cc or "US")
            elif c in CA_PROVINCES and m.group(0).lstrip().startswith(","):
                found.add("CA")
            elif c in iso2 and c not in ("US",) and m.group(0).startswith("("):
                found.add(c)
            elif c == "US":
                found.add("US")
        if _phrase(low, NON_US_REGION):
            found.add("XX")  # some non-US region
        if _phrase(low, GLOBAL):
            res.is_global = True
        # cities: capitalised phrases, longest first
        for m in CAP_PHRASE.finditer(masked):
            words = m.group(0).split()
            i = 0
            while i < len(words):
                hit = False
                for j in range(min(len(words), i + 3), i, -1):
                    name = " ".join(words[i:j]).strip(".,'’")
                    key = _fold(name)
                    if len(key) < 3 and key not in CITY_ALIASES or key in CITY_STOP or key in countries:
                        continue
                    after = masked[m.start() + len(" ".join(words[:j])):]
                    hm = re.match(r"\s*,\s*([A-Z]{2})\b", after)
                    cc, amb = _city_country(name, hm.group(1) if hm else None)
                    if cc or amb:
                        if cc:
                            if not (found - {"XX"}) or cc in found or "US" not in found:
                                found.add(cc)
                        elif not found:
                            res.ambiguous.append(name)
                        i, hit = j, True
                        break
                if not hit:
                    i += 1
        res.countries |= {c for c in found if c != "XX"}
        if "US" in found:
            us = True
        elif found:
            non_us = True
    if res.us_excluded or (res.restricted_to and "US" not in res.restricted_to):
        res.is_us = False  # explicit restriction/exclusion overrides incidental US references
        res.countries.discard("US")
    elif res.restricted_to:
        res.is_us = True
    elif us:
        res.is_us = True
    elif non_us and not res.is_global and not res.ambiguous:
        res.is_us = False
    return res
