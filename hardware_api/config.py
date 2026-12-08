"""Параметри API та перевірка довіреної конфігурації процесу."""

import os
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from hardware_rag.config import ROOT


class Settings(BaseModel):
    """Налаштування ДЗ4, доступні оператору через оточення."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    api_keys: tuple[SecretStr, ...]
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    ollama_host: Literal["127.0.0.1", "localhost", "host.docker.internal"] = "127.0.0.1"
    ollama_port: int = Field(default=11434, ge=1, le=65535)
    ollama_model: Literal["qwen3:8b"] = "qwen3:8b"
    profile: Path = ROOT / "config/hw3.json"
    as_of: date | None = None
    requests_per_window: int = Field(default=40, gt=0)
    rate_window_seconds: int = Field(default=60, ge=1, le=3600)
    daily_tokens: int = Field(default=1_200_000, gt=0)
    cache_enabled: bool = True
    cache_ttl_seconds: int = Field(default=300, ge=1, le=86_400)
    max_active: int = Field(default=4, ge=1, le=32)
    max_waiting: int = Field(default=8, ge=0, le=100)
    queue_timeout_seconds: float = Field(default=15, gt=0, le=120)
    compact_answer: bool = False
    max_jobs: int = Field(default=12, ge=1, le=100)
    job_ttl_seconds: int = Field(default=86_400, ge=180, le=604_800)
    namespace: str = Field(default="hw4:v1", pattern=r"^[a-z0-9:_-]{1,64}$")

    @field_validator("api_keys")
    @classmethod
    def validate_keys(cls, keys: tuple[SecretStr, ...]) -> tuple[SecretStr, ...]:
        """Відхиляє порожній список, повтори та слабкі чи непридатні для HTTP ключі."""
        values = [key.get_secret_value() for key in keys]
        if not values or len(set(values)) != len(values):
            raise ValueError("HW4_API_KEYS має містити унікальні ключі")
        if any(not (24 <= len(key) <= 160 and key.isascii() and key.isalnum()) for key in values):
            raise ValueError("Ключі мають містити 24–160 ASCII-літер або цифр")
        return keys

    @classmethod
    def from_environment(cls) -> "Settings":
        """Зчитує лише параметри HW4 і розбирає перелік ключів, розділених комою."""
        values = {name: os.environ[f"HW4_{name.upper()}"] for name in cls.model_fields
                  if os.environ.get(f"HW4_{name.upper()}")}
        if "api_keys" in values:
            values["api_keys"] = tuple(key.strip() for key in values["api_keys"].split(","))
        return cls.model_validate(values)
