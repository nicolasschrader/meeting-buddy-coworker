"""Worker configuration, read from environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings. Field names work as constructor kwargs, aliases as env vars."""

    # No populate_by_name: it would also read env vars named after fields (HOST, DATA_DIR, ...).
    model_config = SettingsConfigDict(extra="ignore")

    def __init__(self, **values: Any) -> None:
        # Accept field names as kwargs (Settings(worker_secret=...)) by mapping them to aliases.
        fields = type(self).model_fields
        super().__init__(
            **{
                fields[k].validation_alias if k in fields else k: v  # type: ignore[misc]
                for k, v in values.items()
            }
        )

    # Empty means "not configured": every authenticated route then fails closed (503)
    # and `coworker-server` refuses to start.
    worker_secret: str = Field(default="", validation_alias="WORKER_SECRET")
    # Explicit alias so an ambient HOST variable never changes the bind address.
    host: str = Field(default="0.0.0.0", validation_alias="COWORKER_HOST")
    port: int = Field(default=8790, ge=1, le=65535, validation_alias="PORT")
    novnc_public_url: str | None = Field(default=None, validation_alias="NOVNC_PUBLIC_URL")

    data_dir: str = Field(default="/data", validation_alias="COWORKER_DATA_DIR")
    profile_dir: str = Field(default="/data/profile", validation_alias="COWORKER_PROFILE_DIR")
    display: str = Field(default=":99", validation_alias="DISPLAY")
    pulse_monitor_source: str = Field(
        default="meet_sink.monitor", validation_alias="PULSE_MONITOR_SOURCE"
    )

    freefall_provider: str = Field(default="fake:demo", validation_alias="FREEFALL_PROVIDER")
    freefall_decider: str = Field(default="local", validation_alias="FREEFALL_DECIDER")
    freefall_stt: str = Field(default="off", validation_alias="FREEFALL_STT")
    freefall_stt_language: str = Field(default="de", validation_alias="FREEFALL_STT_LANGUAGE")
    freefall_dry_run: bool = Field(default=False, validation_alias="FREEFALL_DRY_RUN")

    fake_driver: bool = Field(default=False, validation_alias="COWORKER_FAKE_DRIVER")
    needs_login_timeout_s: int = Field(default=1800, ge=1, validation_alias="NEEDS_LOGIN_TIMEOUT_S")
    approval_timeout_s: int = Field(default=600, ge=1, validation_alias="APPROVAL_TIMEOUT_S")
    mcp_port: int = Field(default=8791, ge=1, le=65535, validation_alias="COWORKER_MCP_PORT")

    @property
    def auth_configured(self) -> bool:
        return bool(self.worker_secret.strip())


# Never handed to Chromium or desktop tools: a page could read them (file:///proc/self/environ).
SECRET_ENV_VARS = frozenset(
    {
        "WORKER_SECRET",
        "VNC_PASSWORD",
        "FREEFALL_MCP_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPSEEK_API_KEY",
        "GROQ_API_KEY",
    }
)


def child_env(base: dict[str, str] | None = None, **overrides: str) -> dict[str, str]:
    """Environment for a child process: `base` (default os.environ) minus secrets, plus overrides."""
    env = {k: v for k, v in (os.environ if base is None else base).items() if k not in SECRET_ENV_VARS}
    env.update(overrides)
    return env


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
