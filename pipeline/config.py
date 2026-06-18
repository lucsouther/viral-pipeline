"""Configuration loading.

Merges two sources behind one accessor:
  - Secrets (API tokens, DB URL, webhook) from environment variables, loaded once from a
    local .env via python-dotenv.
  - Tunables (keywords, weights, limits) from config.yaml.

`load_config()` returns a single `Config` and fails loudly (`ConfigError`) if a required
secret is missing, so misconfiguration surfaces at startup rather than mid-run.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Repo root = parent of this package directory (flat layout: pipeline/ sits at the root).
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"
DEFAULT_DATABASE_URL = "sqlite:///viral.db"

_dotenv_loaded = False


def _ensure_dotenv_loaded() -> None:
    """Load ROOT/.env exactly once. Missing .env is fine — real env vars still win."""
    global _dotenv_loaded
    if not _dotenv_loaded:
        load_dotenv(ROOT / ".env")
        _dotenv_loaded = True


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    """Merged view of environment secrets + config.yaml tunables."""

    # Secrets (from environment)
    apify_token: str
    database_url: str
    slack_webhook_url: str | None

    # Tunables (full parsed config.yaml)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def niche_keywords(self) -> list[str]:
        return list(self.raw.get("niche_keywords") or [])

    @property
    def instagram(self) -> dict[str, Any]:
        return dict(self.raw.get("instagram") or {})

    @property
    def tiktok(self) -> dict[str, Any]:
        return dict(self.raw.get("tiktok") or {})

    @property
    def scoring(self) -> dict[str, Any]:
        return dict(self.raw.get("scoring") or {})

    @property
    def digest(self) -> dict[str, Any]:
        return dict(self.raw.get("digest") or {})

    @property
    def slack_enabled(self) -> bool:
        return bool(self.slack_webhook_url)


def load_config(config_path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate configuration.

    Args:
        config_path: optional override for config.yaml (defaults to repo-root config.yaml).

    Returns:
        A validated `Config`.

    Raises:
        ConfigError: if config.yaml is missing/unparseable or APIFY_TOKEN is unset.
    """
    _ensure_dotenv_loaded()

    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")

    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Config root must be a mapping, got {type(raw).__name__}")

    apify_token = os.getenv("APIFY_TOKEN", "").strip()
    if not apify_token:
        raise ConfigError(
            "APIFY_TOKEN is not set. Copy .env.example to .env and add your Apify token "
            "(get one at https://console.apify.com/account/integrations)."
        )

    database_url = os.getenv("DATABASE_URL", "").strip() or DEFAULT_DATABASE_URL
    slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip() or None

    return Config(
        apify_token=apify_token,
        database_url=database_url,
        slack_webhook_url=slack_webhook_url,
        raw=raw,
    )
