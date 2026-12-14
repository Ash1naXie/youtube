import os
import re
from pathlib import Path
from typing import Optional

import aiomysql
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class YouTubeCryptoSettings(BaseSettings):
    """
    Configuration for the YouTube Crypto agent.

    Configuration loaded from environment variables.
    """

    youtube_data_api_key: str = Field(..., alias="YOUTUBE_DATA_API_KEY")

    # Database configuration
    # `DATABASE_URL` is retained for existing deployments.  Newer deployments
    # provide the Doris connection as individual values, which avoids URL
    # escaping issues in passwords.
    database_url: Optional[str] = Field(default=None, alias="DATABASE_URL")
    doris_host: Optional[str] = Field(default=None, alias="DORIS_HOST")
    doris_port: Optional[int] = Field(default=None, alias="DORIS_PORT")
    doris_user: Optional[str] = Field(default=None, alias="DORIS_USER")
    doris_password: Optional[str] = Field(default=None, alias="DORIS_PASSWORD")
    doris_database: Optional[str] = Field(default=None, alias="DORIS_DATABASE")
    db_min_pool_size: int = Field(default=2, alias="DB_MIN_POOL_SIZE")
    db_max_pool_size: int = Field(default=10, alias="DB_MAX_POOL_SIZE")

    # Optional mirror destination.  TP_STRATEGY_* is the preferred spelling;
    # TRADE_DB_* is retained because it is already used by local deployments.
    tp_strategy_database_url: Optional[str] = Field(
        default=None, alias="TP_STRATEGY_DATABASE_URL"
    )
    tp_strategy_host: Optional[str] = Field(default=None, alias="TP_STRATEGY_HOST")
    tp_strategy_port: Optional[int] = Field(default=None, alias="TP_STRATEGY_PORT")
    tp_strategy_user: Optional[str] = Field(default=None, alias="TP_STRATEGY_USER")
    tp_strategy_password: Optional[str] = Field(default=None, alias="TP_STRATEGY_PASSWORD")
    tp_strategy_database: Optional[str] = Field(default=None, alias="TP_STRATEGY_DATABASE")
    trade_db_host: Optional[str] = Field(default=None, alias="TRADE_DB_HOST")
    trade_db_port: Optional[int] = Field(default=None, alias="TRADE_DB_PORT")
    trade_db_user: Optional[str] = Field(default=None, alias="TRADE_DB_USER")
    trade_db_password: Optional[str] = Field(default=None, alias="TRADE_DB_PASSWORD")
    trade_db_name: Optional[str] = Field(default=None, alias="TRADE_DB_NAME")

    # Claim extraction requires reliable structured JSON. Flash has proven stable
    # for this workload; transcription remains on Flash-Lite below.
    gemini_model: str = Field(default="gemini-2.5-flash", alias="YOUTUBE_GEMINI_MODEL")

    # Model used for the transcription stage. Overridable via YOUTUBE_TRANSCRIBE_MODEL.
    transcription_model: str = Field(
        default="gemini-2.5-flash-lite", alias="YOUTUBE_TRANSCRIBE_MODEL"
    )

    # Base URL for the Gemini REST API. Override to point at a Gemini-native proxy
    # (e.g. https://api.rcouyi.com) for local testing with a third-party key.
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com",
        alias="YOUTUBE_GEMINI_BASE_URL",
    )
    lookback_days: int = Field(default=1, alias="YOUTUBE_LOOKBACK_DAYS")
    transcribe_batch_size: int = Field(default=50, alias="YOUTUBE_TRANSCRIBE_BATCH_SIZE")
    transcribe_candidate_pool_multiplier: int = Field(
        default=10, alias="YOUTUBE_TRANSCRIBE_CANDIDATE_POOL_MULTIPLIER"
    )
    daily_transcribe_limit: int = Field(default=100, alias="YOUTUBE_DAILY_TRANSCRIBE_LIMIT")
    transcribe_max_attempts: int = Field(default=3, alias="YOUTUBE_TRANSCRIBE_MAX_ATTEMPTS")

    model_config = SettingsConfigDict(
        # Use .env in the youtube_crypto package root
        env_file=str(Path(__file__).parent.parent / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def from_env(cls) -> "YouTubeCryptoSettings":
        return cls()

    @property
    def youtube_gemini_api_key(self) -> Optional[str]:
        """Read the Gemini key from the process environment only."""
        return os.getenv("YOUTUBE_GEMINI_API_KEY")

    @property
    def youtube_data_api_keys(self) -> tuple[str, ...]:
        """Return one or more Data API keys configured as a comma-separated list."""
        keys = tuple(
            key for key in re.split(r"[,;\s]+", self.youtube_data_api_key.strip()) if key
        )
        if not keys:
            raise ValueError("YOUTUBE_DATA_API_KEY must contain at least one API key")
        return keys

    @model_validator(mode="after")
    def validate_database_connection(self) -> "YouTubeCryptoSettings":
        """Accept either the legacy URL or a complete Doris field set."""
        if self.database_url:
            return self

        required_values = {
            "DORIS_HOST": self.doris_host,
            "DORIS_PORT": self.doris_port,
            "DORIS_USER": self.doris_user,
            "DORIS_PASSWORD": self.doris_password,
            "DORIS_DATABASE": self.doris_database,
        }
        missing = [name for name, value in required_values.items() if value is None or value == ""]
        if missing:
            missing_values = ", ".join(missing)
            raise ValueError(
                "Set DATABASE_URL or all Doris connection variables; missing: "
                f"{missing_values}"
            )
        return self

    async def create_db_pool(self) -> aiomysql.Pool:
        """
        Create aiomysql connection pool for Doris (MySQL protocol).

        Returns:
            aiomysql.Pool instance
        """
        return await aiomysql.create_pool(
            host=self._db_host,
            port=self._db_port,
            user=self._db_user,
            password=self._db_password,
            db=self._db_name,
            minsize=self.db_min_pool_size,
            maxsize=self.db_max_pool_size,
            autocommit=True,
            charset="utf8mb4",
            connect_timeout=10,
            # A polling iteration can spend many minutes waiting for Gemini.  Doris
            # may close a MySQL-protocol connection while it is idle; recycle it
            # before the next write instead of reusing a stale pooled connection.
            pool_recycle=300,
        )

    @property
    def tp_strategy_enabled(self) -> bool:
        """Whether a complete TP Strategy mirror connection is configured."""
        return self._tp_strategy_connection_error is None

    @property
    def _tp_strategy_connection_error(self) -> str | None:
        if self.tp_strategy_database_url:
            return None

        values = self._tp_strategy_connection_values
        if not any(values.values()):
            return "not configured"
        missing = [name for name, value in values.items() if value is None or value == ""]
        if missing:
            return f"missing {', '.join(missing)}"
        return None

    @property
    def _tp_strategy_connection_values(self) -> dict[str, object | None]:
        return {
            "host": self.tp_strategy_host or self.trade_db_host,
            "port": self.tp_strategy_port or self.trade_db_port,
            "user": self.tp_strategy_user or self.trade_db_user,
            "password": self.tp_strategy_password or self.trade_db_password,
            "database": self.tp_strategy_database or self.trade_db_name,
        }

    async def create_tp_strategy_db_pool(self) -> aiomysql.Pool:
        """Create the optional MySQL pool used to mirror data to TP Strategy."""
        if not self.tp_strategy_enabled:
            raise ValueError(
                "TP Strategy mirror connection is invalid: "
                f"{self._tp_strategy_connection_error}. Set TP_STRATEGY_DATABASE_URL, "
                "TP_STRATEGY_HOST/PORT/USER/PASSWORD/DATABASE, or TRADE_DB_* variables."
            )
        params = self._parsed_tp_strategy_db_url
        return await aiomysql.create_pool(
            host=params["host"],
            port=int(params["port"]),
            user=params["user"],
            password=params["password"],
            db=params["database"],
            minsize=self.db_min_pool_size,
            maxsize=self.db_max_pool_size,
            autocommit=True,
            charset="utf8mb4",
            connect_timeout=10,
            pool_recycle=300,
        )

    @property
    def _db_host(self) -> str:
        return self._parsed_db_url["host"]

    @property
    def _db_port(self) -> int:
        return int(self._parsed_db_url.get("port", 3306))

    @property
    def _db_user(self) -> str:
        return self._parsed_db_url["user"]

    @property
    def _db_password(self) -> str:
        return self._parsed_db_url.get("password", "")

    @property
    def _db_name(self) -> str:
        return self._parsed_db_url.get("database", "")

    @property
    def _parsed_db_url(self) -> dict:
        """
        Return the configured Doris connection parameters.

        `DATABASE_URL` takes precedence when present. Otherwise use the
        discrete DORIS_* variables.
        """
        if not self.database_url:
            return {
                "host": self.doris_host or "localhost",
                "port": self.doris_port or 3306,
                "user": self.doris_user or "",
                "password": self.doris_password or "",
                "database": self.doris_database or "",
            }

        from urllib.parse import urlparse

        parsed = urlparse(self.database_url)
        return {
            "host": parsed.hostname or "localhost",
            "port": parsed.port or 3306,
            "user": parsed.username or "",
            "password": parsed.password or "",
            "database": (parsed.path or "").lstrip("/"),
        }

    @property
    def _parsed_tp_strategy_db_url(self) -> dict[str, object]:
        if not self.tp_strategy_database_url:
            return {
                "host": self._tp_strategy_connection_values["host"] or "localhost",
                "port": self._tp_strategy_connection_values["port"] or 3306,
                "user": self._tp_strategy_connection_values["user"] or "",
                "password": self._tp_strategy_connection_values["password"] or "",
                "database": self._tp_strategy_connection_values["database"] or "",
            }

        from urllib.parse import urlparse

        parsed = urlparse(self.tp_strategy_database_url)
        return {
            "host": parsed.hostname or "localhost",
            "port": parsed.port or 3306,
            "user": parsed.username or "",
            "password": parsed.password or "",
            "database": (parsed.path or "").lstrip("/"),
        }


def resolve_gemini_api_key(settings: YouTubeCryptoSettings) -> str:
    """Return the configured Gemini key for jobs that call Gemini."""
    api_key = (settings.youtube_gemini_api_key or "").strip()
    if not api_key:
        raise RuntimeError("Set YOUTUBE_GEMINI_API_KEY to use Gemini.")
    return api_key


# Hard-coded constants (not configurable via env)
# Default Gemini model. The actual model used at runtime comes from
# YouTubeCryptoSettings.gemini_model (env GEMINI_MODEL); this constant is kept as a
# reference/fallback default only.
GEMINI_MODEL_NAME = "gemini-2.5-flash"

# Analysis batch size per job run
ANALYSIS_BATCH_SIZE = 100

# Transcription batch size per job run (video transcription is expensive; keep it capped)
TRANSCRIBE_BATCH_SIZE = 50

# Pull a larger cheap metadata pool, then value-score it before paying for video tokens.
TRANSCRIBE_CANDIDATE_POOL_MULTIPLIER = 10

# Lookback window (in days) when querying uploads playlist and retryable videos.
LOOKBACK_DAYS = 1

# Minimum duration (seconds) for a video to be considered
MIN_DURATION_SECONDS = 180

VIDEO_DOMAIN_CATEGORIES = {
    "politics",
    "world",
    "market",
    "sports",
    "economy",
    "business_tech",
    "other",
}

PROMPT_PATHS = {
    "crypto": "prompts/youtube_video_analysis_prompt.md",
    "politics": "prompts/politics_video_analysis_prompt.md",
    "world": "prompts/world_video_analysis_prompt.md",
    "market": "prompts/market_video_analysis_prompt.md",
    "sports": "prompts/sports_video_analysis_prompt.md",
    "economy": "prompts/economy_video_analysis_prompt.md",
    "business_tech": "prompts/business_tech_video_analysis_prompt.md",
    # "other" does not require a downstream analysis prompt because
    # videos routed to "other" are skipped from detailed analysis.
    "router": "prompts/video_domain_router_prompt.md",
}


def get_prompt_path(category: str = "crypto") -> Path:
    """Return the path to the prompt file for a given category."""
    prompt_key = category or "crypto"
    if prompt_key not in PROMPT_PATHS:
        prompt_key = "crypto"
    return Path(__file__).parent.parent / PROMPT_PATHS[prompt_key]
