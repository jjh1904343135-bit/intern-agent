from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from app.core.providers.base import LLMProvider
from app.core.providers.models import AgentMessage, ModelTurn, ToolSpec


@dataclass
class ProviderFailure:
    provider: str
    reason: str


class FallbackProvider(LLMProvider):
    """Try providers in order and fail over only when the current provider is unusable."""

    def __init__(self, providers: list[LLMProvider]) -> None:
        self.providers = providers
        self.last_successful_provider: str | None = None
        self.last_failures: list[ProviderFailure] = []
        self._pinned_runs: dict[str, LLMProvider] = {}

    @property
    def name(self) -> str:
        return "fallback"

    @property
    def configured(self) -> bool:
        return any(provider.configured for provider in self.providers)

    @property
    def supports_stream(self) -> bool:
        return any(provider.configured and provider.supports_stream for provider in self.providers)

    @property
    def base_url(self) -> str | None:
        provider = self._first_configured_provider()
        return provider.base_url if provider else None

    @property
    def model(self) -> str | None:
        parts = [
            f"{provider.name}:{provider.model}"
            for provider in self.providers
            if provider.configured and provider.model
        ]
        return " -> ".join(parts) if parts else None

    @property
    def transport(self) -> str | None:
        return "fallback_chain"

    async def generate(self, prompt: str, **kwargs: Any) -> str:
        failures: list[ProviderFailure] = []
        for provider in self._configured_providers():
            try:
                content = await provider.generate(prompt, **kwargs)
                if not content.strip():
                    raise RuntimeError("model returned empty content")
                self.last_successful_provider = provider.name
                self.last_failures = failures
                return content.strip()
            except Exception as exc:  # noqa: BLE001 - provider boundary intentionally normalizes failures.
                failures.append(ProviderFailure(provider=provider.name, reason=str(exc)))

        self.last_successful_provider = None
        self.last_failures = failures
        raise RuntimeError(self._format_failures(failures))

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        failures: list[ProviderFailure] = []
        for provider in self._configured_providers():
            emitted = False
            try:
                if provider.supports_stream:
                    async for chunk in provider.stream_generate(prompt, **kwargs):
                        emitted = True
                        yield chunk
                else:
                    content = await provider.generate(prompt, **kwargs)
                    if content.strip():
                        emitted = True
                        yield content.strip()

                if emitted:
                    self.last_successful_provider = provider.name
                    self.last_failures = failures
                    return
                raise RuntimeError("model returned empty content")
            except Exception as exc:  # noqa: BLE001 - provider boundary intentionally normalizes failures.
                if emitted:
                    self.last_successful_provider = None
                    self.last_failures = failures + [ProviderFailure(provider=provider.name, reason=str(exc))]
                    raise
                failures.append(ProviderFailure(provider=provider.name, reason=str(exc)))

        self.last_successful_provider = None
        self.last_failures = failures
        raise RuntimeError(self._format_failures(failures))

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        run_id = str(kwargs.pop("run_id", "") or "")
        pinned = self._pinned_runs.get(run_id) if run_id else None
        providers = [pinned] if pinned is not None else self._configured_providers()
        failures: list[ProviderFailure] = []
        for provider in providers:
            try:
                turn = await provider.complete(
                    messages,
                    tools=tools,
                    response_schema=response_schema,
                    **kwargs,
                )
                self.last_successful_provider = provider.name
                self.last_failures = failures
                if run_id and pinned is None:
                    if len(self._pinned_runs) >= 256:
                        self._pinned_runs.pop(next(iter(self._pinned_runs)))
                    self._pinned_runs[run_id] = provider
                return turn
            except Exception as exc:  # noqa: BLE001 - normalize provider failures.
                failures.append(ProviderFailure(provider=provider.name, reason=str(exc)))
                if pinned is not None:
                    break
        self.last_successful_provider = None
        self.last_failures = failures
        raise RuntimeError(self._format_failures(failures))

    async def diagnose(self) -> dict[str, Any]:
        chain: list[dict[str, Any]] = []
        any_reachable = False
        last_error: str | None = "no configured provider"
        for provider in self.providers:
            if not provider.configured:
                chain.append(
                    {
                        "provider": provider.name,
                        "configured": False,
                        "reachable": False,
                        "model": provider.model,
                        "transport": provider.transport,
                        "last_error": "provider not configured",
                    }
                )
                continue

            diagnostics = await provider.diagnose()
            reachable = bool(diagnostics.get("reachable"))
            any_reachable = any_reachable or reachable
            if reachable:
                last_error = None
            elif last_error is None:
                last_error = str(diagnostics.get("last_error") or "provider unreachable")

            chain.append(
                {
                    "provider": provider.name,
                    "configured": True,
                    "reachable": reachable,
                    "model": provider.model,
                    "transport": provider.transport,
                    "last_error": diagnostics.get("last_error"),
                }
            )

        return {
            "reachable": any_reachable,
            "tag_reachable": any_reachable,
            "generation_reachable": any_reachable,
            "last_error": last_error,
            "chain": chain,
        }

    def _configured_providers(self) -> list[LLMProvider]:
        return [provider for provider in self.providers if provider.configured]

    def _first_configured_provider(self) -> LLMProvider | None:
        return next((provider for provider in self.providers if provider.configured), None)

    @staticmethod
    def _format_failures(failures: list[ProviderFailure]) -> str:
        if not failures:
            return "No configured LLM provider in fallback chain"
        return "; ".join(f"{failure.provider}: {failure.reason}" for failure in failures)
