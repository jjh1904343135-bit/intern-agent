from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from app.agent_runtime.providers.base import LLMProvider
from app.agent_runtime.contracts import AgentMessage, ModelTurn, ToolCall, ToolSpec


@dataclass
class CompatibleProviderError(Exception):
    message: str
    error_type: str = "provider_error"


class OpenAICompatibleProvider(LLMProvider):
    """Provider for DashScope/Qwen and local OpenAI-compatible proxy services."""

    def __init__(
        self,
        *,
        provider_name: str,
        base_url: str | None,
        api_key: str | None,
        model: str | None,
        timeout_seconds: int = 90,
    ) -> None:
        self._provider_name = provider_name
        self._base_url = base_url.rstrip("/") if base_url else None
        self._api_key = api_key
        self._model = model
        self._timeout_seconds = timeout_seconds

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._api_key and self._model)

    @property
    def supports_stream(self) -> bool:
        return True

    @property
    def base_url(self) -> str | None:
        return self._base_url

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def transport(self) -> str | None:
        return "openai_chat"

    async def diagnose(self) -> dict[str, Any]:
        if not self.configured:
            return {"reachable": False, "last_error": "provider not configured"}

        try:
            content = await self._generate_text(
                "请只回复 ok",
                system_prompt="你是健康检查助手，只能输出 ok。",
                temperature=0.0,
                max_tokens=8,
            )
        except CompatibleProviderError as exc:
            return {"reachable": False, "last_error": exc.message}
        except Exception as exc:  # noqa: BLE001 - normalize unknown upstream failures.
            return {"reachable": False, "last_error": str(exc)}

        if content.strip():
            return {"reachable": True, "last_error": None}
        return {"reachable": False, "last_error": "model returned empty content"}

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        if not self.configured:
            raise CompatibleProviderError(f"{self.name} provider is not fully configured", error_type="config")

        payload = self._build_payload(prompt=prompt, stream=False, **kwargs)
        response_json = await self._post_json(payload=payload)
        content = self._extract_content(response_json)
        if not content.strip():
            raise CompatibleProviderError("model returned empty content", error_type="empty_response")
        return content.strip()

    async def _stream_text(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        if not self.configured:
            raise CompatibleProviderError(f"{self.name} provider is not fully configured", error_type="config")

        payload = self._build_payload(prompt=prompt, stream=True, **kwargs)
        emitted = False
        async for chunk in self._post_stream(payload=payload):
            emitted = True
            yield chunk
        if not emitted:
            raise CompatibleProviderError("model returned empty content", error_type="empty_response")

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        if not self.configured:
            raise CompatibleProviderError(f"{self.name} provider is not fully configured", error_type="config")
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [message.to_provider_dict() for message in messages],
            "temperature": kwargs.get("temperature", 0.2),
            "max_tokens": kwargs.get("max_tokens", 512),
            "stream": False,
        }
        if tools:
            payload["tools"] = [tool.to_provider_dict() for tool in tools]
            payload["tool_choice"] = "auto"
        if response_schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_response",
                    "strict": True,
                    "schema": response_schema,
                },
            }
        response_json = await self._post_json(payload=payload)
        choices = response_json.get("choices")
        if not isinstance(choices, list) or not choices:
            raise CompatibleProviderError(f"Unsupported response payload: {response_json}", error_type="invalid_payload")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        calls: list[ToolCall] = []
        for item in message.get("tool_calls") or []:
            if not isinstance(item, dict):
                continue
            function = item.get("function") if isinstance(item.get("function"), dict) else {}
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            try:
                arguments = json.loads(str(function.get("arguments") or "{}"))
            except json.JSONDecodeError:
                arguments = {}
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call-{len(calls) + 1}"),
                    name=name,
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return ModelTurn(
            content=content if isinstance(content, str) else "",
            tool_calls=tuple(calls),
            finish_reason=str(choice.get("finish_reason") or ("tool_calls" if calls else "stop")),
            provider=self.name,
            model=self.model,
        )

    def _build_payload(self, *, prompt: str, stream: bool, **kwargs: Any) -> dict[str, Any]:
        system_prompt = kwargs.get("system_prompt")
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": str(system_prompt)})
        messages.append({"role": "user", "content": prompt})
        return {
            "model": self._model,
            "messages": messages,
            "temperature": kwargs.get("temperature", 0.2),
            "max_tokens": kwargs.get("max_tokens", 512),
            "stream": stream,
        }

    async def _post_json(self, *, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            try:
                response = await client.post(self._chat_url(), json=payload, headers=self._headers())
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                detail = exc.response.text.strip() or str(exc)
                raise CompatibleProviderError(detail, error_type="http_status") from exc
            except httpx.HTTPError as exc:
                raise CompatibleProviderError(str(exc), error_type="network") from exc
        return response.json()

    async def _post_stream(self, *, payload: dict[str, Any]) -> AsyncIterator[str]:
        async with httpx.AsyncClient(timeout=self._timeout()) as client:
            try:
                async with client.stream("POST", self._chat_url(), json=payload, headers=self._headers()) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        content = self._extract_stream_content(line)
                        if content:
                            yield content
            except httpx.HTTPStatusError as exc:
                detail = exc.response.text.strip() or str(exc)
                raise CompatibleProviderError(detail, error_type="http_status") from exc
            except httpx.HTTPError as exc:
                raise CompatibleProviderError(str(exc), error_type="network") from exc

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _chat_url(self) -> str:
        if not self._base_url:
            return ""
        if self._base_url.endswith("/v1"):
            return f"{self._base_url}/chat/completions"
        return f"{self._base_url}/v1/chat/completions"

    def _timeout(self) -> httpx.Timeout:
        effective_timeout = max(30.0, float(self._timeout_seconds))
        return httpx.Timeout(
            connect=min(5.0, effective_timeout),
            read=effective_timeout,
            write=min(15.0, effective_timeout),
            pool=min(15.0, effective_timeout),
        )

    @staticmethod
    def _extract_content(response_json: dict[str, Any]) -> str:
        choices = response_json.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message", {})
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(item.get("text", "") for item in content if isinstance(item, dict))
        raise CompatibleProviderError(f"Unsupported response payload: {response_json}", error_type="invalid_payload")

    @staticmethod
    def _extract_stream_content(line: str) -> str:
        stripped = line.strip()
        if not stripped:
            return ""
        if stripped.startswith("data:"):
            stripped = stripped[5:].strip()
        if stripped == "[DONE]":
            return ""
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            return ""
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        delta = choices[0].get("delta", {})
        content = delta.get("content") if isinstance(delta, dict) else None
        return content if isinstance(content, str) else ""
