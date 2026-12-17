"""Configuration: YAML (config/radar.yaml, config/skills.yaml) + UI overrides + .env secrets."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = Path(os.environ.get("RADAR_DATA_DIR", ROOT / "data"))
OVERRIDE_FILE = DATA_DIR / "settings.override.yaml"


class Secrets(BaseSettings):
    """Secrets come only from environment / .env, never from YAML or the database."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    radar_smtp_host: str = ""
    radar_smtp_port: int = 587
    radar_smtp_user: str = ""
    radar_smtp_password: str = ""
    radar_email_to: str = ""
    radar_sec_user_agent: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    ollama_base_url: str = "http://localhost:11434"
    # Mailbox discovery (read-only OAuth). Client ids only identify the app; user tokens live in data/secrets/.
    gmail_client_id: str = ""
    gmail_client_secret: str = ""  # Google "Desktop app" clients are issued one; it is not a user credential
    outlook_client_id: str = ""
    outlook_tenant: str = "common"  # common | consumers | organizations | <tenant id>

    @property
    def smtp_configured(self) -> bool:
        return bool(self.radar_smtp_host and self.radar_smtp_user and self.radar_smtp_password and self.radar_email_to)


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config() -> dict[str, Any]:
    """Fresh read every call (cheap) so UI edits are picked up by the worker without restart."""
    cfg = _read_yaml(CONFIG_DIR / "radar.yaml")
    cfg = deep_merge(cfg, _read_yaml(OVERRIDE_FILE))
    skills = _read_yaml(CONFIG_DIR / "skills.yaml")
    cfg["skills"] = skills.get("skills", {})
    cfg["profiles"] = deep_merge(skills.get("profiles", {}), cfg.get("profiles", {}) or {})
    return cfg


def save_override(override: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    current = _read_yaml(OVERRIDE_FILE)
    merged = deep_merge(current, override)
    with OVERRIDE_FILE.open("w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, sort_keys=False)


def config_hash(cfg: dict, *sections: str) -> str:
    """Stable hash of selected config sections, used to detect when re-scoring is needed."""
    payload = {s: cfg.get(s) for s in sections} if sections else cfg
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


@lru_cache(maxsize=1)
def secrets() -> Secrets:
    return Secrets()


def data_path(*parts: str) -> Path:
    p = DATA_DIR.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p
