from app.agent_runtime.providers.base import LLMProvider
from app.agent_runtime.providers.claude_provider import ClaudeProvider
from app.agent_runtime.providers.fallback_provider import FallbackProvider
from app.agent_runtime.providers.mock_provider import MockProvider
from app.agent_runtime.providers.ollama_provider import OllamaProvider
from app.agent_runtime.providers.openai_compatible_provider import OpenAICompatibleProvider
from app.core.settings import settings


def get_provider() -> LLMProvider:
    provider_name = settings.llm_provider.lower()
    if provider_name == "fallback":
        return FallbackProvider([_build_provider(name) for name in _fallback_chain()])
    if provider_name in {"anthropic", "anthropic_proxy"}:
        return _build_provider("anthropic_proxy")
    if provider_name == "qwen":
        return _build_provider("qwen")
    if provider_name == "mock":
        return MockProvider()
    if provider_name == "claude":
        return ClaudeProvider()
    if provider_name == "ollama":
        return OllamaProvider()
    raise ValueError(f"Unsupported provider: {settings.llm_provider}")


def _fallback_chain() -> list[str]:
    names = [name.strip().lower() for name in settings.llm_fallback_chain.split(",")]
    return [name for name in names if name]


def _build_provider(name: str) -> LLMProvider:
    if name == "mock":
        return MockProvider()
    if name == "claude":
        return ClaudeProvider()
    if name == "ollama":
        return OllamaProvider()
    if name == "qwen":
        return OpenAICompatibleProvider(
            provider_name="qwen",
            base_url=settings.qwen_base_url,
            api_key=settings.qwen_api_key or settings.dashscope_api_key,
            model=settings.qwen_model,
            timeout_seconds=settings.qwen_timeout_seconds,
        )
    if name in {"anthropic", "anthropic_proxy"}:
        return OpenAICompatibleProvider(
            provider_name="anthropic_proxy",
            base_url=settings.anthropic_base_url,
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model
            or settings.anthropic_default_opus_model
            or settings.anthropic_default_sonnet_model
            or settings.anthropic_default_haiku_model,
            timeout_seconds=settings.anthropic_timeout_seconds,
        )
    raise ValueError(f"Unsupported provider in fallback chain: {name}")
