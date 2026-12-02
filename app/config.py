from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: str = Field(alias="BOT_TOKEN")
    admin_telegram_ids: list[int] = Field(default_factory=list, alias="ADMIN_TELEGRAM_IDS")
    timezone: str = Field(default="Europe/Moscow", alias="TIMEZONE")
    database_url: str = Field(
        default="sqlite+aiosqlite:///./gymflex.db",
        alias="DATABASE_URL",
    )
    reminder_hour: int = Field(default=8, alias="REMINDER_HOUR")
    missing_nudge_hour: int = Field(default=16, alias="MISSING_NUDGE_HOUR")
    recap_hour: int = Field(default=22, alias="RECAP_HOUR")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_file: str = Field(default="logs/gymflex.log", alias="LOG_FILE")
    log_max_bytes: int = Field(default=2_000_000, alias="LOG_MAX_BYTES")
    log_backup_count: int = Field(default=5, alias="LOG_BACKUP_COUNT")
    # Coach master switch (legacy name NN_ENABLED)
    nn_enabled: bool = Field(default=True, alias="NN_ENABLED")
    nn_timeout_sec: float = Field(default=60.0, alias="NN_TIMEOUT_SEC")
    nn_health_timeout_sec: float = Field(default=5.0, alias="NN_HEALTH_TIMEOUT_SEC")
    # Unused when remote LLM is configured; kept for backwards-compatible .env
    nn_url: str = Field(default="http://nn:8000", alias="NN_URL")
    # Default provider if DB has no override: gemini | deepseek | qwen | tokenn
    coach_provider: str = Field(default="gemini", alias="COACH_PROVIDER")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-2.5-flash-lite", alias="GEMINI_MODEL")
    gemini_rpd_limit: int = Field(default=1000, alias="GEMINI_RPD_LIMIT")
    gemini_rpm_limit: int = Field(default=15, alias="GEMINI_RPM_LIMIT")
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY")
    deepseek_base_url: str = Field(
        default="https://api.deepseek.com", alias="DEEPSEEK_BASE_URL"
    )
    deepseek_model: str = Field(default="deepseek-chat", alias="DEEPSEEK_MODEL")
    qwen_api_key: str = Field(default="", alias="QWEN_API_KEY")
    qwen_base_url: str = Field(
        default="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        alias="QWEN_BASE_URL",
    )
    qwen_model: str = Field(default="qwen-flash", alias="QWEN_MODEL")
    # Tokenn gateway (OpenAI-compatible Gemini proxy)
    tokenn_api_key: str = Field(default="", alias="TOKENN_API_KEY")
    # Extra Tokenn keys (comma/newline); pooled with TOKENN_API_KEY for quota failover
    tokenn_api_keys: str = Field(default="", alias="TOKENN_API_KEYS")
    tokenn_base_url: str = Field(
        default="https://api.tokenn.pro/v1", alias="TOKENN_BASE_URL"
    )
    tokenn_model: str = Field(default="gemini-3.7-flash", alias="TOKENN_MODEL")
    # Optional stronger model for program_review kind (falls back to provider model)
    program_review_model: str = Field(default="", alias="PROGRAM_REVIEW_MODEL")
    coach_profile_enabled: bool = Field(default=False, alias="COACH_PROFILE_ENABLED")
    coach_live_cooldown_sec: float = Field(default=90.0, alias="COACH_LIVE_COOLDOWN_SEC")
    week_digest_hour: int = Field(default=20, alias="WEEK_DIGEST_HOUR")
    week_digest_weekday: int = Field(default=6, alias="WEEK_DIGEST_WEEKDAY")  # 0=Mon..6=Sun
    # Earliest day for attendance / schedule math (YYYY-MM-DD). Empty → min(User.created_at).
    bot_epoch_date: str | None = Field(default=None, alias="BOT_EPOCH_DATE")
    # Native function calling; empty = auto (try, fall back to GF_ACTION on failure)
    # comma list of provider ids that support tools, or "0"/"off" to disable all
    coach_tools_providers: str = Field(default="", alias="COACH_TOOLS_PROVIDERS")
    agent_max_steps: int = Field(default=24, alias="AGENT_MAX_STEPS")
    # Coach self-feedback (Songularity-style). Off skips the prompt, the tool,
    # and storage. Reflect is a second short call: off | fail | always.
    agent_feedback: bool = Field(default=True, alias="AGENT_FEEDBACK")
    agent_feedback_notify: bool = Field(default=True, alias="AGENT_FEEDBACK_NOTIFY")
    agent_feedback_reflect: str = Field(default="off", alias="AGENT_FEEDBACK_REFLECT")
    # off | daily | weekly — push a short note summary to admins
    agent_feedback_digest: str = Field(default="off", alias="AGENT_FEEDBACK_DIGEST")
    # How long ask_user waits for a button or a text reply before resuming.
    agent_ask_timeout_sec: int = Field(default=600, alias="AGENT_ASK_TIMEOUT_SEC")
    # send_update / first-step ack: max messages per run, then a pause between them.
    agent_live_update_cap: int = Field(default=4, alias="AGENT_LIVE_UPDATE_CAP")
    agent_live_update_interval_sec: float = Field(
        default=2.5, alias="AGENT_LIVE_UPDATE_INTERVAL_SEC"
    )

    @field_validator("admin_telegram_ids", mode="before")
    @classmethod
    def parse_admin_ids(cls, value: object) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [int(v) for v in value]
        if isinstance(value, int):
            return [value]
        text = str(value).strip()
        if not text:
            return []
        return [int(part.strip()) for part in text.split(",") if part.strip()]

    @field_validator("nn_enabled", mode="before")
    @classmethod
    def parse_nn_enabled(cls, value: object) -> bool:
        return _parse_bool(value, default=True)

    @field_validator("coach_profile_enabled", mode="before")
    @classmethod
    def parse_coach_profile(cls, value: object) -> bool:
        return _parse_bool(value, default=False)

    @field_validator("agent_feedback", "agent_feedback_notify", mode="before")
    @classmethod
    def parse_agent_feedback_flag(cls, value: object) -> bool:
        return _parse_bool(value, default=True)

    @field_validator("agent_feedback_reflect", mode="before")
    @classmethod
    def parse_agent_feedback_reflect(cls, value: object) -> str:
        text = str(value or "off").strip().lower()
        if text in {"1", "true", "yes", "on", "always", "all"}:
            return "always"
        if text in {"fail", "error", "errors", "failure"}:
            return "fail"
        return "off"

    @field_validator("agent_feedback_digest", mode="before")
    @classmethod
    def parse_agent_feedback_digest(cls, value: object) -> str:
        text = str(value or "off").strip().lower()
        if text in {"day", "daily", "1", "on"}:
            return "daily"
        if text in {"week", "weekly", "7"}:
            return "weekly"
        return "off"


def _parse_bool(value: object, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    text = str(value).strip().lower()
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    return bool(value)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
