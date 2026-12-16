"""Greenhouse Job Board API (public, no auth): https://developers.greenhouse.io/job-board.html"""

from __future__ import annotations

from radar.connectors.base import ATSConnector, BoardInfo, RawJob, parse_iso, register
from radar.tools.http import HttpError
from radar.tools.text import html_to_text, parse_compensation

API = "https://boards-api.greenhouse.io/v1/boards"


@register
class Greenhouse(ATSConnector):
    name = "greenhouse"
    url_patterns = [
        r"boards(?:-api)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=|v1/boards/)?([a-z0-9_-]+)",
        r"job-boards(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9_-]+)",
        r"greenhouse\.io/embed/job_board\?for=([a-z0-9_-]+)",
    ]

    def careers_url(self, board_id: str) -> str:
        return f"https://job-boards.greenhouse.io/{board_id}"

    def probe(self, http, board_id: str) -> BoardInfo | None:
        try:
            meta = http.get_json(f"{API}/{board_id}")
            jobs = http.get_json(f"{API}/{board_id}/jobs")
        except HttpError as e:
            if e.status in (404, 410):
                return None
            raise
        return BoardInfo(self.name, board_id, meta.get("name"), len(jobs.get("jobs", [])))

    def fetch_jobs(self, http, board_id, wanted):
        data = http.get_json(f"{API}/{board_id}/jobs")
        all_jobs = data.get("jobs", [])
        out = []
        for j in all_jobs:
            title = j.get("title") or ""
            if not wanted(title):
                continue
            # Only relevant jobs get the (larger) detail call -> light on bandwidth and memory.
            try:
                d = http.get_json(f"{API}/{board_id}/jobs/{j['id']}")
            except HttpError as e:
                if e.status == 404:
                    continue
                raise
            desc = html_to_text(d.get("content"))
            comp = parse_compensation(desc)
            emp_type = None
            for md in d.get("metadata") or []:
                if md and "employment" in str(md.get("name", "")).lower():
                    emp_type = str(md.get("value"))
            out.append(
                RawJob(
                    external_id=str(j["id"]),
                    title=title,
                    location=(j.get("location") or {}).get("name"),
                    employment_type=emp_type,
                    description_text=desc,
                    apply_url=j.get("absolute_url"),
                    posted_at=parse_iso(j.get("first_published")),
                    salary_min=comp.salary_min,
                    salary_max=comp.salary_max,
                    comp_text=comp.text,
                    extra={"updated_at": j.get("updated_at"), "company_name": j.get("company_name")},
                )
            )
        return out, len(all_jobs)
