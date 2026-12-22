"""Optional language-model provider interface (kept for future evaluation; off by default).

The radar works fully without any model: drafts come from deterministic templates (radar/tools/compose.py),
and every security decision (exclusions, duplicates, recipients, eligibility, sending controls) is a
deterministic rule that a model can never override. A provider, if one is ever configured, may only
*suggest* a rewording of an already-valid draft; the suggestion must pass the same checks
(compose.check_body) and is shown to you for approval like any draft.

config: llm.provider: none   (no paid API, no local model required)
"""

from __future__ import annotations

from typing import Protocol


class LLMProvider(Protocol):
    name: str

    def suggest_rewrite(self, draft: str, *, max_words: int) -> str | None:
        """Return a reworded draft, or None. Must not add facts, skills, links or addresses."""


class NullProvider:
    name = "none"

    def suggest_rewrite(self, draft: str, *, max_words: int) -> str | None:  # noqa: ARG002
        return None


def get_provider(cfg: dict) -> LLMProvider:
    name = ((cfg.get("llm") or {}).get("provider") or "none").lower()
    if name != "none":
        # No provider is implemented yet; evaluation of one would be added here behind the same checks.
        raise ValueError(f"llm.provider '{name}' is not available; use 'none'")
    return NullProvider()
