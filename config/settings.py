"""Application configuration using pydantic-settings.

Each LLM provider keeps its own environment variables.
Set ``LLM_PROVIDER=deepseek|qwen|openai|opencode`` to choose the active one.
"""

import os
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ── Provider registry ──────────────────────────────────────────────
# Maps provider name → (env_prefix, default_model, default_base_url)
PROVIDER_DEFAULTS = {
    "deepseek": {
        "model": "deepseek-v4-flash",
        "base_url": "https://api.deepseek.com",
    },
    "qwen": {
        "model": "qwen3.6-flash",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    },
    "openai": {
        "model": "gpt-4o",
        "base_url": "https://api.openai.com/v1",
    },
    # OpenCode requires a session header; models.llm adds it to compatible requests.
    "opencode": {
        "model": "deepseek-v4.1-flash",
        "base_url": "https://opencode.ai/zen/go/v1",
    },
}

KNOWN_LLM_PROVIDERS = frozenset(PROVIDER_DEFAULTS)


SUMMARY_MAX_CHARS = 12000


def check_retired_runtime(value, key):
    """Reject retired runtime selectors instead of silently accepting old labels."""
    if value is not None:
        raise ValueError(f"{key} is retired; remove it. Runtime selection is no longer supported.")


class Settings(BaseSettings):
    """Global application settings loaded from environment variables / .env file."""

    model_config = SettingsConfigDict(
        # Offline tests ignore local deployment configuration.
        env_file=None if os.environ.get("SAUDADE_IGNORE_ENV_FILE") else ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    # ── Provider selection ─────────────────────────────────────────
    llm_provider: str = "qwen"

    # ── DeepSeek ───────────────────────────────────────────────────
    deepseek_api_key: str = ""
    deepseek_base_url: str = PROVIDER_DEFAULTS["deepseek"]["base_url"]
    deepseek_model: str = PROVIDER_DEFAULTS["deepseek"]["model"]

    # ── Qwen (通义千问) ────────────────────────────────────────────
    qwen_api_key: str = ""
    qwen_base_url: str = PROVIDER_DEFAULTS["qwen"]["base_url"]
    qwen_model: str = PROVIDER_DEFAULTS["qwen"]["model"]

    # ── OpenAI ─────────────────────────────────────────────────────
    openai_api_key: str = ""
    openai_base_url: str = PROVIDER_DEFAULTS["openai"]["base_url"]
    openai_model: str = PROVIDER_DEFAULTS["openai"]["model"]

    # ── opencode zen ───────────────────────────────────────────────
    opencode_api_key: str = ""
    opencode_base_url: str = PROVIDER_DEFAULTS["opencode"]["base_url"]
    opencode_model: str = PROVIDER_DEFAULTS["opencode"]["model"]

    # ── Shared LLM params ─────────────────────────────────────────
    llm_temperature: float = 0.7
    llm_max_tokens: int = 8192
    llm_streaming: bool = True
    # End a stalled model request before the outer stream idle deadline can disconnect it.
    llm_timeout: float = Field(default=45.0, gt=0)
    # Defaults for direct SDK clients. Runtime and side tasks set their own modes.
    llm_enable_thinking: bool = True
    # Zero leaves sampling to the provider.
    llm_seed: int = 0

    # Agent request budgets include cached input tokens.
    # Deployment sets the verified endpoint capacity; unknown models stay conservative.
    agent_context_tokens: int = Field(default=128000, gt=0)
    # Application working input is independent of the provider's model window.
    agent_input_tokens: int = Field(default=128000, gt=0)
    agent_task_tokens: int = Field(default=1000000, gt=0)
    agent_task_seconds: int = Field(default=300, gt=0)
    agent_model_calls: int = Field(default=12, ge=2)
    agent_tool_calls: int = Field(default=16, gt=0)
    agent_reasoning_effort: Literal["none", "low", "high", "max"] = "low"
    agent_output_tokens: int = Field(default=4096, ge=128)
    agent_extended_output_tokens: int = Field(default=8192, ge=128)
    agent_output_material_threshold: int = Field(default=4096, ge=128)
    agent_tool_result_tokens: int = Field(default=24000, ge=128)
    # Additional domain schemas; fixed tools/discovery remain in the complete request budget.
    agent_tool_schema_tokens: int = Field(default=4096, ge=128)
    agent_summary_output_tokens: int = Field(default=4096, ge=128)
    agent_compaction_trigger: float = Field(default=0.8, gt=0, lt=1)
    agent_compaction_target: float = Field(default=0.4, gt=0, lt=1)
    agent_verbose: bool = True

    @model_validator(mode="after")
    def validate_output_budgets(self):
        ceiling = min(self.agent_context_tokens, self.agent_task_tokens)
        if max(self.agent_output_tokens, self.agent_summary_output_tokens) >= ceiling:
            raise ValueError("Agent output limits must leave room for input tokens")
        if self.agent_compaction_target >= self.agent_compaction_trigger:
            raise ValueError("Compaction target must be below its trigger")
        return self

    @model_validator(mode="before")
    @classmethod
    def reject_retired_runtime(cls, values):
        # .env extras reach this validator; unknown process variables do not.
        selection = next((v for k, v in values.items() if k.lower() == "agent_arm"),
                         os.environ.get("AGENT_ARM"))
        check_retired_runtime(selection, "AGENT_ARM")
        if (any(key.lower() == "agent_require_assertion" for key in values)
                or "AGENT_REQUIRE_ASSERTION" in os.environ):
            raise ValueError("AGENT_REQUIRE_ASSERTION is retired; remove it. "
                             "Verified host assertions are always required.")
        return values

    # ── HTTP admission and deadlines ────────────────────────────────
    stream_idle_timeout: float = Field(default=120.0, gt=0,
                                       validation_alias="AGENT_STREAM_IDLE_TIMEOUT")
    stream_total_timeout: float = Field(default=300.0, gt=0,
                                        validation_alias="AGENT_STREAM_TOTAL_TIMEOUT")
    max_body_bytes: int = Field(default=12 * 1024 * 1024, gt=0,
                                validation_alias="AGENT_MAX_BODY_BYTES")
    max_concurrent_streams: int = Field(default=8, gt=0, validation_alias="AGENT_MAX_CONCURRENT")
    review_concurrency: int = Field(default=4, gt=0, validation_alias="AGENT_MAX_REVIEW")

    # ── IoT 设备服务（ESP32 OLED 显示等）─────────────────────────────
    # Independent identity and approval keys; backend capabilities are host-issued.
    confirmation_secret: str = Field(default="", validation_alias="AGENT_CONFIRM_SECRET")
    agent_assertion_secret: str = ""
    delegation_dir: str = "data/delegations"

    device_service_url: str = "http://127.0.0.1:3000/api/device-gateway"
    # Optional demo device integration; hide unavailable tools and routes.
    iot_enabled: bool = False

    # Call the host backend with the verified caller identity.
    agent_admin_base: str = "http://127.0.0.1:3000"

    # Public host API used by tools and retrieval.
    blog_api_base: str = "http://127.0.0.1:3000/api/public"
    # Optional service-network transport; browser destinations still use blog_api_base.
    blog_internal_api_base: str = ""

    # Optional vector retrieval configuration.
    # Changing embedding space requires rebuilding stored vectors.
    rag_hybrid_enabled: bool = False       # RAG_HYBRID_ENABLED=1/true/yes/on
    embedding_api_key: str = ""            # EMBEDDING_API_KEY
    embedding_base_url: str = ""           # EMBEDDING_BASE_URL（留空 = SDK 默认端点）
    embedding_model: str = ""
    # Zero omits dimensions; a positive value validates every returned vector length.
    embedding_dim: int = 0
    embedding_batch_size: int = 10
    embedding_timeout: float = 15.0
    embedding_profile: str = ""
    # Visitor query vectors have a bounded memory cache, separate from corpus storage.
    embedding_query_cache: int = 256
    rrf_k: int = 60
    rag_context_mode: Literal["window", "parent", "neighbors"] = "window"
    rag_context_tokens: int = Field(default=1024, ge=1, le=16384)
    rag_vector_dsn: str = ""
    rag_vector_collection: str = "blog-public"

    # ── Logging ─────────────────────────────────────────────────────
    log_level: str = "INFO"

    # Relative storage follows the application's working directory; deployments may override it.
    trace_dir: str = "data/traces"
    # Optional PostgreSQL conversation persistence. Empty disables persistence;
    # invalid configuration aborts startup without an in-memory fallback.
    # Use a separate database: framework setup manages its own schema.
    checkpoint_dsn: str = ""               # CHECKPOINT_DSN
    # Reject a business database name supplied by the deployment.
    checkpoint_forbid_db: str = ""         # CHECKPOINT_FORBID_DB

    # Optional durable administrator jobs. The worker owns DBOS lifecycle;
    # HTTP processes use its database client, without starting schedulers.
    scheduling_enabled: bool = False
    scheduling_dsn: str = ""

    # Dedicated Blog Management MCP API (for Gemini CLI / Antigravity / remote MCP clients).
    # Fail-closed when mcp_blog_api_token is empty; never exposes shell or code-edit tools.
    public_base_url: str = ""
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    rag_webhook_secret: str = ""
    mcp_mint_secret: str = ""
    internal_message_secret: str = ""
    mcp_blog_api_token: str = ""
    mcp_oauth_signing_secret: str = ""
    mcp_oauth_allowed_redirect_hosts: str = (
        "gemini.google.com,aistudio.google.com,vertexaisearch.cloud.google.com,"
        "claude.ai,chatgpt.com,localhost,127.0.0.1"
    )
    mcp_blog_admin_uid: int = Field(default=1, ge=1)
    mcp_blog_allow_destructive: bool = False
    mcp_blog_policy: Literal["read_only", "readonly", "standard", "full"] = "read_only"

    # Background S4 incremental RAG sync & 0-token health watchdog.
    rag_incremental_enabled: bool = True
    rag_incremental_interval_seconds: int = Field(default=60, ge=10, le=3600)
    watchdog_enabled: bool = True
    watchdog_interval_seconds: int = Field(default=900, ge=60, le=86400)
    watchdog_disk_warn_pct: float = Field(default=85.0, ge=50.0, le=99.0)
    watchdog_mem_warn_pct: float = Field(default=90.0, ge=50.0, le=99.0)
    watchdog_webhook_url: str = ""

    # ── Active provider helpers ─────────────────────────────────────

    @property
    def _provider_prefix(self) -> str:
        """Normalize provider names consistently for validation and lookup."""
        return (self.llm_provider or "").strip().lower()

    def check_provider(self) -> str:
        """Reject unsupported providers before building the runtime."""
        prov = self._provider_prefix
        if prov not in KNOWN_LLM_PROVIDERS:
            raise ValueError(
                f"LLM_PROVIDER={self.llm_provider!r} 不是已知的服务商"
                f"（只有 {sorted(KNOWN_LLM_PROVIDERS)}）——拒绝启动。"
                "不回退默认：静默回退会把'这一刻是谁在跑'从日志里抹掉，"
                "而且此后每一条请求都会以某种方式不对（`/health` 不会报错）。")
        return prov

    @property
    def active_llm_api_key(self) -> str:
        return getattr(self, f"{self._provider_prefix}_api_key")

    @property
    def active_llm_base_url(self) -> str:
        return getattr(self, f"{self._provider_prefix}_base_url")

    @property
    def active_llm_model(self) -> str:
        return getattr(self, f"{self._provider_prefix}_model")

    @property
    def is_api_key_configured(self) -> bool:
        key = self.active_llm_api_key
        return bool(key) and key != "your-api-key-here"

    @property
    def embedding_configured(self) -> bool:
        """Whether the active embedding provider has usable credentials."""
        key = self.embedding_api_key.strip()
        return bool(key) and key != "your-api-key-here" and bool(self.embedding_model.strip())


settings = Settings()

