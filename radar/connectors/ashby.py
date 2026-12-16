"""Ashby public Job Posting API (no auth): https://developers.ashbyhq.com/docs/public-job-posting-api"""

from __future__ import annotations

from radar.connectors.base import ATSConnector, BoardInfo, RawJob, parse_iso, register
from radar.tools.http import HttpError
from radar.tools.text import html_to_text, parse_compensation

API = "https://api.ashbyhq.com/posting-api/job-board"


@register
class Ashby(ATSConnector):
    name = "ashby"
    url_patterns = [r"jobs\.ashbyhq\.com/([a-z0-9_.%-]+)", r"api\.ashbyhq\.com/posting-api/job-board/([a-z0-9_.-]+)"]

    def careers_url(self, board_id: str) -> str:
        return f"https://jobs.ashbyhq.com/{board_id}"

    def probe(self, http, board_id: str) -> BoardInfo | None:
        try:
            data = http.get_json(f"{API}/{board_id}")
        except HttpError as e:
            if e.status in (404, 410):
                return None
            raise
        if not isinstance(data, dict) or "jobs" not in data:
            return None
        return BoardInfo(self.name, board_id, None, len(data["jobs"]))

    def fetch_jobs(self, http, board_id, wanted):
        data = http.get_json(f"{API}/{board_id}?includeCompensation=true")
        jobs = [j for j in data.get("jobs", []) if j.get("isListed", True)]
        out = []
        for j in jobs:
            title = j.get("title") or ""
            if not wanted(title):
                continue
            desc = j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml"))
            comp_summary = (j.get("compensation") or {}).get("scrapeableCompensationSalarySummary") or ""
            comp = parse_compensation(comp_summary) if comp_summary else parse_compensation(desc)
            locs = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or [] if isinstance(s, dict)]
            wp = (j.get("workplaceType") or "").lower() or ("remote" if j.get("isRemote") else None)
            out.append(
                RawJob(
                    external_id=j["id"],
                    title=title,
                    location=" | ".join(x for x in locs if x),
                    employment_type=j.get("employmentType"),
                    workplace_hint=wp,
                    description_text=desc,
                    apply_url=j.get("jobUrl") or j.get("applyUrl"),
                    posted_at=parse_iso(j.get("publishedAt")),
                    salary_min=comp.salary_min,
                    salary_max=comp.salary_max,
                    comp_text=comp_summary or comp.text,
                    extra={"department": j.get("department")},
                )
            )
        return out, len(jobs)
