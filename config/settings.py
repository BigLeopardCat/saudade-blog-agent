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

    # ── Optional Fallback LLM (auto-failover on transient 429/5xx/timeout) ──
    llm_fallback_provider: str = ""
    llm_fallback_model: str = ""
    llm_fallback_base_url: str = ""
    llm_fallback_api_key: str = ""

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

    agent_verbose: bool = True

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

    # ── IoT 设备服务（ESP32 OLED 显示等）─────────────────────────────
    agent_assertion_secret: str = ""
    run_settle_secret: str = ""
    delegation_dir: str = "data/delegations"

    device_service_url: str = "http://127.0.0.1:3000/api/device-gateway"
    # Optional demo device integration; hide unavailable tools and routes.
    iot_enabled: bool = False

    # Call the host backend with the verified caller identity.
    agent_admin_base: str = "http://127.0.0.1:3000"
    # Optional service-network transport; browser destinations still use public origin.
    blog_internal_api_base: str = ""
    # Optional runtime JSON manifest for interactive site tours & what's-new updates.
    site_tours_file: str = ""
    # Optional runtime JSON business playbook (domain rules + agent SOP + micro-tour links).
    business_playbook_file: str = ""

    # Optional vector retrieval configuration.
    # Changing embedding space requires rebuilding stored vectors.
    rag_hybrid_enabled: bool = False       # RAG_HYBRID_ENABLED=1/true/yes/on
    embedding_api_key: str = ""            # EMBEDDING_API_KEY
    embedding_base_url: str = ""           # EMBEDDING_BASE_URL（留空 = SDK 默认端点）
    embedding_model: str = ""
    embedding_profile: str = ""            # EMBEDDING_PROFILE（JSON 路径）
    embedding_query_prefix: str = ""       # 可选覆盖 profile 中的 query_prefix
    embedding_batch_size: int = 10
    embedding_timeout: float = 15.0
    rrf_k: int = 60

    # ── Logging ─────────────────────────────────────────────────────
    log_level: str = "INFO"

    # Relative storage follows the application's working directory; deployments may override it.
    trace_dir: str = "data/traces"
    # Optional PostgreSQL conversation persistence. Empty disables persistence;
    # invalid configuration aborts startup without an in-memory fallback.
    # Use a separate database: framework setup manages its own schema.
    checkpoint_dsn: str = ""               # CHECKPOINT_DSN

    # Optional durable administrator jobs. The worker owns DBOS lifecycle;
    # HTTP processes use its database client, without starting schedulers.
    scheduling_enabled: bool = False
    scheduling_dsn: str = ""
    pretriage_enabled: bool = True
    pretriage_sweep_interval_seconds: int = 120
    pretriage_owner_uid: int = 1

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
        "oauth-redirect.googleusercontent.com,claude.ai,chatgpt.com,localhost,127.0.0.1"
    )
    mcp_blog_admin_uid: int = Field(default=1, ge=1)
    mcp_blog_allow_destructive: bool = False
    mcp_blog_policy: Literal["read_only", "readonly", "standard", "full"] = "read_only"

    # Background S4 incremental RAG sync, 0-token health watchdog & opt-in L3 drafter.
    rag_incremental_enabled: bool = True
    rag_incremental_interval_seconds: int = Field(default=60, ge=10, le=3600)
    watchdog_enabled: bool = True
    watchdog_interval_seconds: int = Field(default=900, ge=60, le=86400)
    watchdog_disk_warn_pct: float = Field(default=85.0, ge=50.0, le=99.0)
    watchdog_mem_warn_pct: float = Field(default=90.0, ge=50.0, le=99.0)
    watchdog_webhook_url: str = ""
    steward_drafter_enabled: bool = False

    # Optional Langfuse Cloud / self-hosted OTLP & Scores observability.
    langfuse_base_url: str = ""
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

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

    def resolve_provider_config(
        self,
        provider: str,
        *,
        model: str = "",
        base_url: str = "",
        api_key: str = "",
    ) -> tuple[str, str, str, str]:
        """Resolve `(provider, model, base_url, api_key)` for any known provider."""
        prov = (provider or "").strip().lower()
        if prov not in KNOWN_LLM_PROVIDERS:
            raise ValueError(
                f"Unknown LLM provider {provider!r}; expected {sorted(KNOWN_LLM_PROVIDERS)}"
            )
        resolved_model = (model or getattr(self, f"{prov}_model", "")).strip()
        resolved_base = (base_url or getattr(self, f"{prov}_base_url", "")).strip()
        resolved_key = (api_key or getattr(self, f"{prov}_api_key", "")).strip()
        return prov, resolved_model, resolved_base, resolved_key

    @property
    def fallback_llm_configured(self) -> bool:
        """Whether a distinct fallback provider/model with valid credentials is configured."""
        raw_prov = (self.llm_fallback_provider or "").strip().lower()
        if not raw_prov or raw_prov not in KNOWN_LLM_PROVIDERS:
            return False
        prov, model, _base, key = self.resolve_provider_config(
            raw_prov,
            model=self.llm_fallback_model,
            base_url=self.llm_fallback_base_url,
            api_key=self.llm_fallback_api_key,
        )
        if not key or key == "your-api-key-here" or not model:
            return False
        return (prov, model) != (self._provider_prefix, self.active_llm_model)

    @property
    def embedding_configured(self) -> bool:
        """Whether the active embedding provider has usable credentials."""
        key = self.embedding_api_key.strip()
        return bool(key) and key != "your-api-key-here" and bool(self.embedding_model.strip())


settings = Settings()

