"""ATS connector framework. A new ATS = a new module in radar/connectors/ that subclasses
ATSConnector and decorates it with @register. Nothing in the core changes.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

CONNECTORS: dict[str, "ATSConnector"] = {}


@dataclass
class RawJob:
    external_id: str
    title: str
    location: str | None = None
    employment_type: str | None = None
    workplace_hint: str | None = None  # remote|hybrid|onsite from structured fields
    description_text: str | None = None
    apply_url: str | None = None
    posted_at: datetime | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    comp_text: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class BoardInfo:
    ats: str
    board_id: str
    name: str | None  # company name as reported by the ATS (if the API exposes it)
    job_count: int


class ATSConnector:
    name: str = ""
    url_patterns: list[str] = []  # regexes with one group = board id

    def detect(self, text: str) -> list[str]:
        ids: list[str] = []
        for pat in self.url_patterns:
            for m in re.finditer(pat, text, re.I):
                bid = m.group(1).strip("/").lower()
                if bid and bid not in ids and bid not in {"embed", "api", "v1", "jobs", "careers", "boards"}:
                    ids.append(bid)
        return ids

    def probe(self, http, board_id: str) -> BoardInfo | None:  # pragma: no cover - interface
        raise NotImplementedError

    def fetch_jobs(self, http, board_id: str, wanted: Callable[[str], bool]) -> tuple[list[RawJob], int]:
        """Return (jobs whose title passes `wanted`, total jobs on board)."""
        raise NotImplementedError  # pragma: no cover

    def careers_url(self, board_id: str) -> str:  # pragma: no cover
        raise NotImplementedError


def register(cls: type[ATSConnector]) -> type[ATSConnector]:
    CONNECTORS[cls.name] = cls()
    return cls


def load_all() -> dict[str, ATSConnector]:
    import radar.connectors as pkg

    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name != "base":
            importlib.import_module(f"radar.connectors.{mod.name}")
    return CONNECTORS


def parse_iso(value) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            v = value / 1000 if value > 10**11 else value
            return datetime.fromtimestamp(v, tz=timezone.utc).replace(tzinfo=None)
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except (ValueError, OSError):
        return None
