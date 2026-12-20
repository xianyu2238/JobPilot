"""Read typed settings from environment variables and a local .env file."""

from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JOBPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        validate_assignment=True,
        populate_by_name=True,
    )

    app_name: str = Field(default="JobPilot", min_length=1)
    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_url: SecretStr = Field(default=SecretStr(""))
    database_connect_timeout_seconds: int = Field(default=5, ge=1, le=30)
    redis_url: SecretStr = SecretStr("")
    memory_redis_timeout_seconds: float = Field(default=0.15, gt=0, le=2)
    memory_short_ttl_seconds: int = Field(default=1800, ge=1)
    memory_work_ttl_seconds: int = Field(default=7200, ge=1)
    memory_snapshot_max_bytes: int = Field(default=262144, ge=1024, le=1048576)
    memory_recent_turns: int = Field(default=12, ge=1, le=50)
    memory_allow_remote_embeddings: bool = False
    agent_context_window_tokens: int = Field(default=32768, ge=4096)
    agent_output_tokens: int = Field(default=3000, ge=256, le=3000)
    data_directory: str = "data/documents"
    auth_session_hours: int = Field(default=24, ge=1, le=720)
    browser_origins: str = "http://127.0.0.1:8501,http://localhost:8501"
    langfuse_base_url: str = ""
    langfuse_project_id: str = ""
    langfuse_public_key: SecretStr = Field(default=SecretStr(""), repr=False)
    langfuse_secret_key: SecretStr = Field(default=SecretStr(""), repr=False)
    langfuse_capture_llm_content: bool = False
    langfuse_capture_failed_output: bool = False

    embedding_base_url: str = ""
    embedding_proxy: str = ""
    embedding_api_key: SecretStr = Field(default=SecretStr(""))
    embedding_model: str = Field(default="", max_length=200)
    embedding_dimensions: int | None = Field(default=None, ge=1, le=16000)
    embedding_batch_size: int = Field(default=16, ge=1, le=64)
    embedding_timeout_seconds: float = Field(default=60, ge=1, le=180)
    embedding_max_text_chars: int = Field(default=6000, ge=100, le=30000)
    embedding_reuse_llm_key: bool = False
    embedding_send_dimensions: bool = False
    embedding_query_instruction: str = Field(default="", max_length=500)

    reranker_model_directory: str = "data/reranker/bge-reranker-v2-m3"
    reranker_min_score: float = Field(default=0.1, ge=0, le=1)

    llm_base_url: str = ""
    llm_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("JOBPILOT_LLM_API_KEY", "AIHUBMIX_API_KEY"),
    )
    llm_model: str = ""
    vision_model: str = ""
    llm_json_mode: bool = True
    llm_enable_thinking: bool = False
    llm_proxy: str = ""
    llm_timeout_seconds: float = Field(default=90, ge=1, le=180)
    parse_budget_seconds: float = Field(default=300, ge=1, le=600)
    agent_timeout_seconds: float = Field(default=120, ge=1, le=300)
    agent_max_tool_calls: int = Field(default=4, ge=1, le=10)
    boss_connection_ttl_seconds: int = Field(default=86400, ge=1)
    boss_timeout_seconds: float = Field(default=30, ge=5, le=90)
    boss_cache_seconds: int = Field(default=300, ge=0, le=3600)
    boss_browser_channel: str = "msedge"
    boss_storage_state_path: str = "data/boss/storage_state.json"
    boss_collector: Literal["drission", "playwright"] = "drission"
    boss_profile_path: str = "data/boss/browser_profile"
    boss_browser_executable: str = ""
    max_file_mb: int = Field(default=5, ge=1, le=20)
    max_pdf_pages: int = Field(default=5, ge=1, le=10)
    max_image_pixels: int = Field(default=12_000_000, ge=1000, le=25_000_000)
    max_text_chars: int = Field(default=30_000, ge=100, le=100_000)
    ocr_confidence_threshold: float = Field(default=0.85, ge=0, le=1)
    ocr_threads: int = Field(default=4, ge=1, le=16)
    store_capacity: int = Field(default=20, ge=1, le=100)
    store_ttl_seconds: int = Field(default=3600, ge=1, le=86400)
    api_base_url: str = "http://127.0.0.1:8000"
    resume_generation_base_url: str = "https://aihubmix.com/v1"
    resume_generation_model: str = "deepseek-v4.1-flash-1017"
    resume_generation_api_key: SecretStr = Field(default=SecretStr(""), validation_alias=AliasChoices("JOBPILOT_RESUME_GENERATION_API_KEY", "AIHUBMIX_API_KEY"))
    resume_generation_timeout_seconds: float = Field(default=180, ge=1, le=300)
    resume_generation_max_tokens: int = Field(default=24000, ge=2000, le=32000)
    resume_generation_enable_thinking: bool = False

    @field_validator("embedding_dimensions", mode="before")
    @classmethod
    def empty_embedding_dimensions(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("llm_base_url", "llm_proxy", "api_base_url", "resume_generation_base_url", "embedding_base_url",
                     "embedding_proxy", "langfuse_base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        from urllib.parse import urlsplit

        value = value.strip().rstrip("/")
        if value:
            url = urlsplit(value)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("Use an HTTP(S) URL without credentials, query, or fragment")
        return value
