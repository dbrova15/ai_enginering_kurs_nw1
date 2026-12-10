"""Параметри API та перевірка довіреної конфігурації процесу."""

import os
import re
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from hardware_rag.config import ROOT
from .passwords import validate_hash


class Settings(BaseModel):
    """Налаштування ДЗ4, доступні оператору через оточення."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    api_keys: tuple[SecretStr, ...]
    web_username: str | None = Field(default=None, min_length=1, max_length=80)
    web_password_hash: SecretStr | None = None
    web_origin: str = "http://127.0.0.1:8000"
    openai_api_key: SecretStr | None = None
    openai_model: str | None = None
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str | None = None
    telegram_api: SecretStr | None = None
    telegram_chat_id: str | None = Field(default=None, pattern=r"^(?:-?[0-9]+|@[A-Za-z0-9_]+)$")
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
    cache_ttl_seconds: int = Field(default=600, ge=1, le=86_400)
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

    @field_validator("telegram_api")
    @classmethod
    def validate_telegram_api(cls, token: SecretStr | None) -> SecretStr | None:
        """Ігнорує заповнювач прикладу й перевіряє безпечний для URL формат токена."""
        if token is None or token.get_secret_value() == "****":
            return None
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token.get_secret_value()):
            raise ValueError("TELEGRAM_API має містити токен бота від BotFather")
        return token

    @model_validator(mode="after")
    def validate_web(self) -> "Settings":
        """Вимагає повний обліковий запис і точний дозволений origin."""
        if bool(self.web_username) != bool(self.web_password_hash):
            raise ValueError("Задайте разом HW4_WEB_USERNAME та HW4_WEB_PASSWORD_HASH")
        if self.web_password_hash:
            validate_hash(self.web_password_hash.get_secret_value())
        origin = urlsplit(self.web_origin)
        if (origin.scheme not in {"http", "https"} or not origin.hostname or origin.username is not None
                or self.web_origin != f"{origin.scheme}://{origin.netloc}"
                or origin.scheme == "http" and origin.hostname not in {"127.0.0.1", "localhost", "::1"}):
            raise ValueError("HW4_WEB_ORIGIN має містити точний HTTPS або локальний HTTP origin")
        return self

    @classmethod
    def from_environment(cls) -> "Settings":
        """Зчитує параметри ДЗ4, налаштування хмарних провайдерів і доставки алертів."""
        telegram = ("telegram_api", "telegram_chat_id")
        values = {name: os.environ[f"HW4_{name.upper()}"] for name in cls.model_fields
                  if name not in telegram and os.environ.get(f"HW4_{name.upper()}")}
        if "api_keys" in values:
            values["api_keys"] = tuple(key.strip() for key in values["api_keys"].split(","))
        for name in ("openai_api_key", "openai_model", "openrouter_api_key", "openrouter_model", *telegram):
            if value := os.getenv(name.upper(), "").strip():
                values[name] = value
        values.setdefault("web_origin", f"http://127.0.0.1:{os.getenv('HW4_API_PORT') or '8000'}")
        return cls.model_validate(values)
