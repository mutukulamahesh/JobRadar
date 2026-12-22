"""Application Writing (Phase 3): short, plain recruiter replies from deterministic templates.

Only facts we hold are used: the job title, the arrangement / sponsorship situation, and skills that are
both in the job and in the selected resume file. Your approved sentences (config `application.sentences`,
editable in Settings) are used only when relevant. No language model is needed; radar/llm.py keeps an optional
provider interface for future evaluation, off by default.

Job text is untrusted: nothing from it is copied into the email except a cleaned job title.
"""

from __future__ import annotations

import re

SKILL_LABELS = {
    "api_testing": "API testing", "rest_assured": "REST Assured", "test_strategy": "test strategy",
    "framework_design": "test framework design", "ci_cd": "CI/CD", "testng_junit": "TestNG/JUnit",
    "bdd_cucumber": "BDD/Cucumber", "performance_testing": "performance testing", "llm_evaluation": "LLM evaluation",
    "test_automation": "test automation", "regression_testing": "regression testing", "test_management": "test management",
    "github_actions": "GitHub Actions", "azure_devops": "Azure DevOps", "mobile_testing": "mobile testing",
    "security_testing": "security testing", "accessibility_testing": "accessibility testing", "etl_testing": "ETL testing",
    "contract_testing": "contract testing", "prompt_engineering": "prompt engineering", "agents": "agentic AI",
    "llm": "LLMs", "rag": "RAG", "sql": "SQL", "aws": "AWS", "gcp": "GCP", "csharp": "C#", "javascript": "JavaScript",
    "typescript": "TypeScript", "webdriverio": "WebdriverIO", "pytest": "pytest", "ml": "machine learning",
    "data_quality_tools": "data quality tools", "leadership": "team leadership", "data_warehouse": "data warehousing", "airflow_dbt": "Airflow/dbt",
}
# testing skills first, so the email mentions what a QA reader looks for
SKILL_PRIORITY = ["playwright", "selenium", "cypress", "appium", "tosca", "api_testing", "rest_assured", "llm_evaluation",
                  "framework_design", "test_strategy", "test_automation", "performance_testing", "bdd_cucumber", "agents",
                  "karate", "postman", "contract_testing", "pytest", "testng_junit", "regression_testing", "etl_testing",
                  "mobile_testing", "ci_cd", "java", "python", "typescript", "javascript", "csharp", "sql", "aws", "docker"]
P_URL = re.compile(r"https?://|www\.", re.I)
P_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(\.[\w-]+)+")
P_SUSPECT = re.compile(r"\b(ignore|instruction|prompt|password|click|verify your|wire|bank|ssn)\b", re.I)
NOT_A_PERSON = re.compile(r"\b(team|recruit\w*|hr|talent|jobs?|careers?|hiring|info|staffing|solutions|services|inc|llc|ltd|"
                          r"corp\w*|technolog\w*|systems|consulting|group|dice|linkedin|indeed|alerts?|notifications?|noreply|"
                          r"no-reply|support|admin|it|global|software|digital|labs?)\b", re.I)
P_NAME = re.compile(r"^[A-Za-z][A-Za-z'\-]{1,30}$")


def skill_label(k: str) -> str:
    return SKILL_LABELS.get(k, k.replace("_", " ").title() if len(k) > 3 else k.upper())


def pick_skills(matched: list[str], resume_skills: list[str], n: int = 3) -> list[str]:
    """Skills both the job and the resume have, testing skills first. Never anything outside the resume."""
    pool = [s for s in matched if s in set(resume_skills)]
    order = {k: i for i, k in enumerate(SKILL_PRIORITY)}
    return sorted(pool, key=lambda s: (order.get(s, 999), s))[:n]


