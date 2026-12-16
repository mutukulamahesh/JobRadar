"""Lever Postings API (public, no auth): https://github.com/lever/postings-api"""

from __future__ import annotations

from radar.connectors.base import ATSConnector, BoardInfo, RawJob, parse_iso, register
from radar.tools.http import HttpError
from radar.tools.text import parse_compensation

API = "https://api.lever.co/v0/postings"


@register
class Lever(ATSConnector):
    name = "lever"
    url_patterns = [r"jobs\.(?:eu\.)?lever\.co/([a-z0-9_.-]+)"]

    def careers_url(self, board_id: str) -> str:
        return f"https://jobs.lever.co/{board_id}"

    def probe(self, http, board_id: str) -> BoardInfo | None:
        try:
            jobs = http.get_json(f"{API}/{board_id}?mode=json")
        except HttpError as e:
            if e.status in (404, 410):
                return None
            raise
        if not isinstance(jobs, list):
            return None
        return BoardInfo(self.name, board_id, None, len(jobs))

    def fetch_jobs(self, http, board_id, wanted):
        jobs = http.get_json(f"{API}/{board_id}?mode=json")
        out = []
        for j in jobs:
            title = j.get("text") or ""
            if not wanted(title):
                continue
            cats = j.get("categories") or {}
            parts = [j.get("openingPlain"), j.get("descriptionBodyPlain") or j.get("descriptionPlain")]
            for lst in j.get("lists") or []:
                parts.append(f"{lst.get('text', '')}\n{lst.get('content', '')}")
            parts.append(j.get("additionalPlain"))
            from radar.tools.text import html_to_text

            desc = html_to_text("\n".join(p for p in parts if p))
            sr = j.get("salaryRange") or {}
            comp = parse_compensation(desc)
            smin, smax = comp.salary_min, comp.salary_max
            if sr.get("min") and str(sr.get("interval", "")).startswith("per-year"):
                smin, smax = float(sr["min"]), float(sr.get("max") or sr["min"])
            loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
            out.append(
                RawJob(
                    external_id=j["id"],
                    title=title,
                    location=loc,
                    employment_type=cats.get("commitment"),
                    workplace_hint=j.get("workplaceType"),
                    description_text=desc,
                    apply_url=j.get("hostedUrl") or j.get("applyUrl"),
                    posted_at=parse_iso(j.get("createdAt")),
                    salary_min=smin,
                    salary_max=smax,
                    comp_text=comp.text,
                    extra={"country": j.get("country"), "team": cats.get("team")},
                )
            )
        return out, len(jobs)
