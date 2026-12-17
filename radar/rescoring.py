"""Single source of truth for "does this job need (re)scoring?" (D-09).

Used by the verification agent (its `to_score` count drives workflow routing to matching + ranking) and by
the ranking agent (which jobs it scores). Keeping one predicate means routing can never skip ranking for
jobs that ranking would have rescored.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import or_

from radar.config import config_hash
from radar.models import Job, utcnow


def scoring_config_hash(cfg: dict) -> str:
    return config_hash(cfg, "ranking", "tracks", "search", "profiles")


def rescore_interval(cfg: dict) -> timedelta:
    return timedelta(hours=float(cfg["ranking"].get("rescore_every_hours", 6)))


def needs_match_clause(cfg: dict):
    """Skill matching depends on job content and profiles only (not on time): new/changed jobs and config changes."""
    h = scoring_config_hash(cfg)
    return or_(Job.needs_scoring.is_(True), Job.scored_config.is_(None), Job.scored_config != h)


def needs_rescore_clause(cfg: dict, now: datetime | None = None):
    """Ranking: everything matching needs, plus jobs whose freshness has decayed since they were last scored."""
    cutoff = (now or utcnow()) - rescore_interval(cfg)
    return or_(needs_match_clause(cfg), Job.scored_at.is_(None), Job.scored_at < cutoff)
