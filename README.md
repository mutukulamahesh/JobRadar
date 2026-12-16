# Opportunity Radar

A personal, local multi-agent system that finds better-paying QA / SDET / AI-quality / AI-engineering / data-quality / DevOps jobs on two tracks:

- **Contract / C2C:** HN "Who is hiring?" posts, plus recruiter requirement emails and job alerts you drop into a folder. Rates, duration and arrangement (C2C, C2H, W-2) are parsed.
- **Full-time W-2:** official ATS boards (Greenhouse, Lever, Ashby) of YC startups, HN employers and H-1B sponsor employers, ranked with employer sponsorship history as context.

Everything runs on your machine: SQLite + DuckDB, a LangGraph supervisor workflow and a Streamlit dashboard. No paid service is required.

Design docs: [PROJECT_PLAN.md](PROJECT_PLAN.md) · [MULTI_AGENT_ARCHITECTURE.md](MULTI_AGENT_ARCHITECTURE.md) · [IMPLEMENTATION_CHECKLIST.md](IMPLEMENTATION_CHECKLIST.md) · [AGENTIC_AI_LEARNING_GUIDE.md](AGENTIC_AI_LEARNING_GUIDE.md) · [evals/README.md](evals/README.md)

## Setup (Windows, Python 3.12+)

```powershell
cd jobRadar
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt -c requirements.lock   # lock = exact tested versions
copy .env.example .env        # optional: SMTP / API keys later; never commit .env
```

**Proxies.** All HTTP goes through httpx, which honours the standard `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`
environment variables. SOCKS proxies work too (`HTTPS_PROXY=socks5://127.0.0.1:1080`) because `requirements.txt`
installs `httpx[socks]`. Without that extra, a SOCKS proxy in the environment makes every request fail with
"Using SOCKS proxy, but the 'socksio' package is not installed".

## Run

```powershell
scripts\start.bat     # background worker (every 5 min) + dashboard at http://localhost:8501 (bound to 127.0.0.1)
scripts\stop.bat      # stops both (by pid file only)
```

One-off and diagnostic commands:

```powershell
.venv\Scripts\python -m radar.cli run-once            # one full cycle in the foreground, prints each agent's result
.venv\Scripts\python -m radar.cli run-once --agents contract_discovery   # force specific agents
.venv\Scripts\python -m radar.cli status              # sources, last runs
.venv\Scripts\python -m radar.cli graph               # Mermaid diagram of the LangGraph workflow
.venv\Scripts\python -m evals.run                     # evaluations
.venv\Scripts\python -m pytest                        # tests (isolated temp data dir; no network)
```

## Feeding it data (what only you can do)

| Input | Where | Why it's manual |
|---|---|---|
| DOL LCA / PERM disclosure files (FY2024–FY2026, `.xlsx`) and the USCIS H-1B Employer Data Hub export | `data/gov/inbox/` (keep the original file names, e.g. `LCA_Disclosure_Data_FY2026_Q4.xlsx`) | dol.gov and uscis.gov block automated downloads (Akamai 403). The radar does not circumvent that. Download in your browser; the next cycle ingests them. Exact links are in **Settings → Government data**. |
| Recruiter requirement emails, job-alert emails | Save as `.eml` or `.txt` into `data/inbox/email/`, or paste on the **Contract/C2C** page | No scraping of LinkedIn, Dice or Indeed. Alerts arrive through your own inbox. IMAP is planned. |
| Resumes (PDF / DOCX) | **Settings → Resumes** | Only extracted skills are stored, never the resume text. Files stay out of Git. |
| SMTP for the daily digest email | `.env` (`RADAR_SMTP_*`) | Credentials. Until set, the digest is written to `data/digests/`. |

## Dashboard pages

All Opportunities (Home) · Contract/C2C · Full-Time · H-1B Sponsors · Startup Radar · Company Watchlist · Agent Operations · Agent Evaluation · Applications & Follow-ups · Settings. All numbers come from the database; nothing is demo data.

## Configuration

`config/radar.yaml` (roles, title excludes, rates, salaries, locations, ranking weights, schedules, notifications) and `config/skills.yaml` (skill taxonomy and default profiles). The **Settings** page writes overrides to `data/settings.override.yaml`, so no code changes are needed. Changing roles, skills or excludes automatically re-derives stored jobs on the next cycle.

## Troubleshooting

| Symptom | Check |
|---|---|
| Dashboard empty | Run `python -m radar.cli run-once` once; the first cycle takes ~1–4 minutes. |
| "Run now" does nothing | The worker must be running (`scripts\start.bat`; `data\worker.log`). Requests are picked up within ~10 s. |
| No H-1B sponsor data | `data/gov/inbox/` is empty → see Settings → Government data. A file "skipped" in that table means its name was not recognized. |
| Few contract jobs | Expected until you drop recruiter emails or alerts: public C2C sources are scarce and the big boards can't be scraped. |
| A board shows repeated 404s | Normal: companies retire boards. It's disabled automatically and listed under Agent Operations → Source health. |
| Port 8501 in use | `set RADAR_PORT=8502` before `scripts\start.bat`. |
| Want a clean slate | `scripts\stop.bat`, then delete `data\radar.db*` and `data\checkpoints.db*` (government Parquet files can stay). |

## Privacy and safety rules built in

- Secrets only in `.env`; `data/`, resumes, `.env`, `.eml` and databases are git-ignored. The repository is local only.
- Respects robots.txt, rate limits and an honest User-Agent; no CAPTCHA or access-control bypass.
- Job text and emails are treated as untrusted data, never as instructions.
- Nothing is ever sent or submitted automatically. Outreach drafts need your approval, and even then **you** send them.
- No duplicate applications (one application per job, enforced in the database).
- Immigration or legal questions are never answered automatically.
