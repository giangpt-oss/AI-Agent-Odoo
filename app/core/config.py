import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator

_BASE_DIR = Path(__file__).resolve().parent.parent.parent
_ENV_FILE = str(_BASE_DIR / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_ENV_FILE, ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    # Application
    APP_NAME: str = "Enterprise-AI-Agent"
    APP_ENV: Literal["development", "staging", "production"] = "development"
    APP_SECRET_KEY: str = "change-this-super-secret-key-in-production-min-32-chars"
    DEBUG: bool = Field(default=False, validation_alias="APP_DEBUG")
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # Database & Cache
    DATABASE_URL: str = "postgresql+asyncpg://postgres:odoo@localhost:5432/ai_agent_db"
    REDIS_URL: str = "redis://localhost:6379/0"

    # LLM Providers
    GEMINI_API_KEY: str | None = None
    OPENAI_API_KEY: str | None = None
    GROQ_API_KEY: str | None = None
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    SAMBANOVA_API_KEY: str | None = None
    SAMBANOVA_BASE_URL: str = "https://api.sambanova.ai/v1"
    A6API_API_KEY: str | None = None
    A6API_BASE_URL: str = "https://api.a6api.com/v1"
    A6API_MODEL: str = "gpt-6.2-sol"
    DEFAULT_LLM_PROVIDER: Literal["gemini", "openai", "groq", "sambanova", "a6api"] = "gemini"
    DEFAULT_LLM_MODEL: str = "gemini-3.5-flash-lite"
    RAG_TOP_K_DENSE: int = 20
    RAG_TOP_K_SPARSE: int = 20
    RAG_TOP_K_FINAL: int = 5
    RAG_CHUNK_CHARS: int = 3000
    RAG_CHUNK_OVERLAP: int = 200
    INTENT_LLM_MODEL: str | None = None
    ENABLE_TWO_STAGE_ROUTER: bool = False
    ROUTER_LLM_MODEL: str | None = None
    ROUTER_CONFIDENCE_THRESHOLD: float = 0.6
    ROUTER_TIMEOUT_SECONDS: float = 12.0
    ENABLE_REACT_LOOP: bool = False
    REACT_MAX_ITERATIONS: int = 4
    REACT_TIME_BUDGET_SECONDS: float = 24.0

    # Telegram Bot
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_WEBHOOK_SECRET: str = "default-secret"

    # Odoo Cloud (External ERP API)
    ODOO_URL: str = "https://your-company.odoo.com"
    ODOO_DB: str = "odoo"
    ODOO_ADMIN_USERNAME: str = "bot_agent@company.com"
    ODOO_USERNAME: str | None = None
    ODOO_API_KEY: str = ""
    ODOO_WEBHOOK_SECRET: str = ""

    @property
    def odoo_user(self) -> str:
        return self.ODOO_USERNAME or self.ODOO_ADMIN_USERNAME


    # Google Integration
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/oauth/google/callback"

    # Security & Encryption
    TOKEN_ENCRYPTION_KEY: str = "W3u59Z0b-4j_1KqgW72Z46v1qG8k0e3HwKxP0aM9tN4="

    # Integration Mode: 'direct' or 'gateway'
    INTEGRATION_MODE: Literal["direct", "gateway"] = "direct"

    # Gateway Integration Settings
    GATEWAY_BASE_URL: str = "http://127.0.0.1:8080"
    WORKSPACE_BACKGROUND_READS: bool = False
    DRIVE_INDEX_ENABLED: bool = False
    GATEWAY_TO_AGENT_SECRET: str = ""
    AGENT_TO_GATEWAY_SECRET: str = ""

    ENABLE_REPORTING: bool = False
    ENABLE_QUOTATIONS: bool = False
    ENABLE_BUSINESS_ACTIONS: bool = False
    ENABLE_QUOTATION_APPROVAL_FLOW: bool = False

    # Emergency Kill Switch
    EMERGENCY_KILL_SWITCH: bool = False

    @model_validator(mode="after")
    def validate_gateway_mode_secrets(self) -> "Settings":
        if self.INTEGRATION_MODE == "gateway":
            if not self.GATEWAY_TO_AGENT_SECRET or not self.AGENT_TO_GATEWAY_SECRET:
                raise ValueError("GATEWAY_TO_AGENT_SECRET và AGENT_TO_GATEWAY_SECRET bắt buộc phải có khi chạy INTEGRATION_MODE=gateway.")
            if len(self.GATEWAY_TO_AGENT_SECRET) < 32 or len(self.AGENT_TO_GATEWAY_SECRET) < 32:
                raise ValueError("Cả 2 service secret phải có độ dài tối thiểu 32 ký tự.")
            if self.GATEWAY_TO_AGENT_SECRET == self.AGENT_TO_GATEWAY_SECRET:
                raise ValueError("GATEWAY_TO_AGENT_SECRET và AGENT_TO_GATEWAY_SECRET phải khác nhau (different/distinct).")
        return self


@lru_cache()
def get_settings() -> Settings:
    return Settings()
