"""Agent registry. Each agent module exposes NAME, PURPOSE, ALLOWED_TOOLS and run(ctx, state)."""

from radar.agents import (  # noqa: F401
    application_writing, career_monitoring, contract_discovery, email_discovery, notification, ranking, resume_matching, sponsor_discovery,
    startup_discovery, supervisor, verification,
)

AGENT_MODULES = {
    m.NAME: m
    for m in (supervisor, sponsor_discovery, startup_discovery, contract_discovery, email_discovery, career_monitoring,
              verification, resume_matching, ranking, application_writing, notification)
}
