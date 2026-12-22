"""Optional OpenAI-compatible adapter: validated environment config, typed failures, no fallback."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import TypeGuard
from urllib.parse import urlsplit

import httpx
from pydantic import Field, JsonValue, SecretStr, TypeAdapter, ValidationError, field_validator

from genesis_med.schemas import DomainModel, RunBudget

from .provider import (
    JSONObject,
    LLMBudgetError,
    LLMConfigError,
    LLMRequest,
    LLMResponse,
    LLMResponseError,
    LLMTimeoutError,
    LLMTransportError,
    ProviderMode,
    TokenUsage,
    ToolCall,
    UsageProvenance,
    enforce_budget,
)

BASE_URL_ENV = "GENESIS_MED_LLM_BASE_URL"
MODEL_ENV = "GENESIS_MED_LLM_MODEL"
API_KEY_ENV = "GENESIS_MED_LLM_API_KEY"
ENVIRONMENT_NAMES = (BASE_URL_ENV, MODEL_ENV, API_KEY_ENV)

_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_FIELD_ENVIRONMENT = {"base_url": BASE_URL_ENV, "model": MODEL_ENV, "api_key": API_KEY_ENV}


class OpenAICompatConfig(DomainModel):
    """Validated connection settings; the API key is a SecretStr and never printed."""

    base_url: str
    model: str = Field(min_length=1, pattern=r"\S")
    api_key: SecretStr
    allow_model_alias: bool = False

    @field_validator("base_url")
    @classmethod
    def http_base_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("http-url-required")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("plain-base-url-required")
        _ = parts.port  # Reading the property validates port syntax and range.
        return value

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> OpenAICompatConfig:
        source = os.environ if env is None else env
        values = {name: source.get(name, "").strip() for name in ENVIRONMENT_NAMES}
        missing = tuple(name for name in ENVIRONMENT_NAMES if not values[name])
        if missing:
            raise LLMConfigError(missing=missing)
        try:
            return cls(
                base_url=values[BASE_URL_ENV],
                model=values[MODEL_ENV],
                api_key=SecretStr(values[API_KEY_ENV]),
            )
        except ValidationError as exc:
            invalid = tuple(
                sorted({_FIELD_ENVIRONMENT[str(error["loc"][0])] for error in exc.errors()})
            )
            raise LLMConfigError(invalid=invalid) from None


def _is_count(value: JsonValue) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class OpenAICompatibleAdapter:
    """Live chat-completions adapter; an injected transport is used by every test."""

    provider = "openai-compatible"
    version = "openai-compat.v1"
    mode = ProviderMode.LIVE

    def __init__(
        self,
        config: OpenAICompatConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._last_returned_model: str | None = None

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> OpenAICompatibleAdapter:
        return cls(OpenAICompatConfig.from_env(env), transport=transport)

    @property
    def model(self) -> str:
        return self._config.model

    @property
    def last_returned_model(self) -> str | None:
        return self._last_returned_model

    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse:
        if budget.max_tokens == 0:
            raise LLMBudgetError(resource="tokens", used=0, limit=0)
        response = self._post(self._payload(request, budget), budget)
        parsed = self._parse(response)
        enforce_budget(parsed.usage, len(parsed.tool_calls), budget)
        return parsed

    def _payload(self, request: LLMRequest, budget: RunBudget) -> JSONObject:
        messages: list[JsonValue] = [
            {"role": message.role.value, "content": message.content} for message in request.messages
        ]
        payload: JSONObject = {
            "model": self._config.model,
            "messages": messages,
            "max_tokens": min(budget.max_tokens, 16_384),
        }
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        return payload

    def _post(self, payload: JSONObject, budget: RunBudget) -> httpx.Response:
        url = f"{self._config.base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {self._config.api_key.get_secret_value()}"}
        try:
            with httpx.Client(
                transport=self._transport, timeout=budget.timeout_seconds
            ) as client:
                response = client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(timeout_seconds=budget.timeout_seconds) from exc
        except httpx.HTTPError as exc:
            raise LLMTransportError(type(exc).__name__) from exc
        if response.status_code != httpx.codes.OK:
            raise LLMTransportError("http-status", status_code=response.status_code)
        return response

    def _parse(self, response: httpx.Response) -> LLMResponse:
        try:
            body: JsonValue = response.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise LLMResponseError("invalid-json") from exc
        if not isinstance(body, dict):
            raise LLMResponseError("non-object-body")
        raw_model = body.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            self._last_returned_model = raw_model
        else:
            self._last_returned_model = None
        if raw_model != self._config.model and not (
            self._config.allow_model_alias and self._last_returned_model is not None
        ):
            raise LLMResponseError("model-mismatch")
        message = self._choice_message(body)
        raw_content = message.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            raise LLMResponseError("content-invalid")
        tool_calls = self._tool_calls(message.get("tool_calls", []))
        if not content and not tool_calls:
            raise LLMResponseError("empty-message")
        usage = self._usage(body.get("usage"), tool_calls=len(tool_calls))
        return LLMResponse(
            provider=self.provider,
            model=self._config.model,
            version=self.version,
            mode=self.mode,
            content=content,
            usage=usage,
            tool_calls=tool_calls,
        )

    @staticmethod
    def _choice_message(body: dict[str, JsonValue]) -> dict[str, JsonValue]:
        choices = body.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise LLMResponseError("choices-invalid")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise LLMResponseError("choices-invalid")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise LLMResponseError("choices-invalid")
        return message

    @staticmethod
    def _tool_calls(raw: JsonValue) -> tuple[ToolCall, ...]:
        if not isinstance(raw, list):
            raise LLMResponseError("tool-calls-invalid")
        calls = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise LLMResponseError("tool-calls-invalid")
            call_id = entry.get("id")
            function = entry.get("function")
            if (
                not isinstance(call_id, str)
                or not call_id.strip()
                or not isinstance(function, dict)
            ):
                raise LLMResponseError("tool-calls-invalid")
            name = function.get("name")
            arguments_text = function.get("arguments", "{}")
            if not isinstance(name, str) or not name.strip() or not isinstance(arguments_text, str):
                raise LLMResponseError("tool-calls-invalid")
            try:
                arguments = _JSON_OBJECT.validate_python(json.loads(arguments_text))
            except (json.JSONDecodeError, ValidationError) as exc:
                raise LLMResponseError("tool-arguments-invalid") from exc
            calls.append(ToolCall(call_id=call_id, name=name, arguments=arguments))
        return tuple(calls)

    @staticmethod
    def _usage(raw: JsonValue, *, tool_calls: int) -> TokenUsage:
        if not isinstance(raw, dict):
            raise LLMResponseError("usage-missing")
        prompt, completion = raw.get("prompt_tokens"), raw.get("completion_tokens")
        if not _is_count(prompt) or not _is_count(completion):
            raise LLMResponseError("usage-invalid")
        return TokenUsage(
            input_tokens=prompt,
            output_tokens=completion,
            tool_calls=tool_calls,
            provenance=UsageProvenance.PROVIDER_REPORTED,
        )