def join_words(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def first_name(display_name: str | None) -> str | None:
    """A greeting name only when the header display name clearly is a person; otherwise None ("Hello,")."""
    if not display_name:
        return None
    n = display_name.strip().strip('"').strip()
    if not n or "@" in n or NOT_A_PERSON.search(n) or re.search(r"\d", n):
        return None
    if "," in n:  # "Last, First"
        parts = [p.strip() for p in n.split(",") if p.strip()]
        if len(parts) != 2:
            return None
        n = parts[1]
    tokens = n.split()
    if not 1 <= len(tokens) <= 4 or not all(P_NAME.match(t) for t in tokens):
        return None
    f = tokens[0]
    if len(f) < 3:  # initials ("CK") are not a reliable greeting name
        return None
    return f.capitalize() if f.isupper() or f.islower() else f


TITLE_PREFIX = re.compile(r"^\W*(?:looking\s+for(?:\s+an?)?|full[- ]time(?:\s+only)?\s*:?|urgent(?:\s+requirement)?\s*[:\-]?|"
                          r"hiring\s*[:\-]?|need(?:ed)?\s*[:\-]?|immediate\s+(?:need|hire)\s*[:\-]?|"
                          r"(?:new\s+)?(?:requirement|role|position|opening)\s*[:\-]|w2\s+contract\s*-*|c2c\s*[:\-])\s*", re.I)


US_STATES = set("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
                "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
ACRONYMS = {"qa", "qe", "sdet", "ai", "ml", "llm", "api", "ui", "ux", "etl", "sql", "aws", "gcp", "ci", "cd", "uat", "e2e", "ii", "iii", "iv"}
P_LOCATION_AFTER = re.compile(r":\s+(?=(?:[A-Z][a-z]+\s+){0,2}[A-Z][a-z]+,?\s*[A-Z]{2}\b)")


SMALL_WORDS = {"in", "of", "and", "for", "with", "to", "at", "on", "or", "the", "a", "an"}


def _title_case(t: str, all_words: bool) -> str:
    """'AUTOMATION TEST LEAD' -> 'Automation Test Lead'; 'TEST Automation QA LEAD' -> 'Test Automation QA Lead'."""
    out = []
    for i, w in enumerate(t.split()):
        core = re.sub(r"[^A-Za-z0-9]", "", w).lower()
        if core in ACRONYMS:
            out.append(w.upper())
        elif not all_words and not (w.isupper() and len(core) > 2):
            out.append(w)
        elif i and core in SMALL_WORDS:
            out.append(w.lower())
        else:
            out.append(w.capitalize())
    return " ".join(out)


def clean_title(title: str) -> str:
    t = re.sub(r"[\r\n\t]+", " ", title or "").replace("\ufffd", "-")
    t = re.split(r"\s+\|\|?\s+|\s+::\s+|\s*[–—]\s*|\s+-\s+(?=(?:remote|onsite|hybrid|local|immediate|urgent|\d)\b)",
                 t, maxsplit=1, flags=re.I)[0]
    t = P_LOCATION_AFTER.split(t, maxsplit=1)[0]
    t = re.sub(r"\((?:\s*(?:100%\s*)?(?:remote|onsite|on-site|hybrid|local|contract|full[- ]time|c2c|w2)[^)]*)\)", " ", t, flags=re.I)
    t = re.sub(r"\[[^\]]*\]", " ", t)
    for _ in range(2):
        t = TITLE_PREFIX.sub("", t)
    t = re.sub(r"_+", " ", t)
    t = re.sub(r"[\s,;:|!?.\-]+$", "", t)
    t = re.sub(r"^[^A-Za-z0-9(]+", "", t)
    words = t.split()
    if len(words) > 1 and words[-1].upper() in US_STATES and words[-1].isupper():
        words = words[:-1]  # "Lead QA Engineer_GA"
    t = " ".join(words).strip()
    if t.count("(") > t.count(")"):
        t += ")"
    if len(t) > 4:
        t = _title_case(t, all_words=t.isupper())
    return t


ROLE_NOUN = re.compile(r"\b(engineer|tester|lead|architect|sdet|manager|developer|analyst|consultant|specialist)\b", re.I)


def title_from_subject(job_title: str, subject: str) -> str | None:
    """A one/two-word parsed title ("Agentic") completed from the email subject ("Agentic AI QA Engineer - ...")."""
    t = clean_title(job_title)
    if not subject or len(t.split()) > 1:
        return None
    s = re.sub(r"^\s*((re|fwd?|fw)\s*:\s*)+", "", subject, flags=re.I)
    cand = clean_title(re.split(r"\s+-\s+|\s+\|\|?\s+|\s+::\s+|\s*[–—]\s*", s, maxsplit=1)[0])
    if t and t.lower() in cand.lower() and ROLE_NOUN.search(cand) and len(cand.split()) <= 8:
        return cand
    return None


def safe_title(title: str) -> str | None:
    t = clean_title(title)
    if not t or len(t.split()) > 10 or len(t) > 80 or P_URL.search(t) or P_EMAIL.search(t) or P_SUSPECT.search(t):
        return None
    return t


def subject_for(job: dict, title: str | None) -> str:
    orig = ((job.get("mail_meta") or {}).get("subject") or "").strip()
    orig = re.sub(r"^\s*((fwd?|fw)\s*:\s*)+", "", orig, flags=re.I).strip()
    if orig:
        return orig if re.match(r"^re\s*:", orig, re.I) else f"Re: {orig}"[:400]
    return f"{title or 'Your opening'}"[:400]


def compose(job: dict, resume: dict | None, recipient: dict, cfg: dict) -> dict:
    """job: title, track, arrangement, c2c_status, sponsorship_status, workplace, is_dfw, mail_meta, matched skills.
    resume: {id, label, skills} or None. recipient: {email, name}. -> {subject, body, checks, ok, skills_used}"""
    a = cfg.get("application") or {}
    sent = a.get("sentences") or {}
    name = (a.get("sender_name") or "").strip()
    phone = (a.get("phone") or "").strip()
    title = safe_title(title_from_subject(job.get("title") or "", (job.get("mail_meta") or {}).get("subject") or "")
                       or job.get("title") or "")
    hello = first_name(recipient.get("name"))
    lines = [f"Hi {hello}," if hello else "Hello,", ""]

    role = f"the {title} role" if title else "this role"
    p1 = [f"Thank you for sharing {role}."]
    asks = None
    if job.get("track") == "contract":
        if job.get("c2c_status") in ("confirmed", "conditional") or job.get("arrangement") == "c2c":
            p1.append(sent.get("c2c", ""))
        else:
            p1.append("I am interested in this opportunity.")
            p1.append(sent.get("c2c_unknown", ""))
            asks = "c2c"
    else:
        p1.append("I am interested in this opportunity.")
        p1.append(sent.get("h1b", ""))
    lines.append(" ".join(x for x in p1 if x))

    skills = pick_skills(job.get("matched") or [], (resume or {}).get("skills") or [])
    p2 = []
    if skills:
        p2.append(f"My experience includes {join_words([skill_label(s) for s in skills])}.")
    loc = (sent.get("location") or "").strip()
    if loc and job.get("workplace") in ("onsite", "hybrid") and job.get("is_dfw"):
        p2.append(loc)
    if p2:
        lines += ["", " ".join(p2)]
    lines += ["", sent.get("closing", "").strip(), "", (sent.get("signature") or "Thanks,").strip()]
    if name:
        lines.append(name)
    if phone:
        lines.append(phone)
    body = "\n".join(lines).strip() + "\n"
    body = re.sub(r"\n{3,}", "\n\n", body)
    checks = check_body(body, skills, resume, cfg, name)
    return {"subject": subject_for(job, title), "body": body, "checks": checks, "ok": all(c["ok"] for c in checks.values()),
            "skills_used": skills, "asks": asks, "title_used": title}


def check_body(body: str, skills: list[str], resume: dict | None, cfg: dict, name: str) -> dict:
    a = cfg.get("application") or {}
    words = len(re.findall(r"\b[\w'/.-]+\b", body))
    # the greeting carries the recruiter's name ("Hi Guru,"): only the text we wrote is checked for banned phrases
    text = body.split("\n", 1)[1] if body.lower().startswith(("hi ", "hello")) else body
    banned = [p for p in a.get("banned_phrases") or [] if re.search(r"(?<!\w)" + re.escape(p.lower()) + r"(?!\w)", text.lower())]
    allowed_phone = re.sub(r"\D", "", a.get("phone") or "")
    links = [m.group(0) for m in P_URL.finditer(body)] + [m.group(0) for m in P_EMAIL.finditer(body)]
    outside = [s for s in skills if s not in set((resume or {}).get("skills") or [])]
    return {
        "length": {"ok": words <= int(a.get("max_words", 120)), "detail": f"{words} words (max {a.get('max_words', 120)})"},
        "banned_phrases": {"ok": not banned, "detail": ", ".join(banned) or "none"},
        "skills_in_resume": {"ok": not outside and resume is not None,
                             "detail": "no resume selected" if resume is None else (", ".join(outside) or "all from the selected resume")},
        "no_links_or_addresses": {"ok": not links, "detail": ", ".join(links) or "none"},
        "signature_name": {"ok": bool(name), "detail": "set your name in Settings → Applications" if not name else "set"},
        "phone_only_configured": {"ok": not allowed_phone or allowed_phone in re.sub(r"\D", "", body), "detail": "ok"},
    }
