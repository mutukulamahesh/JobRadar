"""Source coverage (C-01): is every source actually being read, and is it producing actionable jobs?

One row per source, computed from stored state only (no network): last successful sync, errors, what was
read, what it produced, and what is still pending. Used by the Source Coverage dashboard page."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from radar.db import get_engine
from radar.models import utcnow

# job.source / message_ref patterns that belong to each source
JOB_FILTERS = {
    "hn_hiring": "source = 'hn'",
    "gmail": "source = 'email' AND message_ref LIKE 'gmail:%'",
    "outlook": "source = 'email' AND message_ref LIKE 'outlook:%'",
    "email_inbox": "source = 'email' AND (message_ref IS NULL OR (message_ref NOT LIKE 'gmail:%' AND message_ref NOT LIKE 'outlook:%'))",
}
LABELS = {"yc": "YC startups (companies)", "hn_hiring": "HN Who is hiring", "gmail": "Gmail", "outlook": "Outlook",
          "email_inbox": "Email drop folder (.eml)", "gov_inbox": "DOL/USCIS files (sponsors)"}
MAIL = ("gmail", "outlook")


def _rows(sql: str, **p) -> list[dict]:
    with get_engine().connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), p)]


def _job_stats(where: str, since) -> dict:
    r = _rows(f"""SELECT count(*) FILTER (WHERE first_seen_at >= :since) AS discovered_7d,
                         count(*) FILTER (WHERE status = 'open' AND is_primary AND role_family IS NOT NULL) AS relevant_open,
                         count(*) FILTER (WHERE status = 'open' AND is_primary AND role_family IS NOT NULL
                                          AND c2c_status = 'confirmed') AS c2c_confirmed,
                         count(*) FILTER (WHERE status = 'open' AND is_primary AND role_family IS NOT NULL
                                          AND availability = 'open_confirmed') AS open_confirmed,
                         max(first_seen_at) AS newest_job
                  FROM job WHERE {where}""", since=since)[0]
    return r


def _mail_read_7d(since) -> dict[str, int]:
    """Messages read per mailbox over 7 days, from the email agent's run metrics (counts only, no content)."""
    out = {k: 0 for k in MAIL}
    for r in _rows("SELECT output_summary FROM agent_run WHERE agent = 'email_discovery' AND started_at >= :since", since=since):
        o = r["output_summary"]
        if isinstance(o, str):
            import json

            o = json.loads(o or "{}")
        for k in MAIL:
            out[k] += int(((o or {}).get("metrics") or {}).get(k, {}).get("messages", 0) or 0)
    return out


def source_coverage(cfg: dict) -> list[dict]:
    since = utcnow() - timedelta(days=7)
    states = {r["key"]: r for r in _rows("SELECT * FROM source_state")}
    read = _mail_read_7d(since)
    rows = []
    for key in ("gmail", "outlook", "hn_hiring", "email_inbox", "yc", "gov_inbox"):
        sc = (cfg.get("sources") or {}).get(key, {})
        st = states.get(key) or {}
        cur = st.get("cursor") or {}
        if isinstance(cur, str):
            import json

            cur = json.loads(cur or "{}")
        row = {"source": LABELS[key], "key": key, "enabled": bool(sc.get("enabled", False)),
               "last_success_at": st.get("last_success_at"), "last_run_at": st.get("last_run_at"),
               "consecutive_failures": st.get("consecutive_failures") or 0, "last_error": st.get("last_error"),
               "messages_listed": None, "messages_read_7d": None, "backlog": None,
               "discovered_7d": None, "relevant_open": None, "c2c_confirmed": None, "open_confirmed": None}
        if key in MAIL:
            row.update(messages_listed=cur.get("last_listed"), messages_read_7d=read[key], backlog=cur.get("backlog") or 0)
            sel = sc.get("labels") if key == "gmail" else sc.get("folders")
            row["scope"] = ("all mail (query)" if key == "gmail" and sc.get("search_all_mail") else ", ".join(sel or []) or "none selected")
        if key in JOB_FILTERS:
            row.update(_job_stats(JOB_FILTERS[key], since))
        rows.append(row)
    for b in _rows("""SELECT ats, count(*) AS boards, count(*) FILTER (WHERE enabled) AS enabled_boards,
                             max(last_success_at) AS last_success_at, max(last_polled_at) AS last_run_at,
                             count(*) FILTER (WHERE consecutive_failures > 0) AS failing,
                             count(*) FILTER (WHERE enabled AND next_poll_at <= :now) AS due,
                             max(last_error) AS last_error
                      FROM career_board WHERE validation_status != 'rejected' GROUP BY ats""", now=utcnow()):
        row = {"source": f"Career boards: {b['ats']} ({b['enabled_boards']} of {b['boards']} enabled)", "key": f"ats:{b['ats']}",
               "enabled": b["enabled_boards"] > 0, "last_success_at": b["last_success_at"], "last_run_at": b["last_run_at"],
               "consecutive_failures": b["failing"], "last_error": b["last_error"] if b["failing"] else None,
               "messages_listed": None, "messages_read_7d": None, "backlog": b["due"]}
        row.update(_job_stats(f"source = '{b['ats']}'", since) if b["ats"].isidentifier() else {})
        rows.append(row)
    return rows


def health(row: dict, now=None) -> str:
    """ok | warning | failing | idle - a plain label the page shows next to its icon."""
    now = now or utcnow()
    if not row["enabled"]:
        return "idle"
    if row["consecutive_failures"]:
        return "failing"
    last = row["last_success_at"]
    if last is None:
        return "warning"
    if isinstance(last, str):
        from datetime import datetime

        last = datetime.fromisoformat(last)
    if now - last > timedelta(days=2) or (row["key"] in MAIL and (row.get("backlog") or 0) > 0):
        return "warning"
    return "ok"
