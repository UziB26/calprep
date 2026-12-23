"""Configuration and provider-agnostic Spark auto-detection for calprep."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderName = Literal["spark", "openai", "gemini", "groq"]

SPARK_DEFAULT_BASE_URL = "https://appproxyspark-elenjicalsolutions.msappproxy.net/v1"
SPARK_DEFAULT_MODEL = "ornith-1.5-35b"

PROVIDER_DEFAULTS: dict[ProviderName, tuple[str, str]] = {
    "spark": (SPARK_DEFAULT_BASE_URL, SPARK_DEFAULT_MODEL),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
    "groq": ("https://api.groq.com/openai/v1", "llama-3.3-70b-versatile"),
}

PROVIDER_LABELS: dict[ProviderName, str] = {
    "spark": "Spark",
    "openai": "OpenAI",
    "gemini": "Gemini",
    "groq": "Groq",
}


def normalize_base_url(url: str) -> str:
    """Normalize LLM base URL so trailing slashes are stripped and /v1 is present."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    # Keep OpenAI-compatible versioned endpoints like Gemini's /v1beta/openai intact
    if lower.endswith("/v1") or "/v1beta" in lower or lower.endswith("/openai"):
        return cleaned
    return f"{cleaned}/v1"


def normalize_model_name(model: str) -> str:
    """Strip provider-routing prefixes such as 'elenjical/' from model names."""
    cleaned = model.strip()
    if cleaned.lower().startswith("elenjical/"):
        return cleaned[len("elenjical/") :]
    return cleaned


class Settings(BaseSettings):
    """Application settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    LLM_PROVIDER: Literal["auto", "spark", "openai", "gemini", "groq"] = "auto"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    LLM_MODEL: str = ""
    LLM_STREAM: Literal["auto", "true", "false"] = "auto"
    LLM_TIMEOUT_SECONDS: float = 120.0
    LLM_REASONING_EFFORT: str = "low"

    # Provider-specific fallback environment variables
    ELENJICAL_API_KEY: str = ""
    SPARK_API_KEY: str = ""
    ELENJICAL_API_URL: str = ""
    OPENAI_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    GROQ_API_KEY: str = ""

    # Scheduling & persistence defaults
    DEFAULT_PREP_OFFSET_DAYS: int = 1
    SKIP_WEEKEND_PREP: bool = True
    DATABASE_PATH: Path = Path("./data/calprep.db")
    DEFAULT_TIMEZONE: str = "Africa/Johannesburg"

    # Optional private calendar feed auto-sync defaults (e.g. Outlook ICS link)
    CALENDAR_FEED_URL: str = ""
    AUTO_SYNC_ENABLED: bool = False
    SYNC_INTERVAL_MINUTES: int = 15

    def _raw_base_url(self) -> str:
        return (self.LLM_BASE_URL or self.ELENJICAL_API_URL).strip()

    def _is_spark_detected(self) -> bool:
        api_key = self.LLM_API_KEY.strip()
        raw_url = self._raw_base_url().lower()
        raw_model = self.LLM_MODEL.strip().lower()

        if api_key.startswith("ej_"):
            return True
        if self.ELENJICAL_API_KEY.strip() or self.SPARK_API_KEY.strip():
            return True
        if (
            "spark.elenjical" in raw_url
            or "appproxyspark-elenjicalsolutions.msappproxy.net" in raw_url
        ):
            return True
        if raw_model.startswith("ornith") or raw_model.startswith("elenjical/"):
            return True
        return False

    @property
    def resolved_provider(self) -> ProviderName:
        """Resolve the active LLM provider, favoring Spark by Elenjical as focal default."""
        if self.LLM_PROVIDER != "auto":
            return self.LLM_PROVIDER

        if self._is_spark_detected():
            return "spark"

        raw_url = self._raw_base_url().lower()
        raw_model = self.LLM_MODEL.strip().lower()
        api_key = self.LLM_API_KEY.strip()

        if (
            "generativelanguage.googleapis.com" in raw_url
            or raw_model.startswith("gemini")
            or (not api_key and self.GEMINI_API_KEY.strip())
        ):
            return "gemini"

        if (
            "api.groq.com" in raw_url
            or api_key.startswith("gsk_")
            or (not api_key and self.GROQ_API_KEY.strip())
        ):
            return "groq"

        if (
            "api.openai.com" in raw_url
            or api_key.startswith("sk-")
            or raw_model.startswith(("gpt-", "o1", "o3", "o4"))
            or (not api_key and self.OPENAI_API_KEY.strip())
        ):
            return "openai"

        # Default focal provider is Spark by Elenjical
        return "spark"

    @property
    def resolved_api_key(self) -> str:
        """Resolve the API key with Spark/Elenjical and provider fallbacks."""
        if self.LLM_API_KEY.strip():
            return self.LLM_API_KEY.strip()

        provider = self.resolved_provider
        if provider == "spark":
            return (self.ELENJICAL_API_KEY or self.SPARK_API_KEY).strip()
        if provider == "openai":
            return self.OPENAI_API_KEY.strip()
        if provider == "gemini":
            return self.GEMINI_API_KEY.strip()
        if provider == "groq":
            return self.GROQ_API_KEY.strip()
        return ""

    @property
    def resolved_base_url(self) -> str:
        """Resolve and normalize the base URL for the active provider."""
        raw_url = self._raw_base_url()
        if raw_url:
            return normalize_base_url(raw_url)
        default_url, _ = PROVIDER_DEFAULTS[self.resolved_provider]
        return normalize_base_url(default_url)

    @property
    def resolved_model(self) -> str:
        """Resolve the model name, stripping any 'elenjical/' routing prefix."""
        if self.LLM_MODEL.strip():
            return normalize_model_name(self.LLM_MODEL)
        _, default_model = PROVIDER_DEFAULTS[self.resolved_provider]
        return default_model

    @property
    def resolved_stream(self) -> bool:
        """Resolve SSE streaming setting ('auto' enables streaming for Spark)."""
        if self.LLM_STREAM == "true":
            return True
        if self.LLM_STREAM == "false":
            return False
        return self.resolved_provider == "spark"

    @property
    def is_llm_configured(self) -> bool:
        """Return True if an API key is configured for the active provider."""
        return bool(self.resolved_api_key)

    @property
    def provider_display_name(self) -> str:
        return PROVIDER_LABELS[self.resolved_provider]

    @property
    def provider_badge(self) -> str:
        return f"{self.provider_display_name} · {self.resolved_model}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
