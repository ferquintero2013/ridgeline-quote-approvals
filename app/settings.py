"""Runtime configuration, read from environment variables (see .env.example).

Every value has a default that works for the local sample run, so the service
starts with no environment at all.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# The approval policy says to treat "now" as this moment when processing the sample drafts.
DEFAULT_PROCESSING_NOW = "2026-10-12T09:30:00-05:00"


def _path(env_name: str, default: Path) -> Path:
    value = os.environ.get(env_name)
    if not value:
        return default
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


@dataclass(frozen=True)
class Settings:
    stock_api_url: str
    reporting_db_dir: Path
    database_path: Path
    rules_path: Path
    drafts_path: Path
    output_path: Path
    processing_now: str | None  # ISO 8601; None means use the real clock


def load_settings() -> Settings:
    return Settings(
        # 127.0.0.1, not "localhost": on Windows, localhost tries IPv6 first and the mock
        # listens on IPv4 only, which adds ~2s to every call.
        stock_api_url=os.environ.get("STOCK_API_URL") or "http://127.0.0.1:8080",
        reporting_db_dir=_path("REPORTING_DB_DIR", PROJECT_ROOT / "data" / "reporting_db"),
        database_path=_path("DATABASE_PATH", PROJECT_ROOT / "ridgeline.db"),
        rules_path=_path("RULES_PATH", PROJECT_ROOT / "config" / "approval_rules.yaml"),
        drafts_path=_path("DRAFTS_PATH", PROJECT_ROOT / "data" / "draft_quotes.json"),
        output_path=_path("OUTPUT_PATH", PROJECT_ROOT / "outputs" / "routing_results.json"),
        processing_now=os.environ.get("PROCESSING_NOW", DEFAULT_PROCESSING_NOW) or None,
    )
