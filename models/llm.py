"""LLM initialization module.

Factory for LangChain model integrations and OpenAI-compatible providers.
Reads the active provider's config from ``settings.active_llm_*``.
"""

import logging
import uuid

import httpx
from langchain_openai.chat_models.base import BaseChatOpenAI

from config import settings
from models.cancellable import CancellableChatOpenAI as ChatOpenAI
from models.deepseek import DeepSeekChat
from models.session import current_session

logger = logging.getLogger(__name__)

# Startup rejects unknown providers; direct script callers still get one warning.
_WARNED_PROVIDERS: set[str] = set()


def _thinking_extra(provider: str, thinking: bool, model: str = "") -> dict:
    """Translate per-call control using the provider and model's accepted dialect.

    The opencode DeepSeek endpoint accepts thinking.type. Its MiniMax endpoint
    rejects that field, so other gateway model families keep provider defaults.
    """
    if provider == "qwen":
        return {"enable_thinking": bool(thinking)}
    if provider == "deepseek" or (provider == "opencode" and model.startswith("deepseek-")):
        return {"thinking": {"type": "enabled" if thinking else "disabled"}}
    if provider == "opencode":
        return {}
    if provider not in _WARNED_PROVIDERS:
        _WARNED_PROVIDERS.add(provider)
        logger.warning(
            "[llm] provider=%r 没有思考开关的译法 ⇒ 这一次的 `enable_thinking=%s` "
            "未发送到上游（本进程只报一次）；接入新服务商时需核对其参数方言和消息回放契约。",
            provider, thinking)
    return {}


def _provider_headers(provider: str) -> dict:
    """OpenCode requires conversation affinity; unbound calls get an isolated identifier."""
    if (provider or "").strip().lower() == "opencode":
        return {"x-opencode-session": current_session() or uuid.uuid4().hex,
                "User-Agent": "saudade-blog-agent/1.0"}
    return {}


# DeepSeek uses JSON mode; callers must include the output contract in its prompt.
_JSON_OBJECT_PROVIDERS = frozenset({"deepseek"})
_JSON_SCHEMA_PROVIDERS = frozenset({"qwen", "openai", "opencode"})
DIALECT_PROVIDERS = _JSON_OBJECT_PROVIDERS | _JSON_SCHEMA_PROVIDERS
_WARNED_FORMAT_PROVIDERS: set[str] = set()


def response_format(provider: str, schema: dict, *, name: str = "result", model: str = "") -> dict:
    """Select the provider and model's supported structured-output dialect."""
    key = (provider or "").strip().lower()
    if key in _JSON_OBJECT_PROVIDERS or (key == "opencode" and model.startswith("deepseek-")):
        return {"type": "json_object"}
    if key not in DIALECT_PROVIDERS and key not in _WARNED_FORMAT_PROVIDERS:
        _WARNED_FORMAT_PROVIDERS.add(key)
        logger.warning(
            "[llm] provider=%r 的结构化输出方言没登记 ⇒ 按默认 json_schema 走"
            "（本进程只报一次）；接入新服务商前需验证并登记结构化输出契约。", provider)
    return {"type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": schema}}


def get_llm(*, provider: str | None = None, **kwargs) -> BaseChatOpenAI:
    """Create and return a configured LLM instance.

    The active provider is selected via ``provider`` or the ``LLM_PROVIDER`` env var.
    Each provider keeps its own
    ``*_API_KEY``, ``*_BASE_URL`` and ``*_MODEL`` environment variables.

    Args:
        provider: Optional explicit provider name (`deepseek|qwen|openai|opencode`).
        **kwargs: Override any default setting (model, base_url, etc.).

    Returns:
        BaseChatOpenAI: A LangChain model connected to the configured API.
    """
    active_provider = (provider or settings._provider_prefix).strip().lower()
    if provider is not None:
        _, default_model, default_base_url, default_api_key = settings.resolve_provider_config(
            active_provider
        )
    else:
        default_model = settings.active_llm_model
        default_base_url = settings.active_llm_base_url
        default_api_key = settings.active_llm_api_key

    # Control thinking and seeds per call; zero means no seed parameter.
    thinking = kwargs.pop("enable_thinking", settings.llm_enable_thinking)
    seed = kwargs.pop("seed", settings.llm_seed)
    raw_timeout = kwargs.pop("timeout", settings.llm_timeout)
    graded_timeout = (
        raw_timeout
        if isinstance(raw_timeout, httpx.Timeout)
        else httpx.Timeout(float(raw_timeout), connect=min(10.0, float(raw_timeout)))
    )
    params = {
        "model": kwargs.pop("model", default_model),
        "api_key": kwargs.pop("api_key", default_api_key),
        "base_url": kwargs.pop("base_url", default_base_url),
        "temperature": kwargs.pop("temperature", settings.llm_temperature),
        "max_tokens": kwargs.pop("max_tokens", settings.llm_max_tokens),
        "streaming": kwargs.pop("streaming", settings.llm_streaming),
        "stream_usage": kwargs.pop("stream_usage", True),
        "verbose": kwargs.pop("verbose", settings.agent_verbose),
        # Graded timeout (fast connect fail + bounded read stall) and bounded transient retries.
        "timeout": graded_timeout,
        "max_retries": kwargs.pop("max_retries", 2),
        **kwargs,
    }
    # Provider-specific thinking fields belong in extra_body. Preserve caller fields:
    # strict providers require consistent reasoning metadata when replaying tool calls.
    _extra = dict(params.get("extra_body") or {})
    _extra.update(_thinking_extra(active_provider, thinking, params["model"]))
    if _extra:
        params["extra_body"] = _extra
    # Session affinity and caller headers share the same SDK client configuration.
    _hdrs = dict(params.get("default_headers") or {})
    _hdrs.update(_provider_headers(active_provider))
    if _hdrs:
        params["default_headers"] = _hdrs
    if seed:
        params["seed"] = int(seed)
    client = (DeepSeekChat if active_provider in {"deepseek", "opencode"}
              and params["model"].startswith("deepseek-") else ChatOpenAI)
    return client(**params)


def get_fallback_llm(**kwargs) -> BaseChatOpenAI | None:
    """Return the configured fallback LLM when `LLM_FALLBACK_PROVIDER` is enabled."""
    if not settings.fallback_llm_configured:
        return None
    prov, model, base_url, api_key = settings.resolve_provider_config(
        settings.llm_fallback_provider,
        model=settings.llm_fallback_model,
        base_url=settings.llm_fallback_base_url,
        api_key=settings.llm_fallback_api_key,
    )
    return get_llm(
        provider=prov,
        model=model,
        base_url=base_url,
        api_key=api_key,
        **kwargs,
    )
