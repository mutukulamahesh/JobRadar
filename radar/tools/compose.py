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


QA_TERM = re.compile(r"\b(sdet|qa|qe|quality|test(?:er|ing)?|automation)\b", re.I)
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
        if "/" in w.strip("/"):  # "QA/SDET", "AI/ML": each part on its own
            out.append("/".join(_title_case(x, all_words).strip() if x else x for x in w.split("/")))
            continue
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
    parts = re.split(r"\s+\|\|?\s+|\s+::\s+|\s*[–—]\s*|\s+-\s+(?=(?:remote|onsite|hybrid|local|immediate|urgent|\d)\b)",
                     t, maxsplit=1, flags=re.I)
    t = parts[0]
    if len(parts) > 1 and not QA_TERM.search(t) and QA_TERM.search(parts[1]):
        # "Software Developer – Expert / SDET- Software Developer Engineer Test": keep the testing role
        cut = [x for x in re.split(r"(?<=\w)-\s+|\s+\bin\b\s+(?=[A-Z])", parts[1]) if x.strip()]
        keep = next((x for x in cut if QA_TERM.search(x)), None)
        if keep and len(keep.split()) <= 5:
            t = f"{t} – {keep.strip()}"
    t = P_LOCATION_AFTER.split(t, maxsplit=1)[0]
    t = re.sub(r"\((?:\s*(?:100%\s*)?(?:remote|onsite|on-site|hybrid|local|contract|full[- ]time|c2c|w2)[^)]*)\)", " ", t, flags=re.I)
    t = re.sub(r"\[[^\]]*\]", " ", t)
    for _ in range(2):
        t = TITLE_PREFIX.sub("", t)
    t = re.sub(r"_+", " ", t)
    t = re.sub(r"(?<=\S)/ +(?=\S)|(?<=\S) +/(?=\S)", "/", t)  # "QA/ SDET" -> "QA/SDET" ("Lead / Test Lead" kept)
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


DEFAULT_SENTENCES = {
    "opening": ["I'm interested in the {title} position.", "I'd like to be considered for the {title} position.",
                "I'm writing about the {title} position."],
    "experience": ["I have experience in {skills}.", "My background includes {skills}."],
    "c2c": "I am interested in pursuing this opportunity on a C2C basis through my current employer.",
    "c2c_unknown": "Could you please confirm if C2C is an option for this position?",
    "h1b": "I am currently on H-1B and would require an H-1B transfer for a full-time opportunity.",
    "payroll_question": "Is this role directly with the end client, or on your company's payroll?",
    "location": "",
    "closing": ["Please find my resume attached. Let me know if we can connect to discuss the role.",
                "I've attached my resume. Let me know if we can connect to discuss the role."],
    "clarification_closing": ["Once you confirm, I can send my resume.", "If it is, I'm happy to share my resume."],
    "signature": "Thanks,",
}
# a full-time role offered by a staffing firm (the recruiter writes about "our client") ...
P_STAFFING = re.compile(r"\b(?:our|the|end|direct|your) client\b|\bclient\s*(?:name)?\s*:|\bimplementation partner\b|"
                        r"\bprime vendor\b|\bstaffing\b|\b(?:urgent |immediate )?requirement\b|\bsubmi(?:t|ssion)\b|"
                        r"\bfound your (?:profile|resume)\b|\bon behalf of\b|\bconsultants?\b", re.I)
# ... and the posting already says who the employer is
P_EMPLOYER_STATED = re.compile(
    r"\bdirect[- ]hire\b|\bdirectly with (?:the |our )?(?:end )?client\b|\b(?:client'?s?|our|on our|their) (?:payroll|w-?2)\b|"
    r"\b(?:fte|permanent employee) (?:with|of|at|on) (?:the |our |end )*client\b|"  # "full-time role with our client": ambiguous, ask
    r"\bemployee of (?:the|our) client\b|\bfull[- ]?time with us\b|\bw-?2 (?:with|on) (?:us|our)\b|\bcontract[- ]to[- ]hire\b|\bc2h\b",
    re.I)


def asks_payroll(job: dict) -> bool:
    """Full-time role through a staffing firm, the employer/payroll not stated: ask about it."""
    text = job.get("text") or ""
    return job.get("track") == "fulltime" and bool(P_STAFFING.search(text)) and not P_EMPLOYER_STATED.search(text)


P_ATTACHED = re.compile(r"\battach(?:ed|ing)?\b", re.I)
P_C2C_CLAIM = re.compile(r"\b(?:on a|through|via)\b[^.]{0,40}\bc2c\b|\bc2c basis\b", re.I)


def variants(sent: dict, key: str) -> list[str]:
    v = sent.get(key, DEFAULT_SENTENCES.get(key))
    items = [v] if isinstance(v, str) else list(v or [])
    return [x.strip() for x in items if x and x.strip()]


def pick(options: list[str], seed: str, avoid: str | None = None) -> str:
    """Deterministic choice (the same job always gets the same wording); skips a variant that repeats a word
    of `avoid` ("interested" twice) when another variant does not."""
    import hashlib

    if not options:
        return ""
    pool = options
    if avoid:
        words = {w for w in re.findall(r"[a-z']{6,}", avoid.lower())}
        clean = [o for o in options if not words & set(re.findall(r"[a-z']{6,}", o.lower()))]
        pool = clean or options
    return pool[int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(pool)]


def _fill(s: str, **kw) -> str:
    for k, v in kw.items():
        s = s.replace("{" + k + "}", v)
    return s


