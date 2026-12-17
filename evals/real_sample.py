"""E-01: build an independent evaluation set from REAL stored postings, with personal data removed.

    python -m evals.real_sample --n 80            # writes data/evals/real_postings.jsonl (never committed)

* Stratified by source x track, so email/HN/ATS and contract/full-time are all represented.
* Redaction: e-mail addresses, phone numbers, every URL (replaced by its host), known contact names, and
  the signature block after a sign-off ("Thanks,", "Regards," ...). Company names are kept (employers, not people).
* Blind: the file holds only the redacted text: no parser output, scores or statuses, so labelling on the
  "Label real postings" page is not anchored by what the code predicted.
* Labels go to data/evals/real_labels.jsonl; the `real_labelled` suite compares the parsers against them.

Honesty note: labels count as independent only when a person writes them on that page. Labels produced
by an AI assistant are not independent of a parser written by the same assistant and must not be reported as such.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from radar.config import DATA_DIR  # noqa: E402

OUT_DIR = DATA_DIR / "evals"
POSTINGS = OUT_DIR / "real_postings.jsonl"
LABELS = OUT_DIR / "real_labels.jsonl"
MAX_CHARS = 4000

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# HN-style obfuscation: "jane (at) acme (dot) com", "jane [at] acme.com", "jane at acme dot com"
OBF_EMAIL = re.compile(r"[\w.+-]+\s*(?:\[at\]|\(at\)|\{at\}|\s+at\s+)\s*[\w-]+(?:(?:\.(?=\w)|\s*(?:\[dot\]|\(dot\)|\{dot\})\s*|\s+dot\s+)[\w-]+)+", re.I)
OBF_STRICT = re.compile(r"\[at\]|\(at\)|\{at\}|\bdot\b|\.(?:com|io|ai|co|org|net|dev|app|tech|us|me)$", re.I)
PHONE = re.compile(r"(?<!\w)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?:\s*(?:x|ext\.?)\s*\d{1,5})?(?!\w)")
URL = re.compile(r"\bhttps?://([^/\s<>\"')]+)[^\s<>\"')]*", re.I)
SIGNOFF = re.compile(r"(?im)^[ \t]*(thanks|thank you|regards|best regards|best|sincerely|cheers|warm regards)[ \t]*[,!.]?[ \t]*$")


def _redact_obfuscated(t: str) -> str:
    """Overlapping scan: in "email at jane.doe at acme.com" the first candidate ("email at jane.doe") is not an
    address, so the search resumes at the next word instead of skipping past it."""
    out, pos = [], 0
    while (m := OBF_EMAIL.search(t, pos)) is not None:
        if OBF_STRICT.search(m.group(0)):
            out.append(t[pos:m.start()] + "[email]")
            pos = m.end()
        else:
            nxt = re.search(r"\s+", t[m.start():])  # retry from the next word
            step = m.start() + (nxt.end() if nxt else len(t) - m.start())
            out.append(t[pos:step])
            pos = step
    return "".join(out) + t[pos:]


def redact(text: str, names: list[str] | None = None) -> str:
    t = text or ""
    m = SIGNOFF.search(t)
    if m:  # everything after a sign-off line is a signature: name, title, phone, address
        t = t[:m.end()] + "\n[signature removed]"
    t = EMAIL.sub("[email]", t)
    t = _redact_obfuscated(t)
    t = URL.sub(lambda mm: f"[link: {mm.group(1).lower().split('@')[-1]}]", t)
    t = PHONE.sub("[phone]", t)
    for n in sorted({n.strip() for n in names or [] if n and len(n.strip()) >= 3}, key=len, reverse=True):
        t = re.sub(re.escape(n), "[name]", t, flags=re.I)
        for part in n.split():
            if len(part) >= 3:
                t = re.sub(rf"\b{re.escape(part)}\b", "[name]", t)
    return t[:MAX_CHARS]


def sample(n: int, seed: int = 7) -> list[dict]:
    from sqlalchemy import select

    from radar.db import session_scope
    from radar.models import Job

    with session_scope() as s:
        jobs = [j for j in s.scalars(select(Job).where(Job.is_primary.is_(True))) if (j.description_text or "").strip()]
        strata: dict[tuple, list] = defaultdict(list)
        for j in jobs:
            strata[(j.source if j.source in ("email", "hn") else "ats", j.track)].append(j)
        rng = random.Random(seed)
        for v in strata.values():
            rng.shuffle(v)
        picked, keys = [], sorted(strata)
        while len(picked) < n and any(strata[k] for k in keys):  # round-robin across strata
            for k in keys:
                if strata[k] and len(picked) < n:
                    picked.append(strata[k].pop())
        out = []
        for j in picked:
            names = [j.contact_name] if j.contact_name else []
            rid = "r-" + hashlib.sha256(f"{j.source}|{j.external_id}".encode()).hexdigest()[:10]
            out.append({"id": rid, "source": j.source if j.source in ("email", "hn") else "ats",
                        "title": redact(j.title, names)[:300], "company": j.company_name, "location": j.location,
                        "text": redact(j.description_text, names)})
        return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sample + redact real postings for blind labelling")
    ap.add_argument("--n", type=int, default=80)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--force", action="store_true", help="replace an existing sample (labels are kept by id)")
    a = ap.parse_args(argv)
    if POSTINGS.exists() and not a.force:
        print(f"{POSTINGS} exists; use --force to resample")
        return 1
    rows = sample(a.n, a.seed)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    POSTINGS.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    by = defaultdict(int)
    for r in rows:
        by[r["source"]] += 1
    print(f"wrote {len(rows)} redacted postings to {POSTINGS} ({dict(by)}); label them on the 'Label real postings' page")
    return 0


def load_postings() -> list[dict]:
    p = DATA_DIR / "evals" / "real_postings.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def load_labels() -> dict[str, dict]:
    """Latest label per posting id."""
    p = DATA_DIR / "evals" / "real_labels.jsonl"
    out: dict[str, dict] = {}
    if p.exists():
        for x in p.read_text(encoding="utf-8").splitlines():
            if x.strip():
                r = json.loads(x)
                out[r["id"]] = r
    return out


def save_label(label: dict) -> None:
    p = DATA_DIR / "evals" / "real_labels.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(label) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
