"""QA relevance (Phase 1): is this a software-testing role, judged by title, responsibilities and skills?

Deterministic and explainable. Testing work often sits under other titles ("Software Engineer, Quality",
"Automation Engineer", consulting titles), so a title is not the only signal; hardware / physical test roles
("Propulsion Test Engineer") are not software QA even though their titles say "test".

qa_class:
  qa          software QA / test / SDET / automation role
  ai_quality  QA of AI systems (LLM evaluation, agentic AI testing)
  uncertain   some testing signals but not enough to be sure -> shown, labelled, manual review
  non_qa      AI development, DevOps, hardware testing, unrelated -> hidden from the default feed (kept)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

QA_FAMILIES = {"qa_architecture", "ai_quality", "data_quality"}
GENERIC_AUTOMATION = re.compile(r"\bautomation\s+(engineer|developer|specialist|consultant)\b", re.I)
GENERIC_QUALITY = re.compile(r"^\W*(senior\s+|sr\.?\s+|lead\s+|staff\s+)?(quality|test)\s+engineer\b(\s+(i{1,3}|[1-3]))?[\W\d]*$", re.I)
SOFTWARE_TITLE = re.compile(r"\b(software|sdet|automation|qa|api|web|mobile|cloud|data|platform|app|application)\b", re.I)
AI_TITLE = re.compile(r"\b(ai|llm|genai|agentic|ml|model|eval\w*)\b", re.I)
NON_QA_LABELS = {"ai_engineering": "AI development role", "devops": "DevOps / platform role"}


@dataclass
class QAResult:
    qa_class: str
    family: str | None  # role family to store (QA roles under other titles get a QA family)
    reasons: list[str] = field(default_factory=list)


@lru_cache(maxsize=4)
def _compiled(hardware: str, resp: tuple, context: str) -> tuple[re.Pattern, list[re.Pattern], re.Pattern]:
    return re.compile(hardware, re.I), [re.compile(p, re.I) for p in resp], re.compile(context, re.I)


def _cfg(cfg: dict) -> dict:
    q = cfg.get("qa_relevance") or {}
    return {
        "hardware": q.get("hardware_titles") or r"\b(propulsion|avionics|mechanical|electrical|hardware)\b",
        "context": q.get("hardware_context") or r"\b(rockets?|aerospace|manufacturing)\b",
        "testing_skills": set(q.get("testing_skills") or []),
        "resp": tuple(q.get("responsibilities") or ()),
        "ai": set(q.get("ai_testing_signals") or []),
        "min": int(q.get("other_title_min_signals", 4)),
        "review": int(q.get("other_title_review_signals", 2)),
    }


def signals(title: str, description: str, skills: list[str] | None, cfg: dict) -> dict:
    c = _cfg(cfg)
    hw, resp, ctxp = _compiled(c["hardware"], c["resp"], c["context"])
    text = f"{title}\n{description or ''}"
    test_skills = sorted(set(skills or []) & c["testing_skills"])
    resp_hits = []
    for p in resp:
        m = p.search(text)
        if m:
            resp_hits.append(m.group(0)[:60])
    return {"testing_skills": test_skills, "responsibilities": resp_hits,
            "ai": sorted(set(skills or []) & c["ai"]), "hardware_title": bool(hw.search(title or "")),
            "hardware_context": (lambda m: m.group(0) if m else None)(ctxp.search(description or "")),
            "count": len(test_skills) + len(resp_hits)}


def classify(title: str, description: str, skills: list[str] | None, role_family: str | None, cfg: dict) -> QAResult:
    c = _cfg(cfg)
    sig = signals(title, description, skills, cfg)
    n, why = sig["count"], []
    if sig["testing_skills"]:
        why.append("testing skills: " + ", ".join(sig["testing_skills"][:6]))
    if sig["responsibilities"]:
        why.append("testing responsibilities: " + "; ".join(f"“{r}”" for r in sig["responsibilities"][:3]))
    # QA of AI systems: an AI-quality title, or AI terms in the title plus testing, or LLM evaluation work
    ai_test = role_family == "ai_quality" or (bool(sig["ai"]) and (bool(AI_TITLE.search(title or "")) or "llm_evaluation" in sig["ai"]))

    # 1. hardware / physical test titles: not software QA unless the description is clearly software testing
    if sig["hardware_title"] and role_family in QA_FAMILIES | {None}:
        if len(sig["testing_skills"]) >= 3:
            return QAResult("uncertain", role_family or "qa_architecture",
                            [f"hardware-style title “{title.strip()[:60]}” but software testing skills", *why])
        return QAResult("non_qa", role_family, [f"hardware / physical testing title: “{title.strip()[:60]}”"])

    # 2. the title itself is a QA / test role
    if role_family in QA_FAMILIES:
        generic = role_family == "qa_architecture" and not SOFTWARE_TITLE.search(title or "")
        if generic and sig["hardware_context"] and len(sig["testing_skills"]) < 2:
            return QAResult("non_qa", role_family, [f"generic title “{title.strip()[:60]}” at a hardware / manufacturing "
                                                    f"employer (“{sig['hardware_context']}”), no software testing skills"])
        if role_family == "qa_architecture" and GENERIC_QUALITY.search(title or "") and n == 0:
            return QAResult("uncertain", role_family, [f"generic title “{title.strip()[:60]}” with no software testing "
                                                       "skills or responsibilities in the description"])
        cls = "ai_quality" if role_family == "ai_quality" else "qa"
        return QAResult(cls, role_family, [f"QA title: “{title.strip()[:60]}”", *why])

    # 3. generic "Automation Engineer": QA only when the description is about testing
    if GENERIC_AUTOMATION.search(title or "") and role_family != "devops":
        if n >= 2:
            return QAResult("ai_quality" if ai_test else "qa", "ai_quality" if ai_test else "qa_architecture",
                            [f"automation title with testing work: “{title.strip()[:60]}”", *why])
        return QAResult("uncertain" if n == 1 else "non_qa", role_family,
                        [f"automation title without clear testing work: “{title.strip()[:60]}”", *why])

    # 4. other titles: testing responsibilities can still make it a QA role
    if n >= c["min"] and sig["responsibilities"]:
        fam = "ai_quality" if ai_test else "qa_architecture"
        return QAResult("ai_quality" if ai_test else "qa", fam,
                        [f"testing responsibilities under the title “{title.strip()[:60]}”", *why])
    if n >= c["review"]:
        return QAResult("uncertain", role_family, [f"some testing signals under “{title.strip()[:60]}”", *why])
    label = NON_QA_LABELS.get(role_family or "", "no testing responsibilities found")
    return QAResult("non_qa", role_family, [label])


def active_classes(cfg: dict) -> list[str]:
    sp = cfg.get("search_profiles") or {}
    prof = (sp.get("profiles") or {}).get(sp.get("active") or "qa_focus") or {}
    return list(prof.get("qa_classes") or ["qa", "ai_quality", "uncertain"])


def feed_clause(cfg: dict):
    """SQLAlchemy filter for the active search profile (used by feeds and alerts); unclassified jobs stay visible."""
    from sqlalchemy import or_

    from radar.models import Job

    return or_(Job.qa_class.is_(None), Job.qa_class.in_(active_classes(cfg)))