def _core_tokens(t: str) -> set[str]:
    t = re.sub(r"\bqe\b", "quality engineering", re.sub(r"\bsr\.?\b", "senior", (t or "").lower()))
    t = re.sub(r"\bsdet\b", "software development engineer test", t)
    return {w for w in re.findall(r"[a-z][a-z0-9+#]{1,}", t) if w not in SMALL_WORDS}


def title_status(job_title: str, subject: str | None, confirmed: str | None = None) -> tuple[str | None, str | None]:
    """-> (title for the email, problem). A problem sends the job to manual review (confirm the title)."""
    if confirmed and confirmed.strip():
        return confirmed.strip(), None
    from radar.tools.email_parse import clean_subject

    raw = title_from_subject(job_title or "", subject or "") or job_title or ""
    title = safe_title(raw)
    if not title:
        return None, "job title unclear (empty, very long, or contains links): confirm the title"
    if not ROLE_NOUN.search(title) and not QA_TERM.search(title):
        return title, f"job title “{title}” names no role: confirm the title"
    if subject:
        st = clean_title(clean_subject(re.sub(r"^\s*((re|fwd?|fw)\s*:\s*)+", "", subject, flags=re.I)))
        if st and ROLE_NOUN.search(st) and st.lower() != title.lower():
            a, b = _core_tokens(title), _core_tokens(st)
            if a and b and len(a & b) / len(a | b) < 0.34 and not (a <= b or b <= a):
                return title, f"the subject says “{st}” but the posting says “{title}”: confirm the title"
    return title, None


def compose(job: dict, resume: dict | None, recipient: dict, cfg: dict) -> dict:
    """job: id, title, track, arrangement, c2c_status, sponsorship_status, workplace, is_dfw, mail_meta, matched,
    confirmed_title. resume: {id, label, skills} or None. recipient: {email, name}.
    -> {subject, body, checks, ok, skills_used, asks, title_used, attach_resume, title_problem}

    Contract with C2C not stated: a short clarification question, no resume attached (you can attach it).
    C2C confirmed / full-time: the selected resume is attached."""
    a = cfg.get("application") or {}
    sent = {**DEFAULT_SENTENCES, **(a.get("sentences") or {})}
    name = (a.get("sender_name") or "").strip()
    phone = (a.get("phone") or "").strip()
    meta = job.get("mail_meta") or {}
    title, title_problem = title_status(job.get("title") or "", meta.get("subject"), job.get("confirmed_title"))
    seed = f"{job.get('id') or job.get('title')}"
    hello = first_name(recipient.get("name"))
    lines = [f"Hi {hello}," if hello else "Hello,", ""]

    asks, attach, eligibility = None, True, ""
    if job.get("track") == "contract":
        if job.get("c2c_status") in ("confirmed", "conditional") or job.get("arrangement") == "c2c":
            eligibility = sent.get("c2c") or ""
        else:
            eligibility, asks, attach = sent.get("c2c_unknown") or "", "c2c", False
    else:
        eligibility = sent.get("h1b") or ""
        if asks_payroll(job) and (sent.get("payroll_question") or "").strip():
            eligibility = f"{eligibility} {sent['payroll_question'].strip()}".strip()
    opening = _fill(pick(variants(sent, "opening"), seed + "o", avoid=eligibility), title=title or "this")
    if not title:
        opening = re.sub(r"\bthe this position\b", "this position", opening)
    skills = pick_skills(job.get("matched") or [], (resume or {}).get("skills") or [])
    p1 = [opening]
    if skills:
        p1.append(_fill(pick(variants(sent, "experience"), seed + "e"), skills=join_words([skill_label(s) for s in skills])))
    lines.append(" ".join(p1))
    p2 = []
    loc = (sent.get("location") or "").strip()
    if loc and job.get("workplace") in ("onsite", "hybrid") and job.get("is_dfw"):
        p2.append(loc)  # before a question, so the email ends on the question
    if eligibility:
        p2.append(eligibility)
    if p2:
        lines += ["", " ".join(p2)]
    closing = pick(variants(sent, "closing" if attach else "clarification_closing"), seed + "c")
    sig = sent.get("signature") or "Thanks,"
    sig = (sig[0] if isinstance(sig, list) and sig else sig).strip()
    lines += ["", closing, "", sig]
    if name:
        lines.append(name)
    if phone:
        lines.append(phone)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines).strip() + "\n")
    checks = check_body(body, skills, resume, cfg, name, attach=attach, c2c_ok=asks is None and job.get("track") == "contract")
    if title_problem:
        checks["title"] = {"ok": False, "detail": title_problem}
    return {"subject": subject_for(job, title), "body": body, "checks": checks, "ok": all(c["ok"] for c in checks.values()),
            "skills_used": skills, "asks": asks, "title_used": title, "attach_resume": attach, "title_problem": title_problem}


def check_body(body: str, skills: list[str], resume: dict | None, cfg: dict, name: str, attach: bool = True,
               c2c_ok: bool = False) -> dict:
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
        "attachment_matches_text": {"ok": bool(P_ATTACHED.search(text)) == attach,
                                    "detail": ("resume attached" if attach else "no attachment (clarification first)")
                                    if bool(P_ATTACHED.search(text)) == attach else
                                    ("the text says a resume is attached but none will be" if not attach else
                                     "a resume will be attached but the text does not say so")},
        "no_unverified_c2c_claim": {"ok": c2c_ok or not P_C2C_CLAIM.search(text),
                                    "detail": "ok" if c2c_ok or not P_C2C_CLAIM.search(text) else
                                    "the text offers C2C but the posting does not confirm it"},
    }
