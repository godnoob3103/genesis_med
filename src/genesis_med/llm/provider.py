"""Typed LLM provider contract: request, response, usage provenance, budget guard and errors."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, JsonValue, model_validator

from genesis_med.schemas import DomainModel, RunBudget

type JSONObject = dict[str, JsonValue]


class ProviderMode(StrEnum):
    """Whether a response came from a deterministic script or a live model."""

    SCRIPTED = "scripted"
    LIVE = "live"


class UsageProvenance(StrEnum):
    """Where token counts came from; scripted values are never model measurements."""

    SCRIPTED = "scripted"
    PROVIDER_REPORTED = "provider-reported"


class MessageRole(StrEnum):
    """Roles accepted in an LLM conversation message."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class LLMMessage(DomainModel):
    role: MessageRole
    content: str


class ToolSpec(DomainModel):
    """A tool offered to the model, with its JSON-Schema parameters."""

    name: str = Field(min_length=1, pattern=r"\S")
    description: str = ""
    parameters: JSONObject = Field(default_factory=dict)


class ToolCall(DomainModel):
    """A tool invocation requested by the model."""

    call_id: str = Field(min_length=1, pattern=r"\S")
    name: str = Field(min_length=1, pattern=r"\S")
    arguments: JSONObject = Field(default_factory=dict)


class LLMRequest(DomainModel):
    """One role turn: the role/step select the script, messages are the actual conversation."""

    role: str = Field(min_length=1, pattern=r"\S")
    step: int = Field(ge=0)
    messages: tuple[LLMMessage, ...] = Field(min_length=1)
    tools: tuple[ToolSpec, ...] = ()


class TokenUsage(DomainModel):
    """Reported consumption; ``provenance`` says whether it was measured by a provider."""

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    provenance: UsageProvenance

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LLMResponse(DomainModel):
    """A completed model turn with explicit provenance and budget-consumable usage."""

    provider: str = Field(min_length=1, pattern=r"\S")
    model: str = Field(min_length=1, pattern=r"\S")
    version: str = Field(min_length=1, pattern=r"\S")
    mode: ProviderMode
    content: str
    usage: TokenUsage
    tool_calls: tuple[ToolCall, ...] = ()

    @model_validator(mode="after")
    def consistent_usage(self) -> LLMResponse:
        if self.usage.tool_calls != len(self.tool_calls):
            raise ValueError("tool-usage-mismatch")
        return self


@runtime_checkable
class LLMProvider(Protocol):
    """The only provider surface roles depend on: one bounded completion call."""

    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse: ...


class LLMError(RuntimeError):
    """Base for every typed provider failure; callers never receive a bare transport error."""


class LLMConfigError(LLMError):
    """Invalid or missing adapter configuration; names only, never values."""

    def __init__(self, *, missing: tuple[str, ...] = (), invalid: tuple[str, ...] = ()) -> None:
        self.missing = missing
        self.invalid = invalid
        parts = []
        if missing:
            parts.append(f"missing={','.join(missing)}")
        if invalid:
            parts.append(f"invalid={','.join(invalid)}")
        super().__init__(f"llm-config: {'; '.join(parts)}")


class LLMScriptError(LLMError):
    """A script definition is unusable (empty role sequence, blank role, ...)."""


class ScriptExhaustedError(LLMScriptError):
    """The requested role/step has no scripted turn; never replaced by empty text."""

    def __init__(self, *, role: str, step: int, available: int) -> None:
        self.role = role
        self.step = step
        self.available = available
        super().__init__(f"script-exhausted: role={role} step={step} available={available}")


class LLMBudgetError(LLMError):
    """A response would exceed the RunBudget allowance it was called with."""

    def __init__(self, *, resource: Literal["tokens", "tool_calls"], used: int, limit: int) -> None:
        self.resource = resource
        self.used = used
        self.limit = limit
        super().__init__(f"llm-budget: {resource} used={used} limit={limit}")


class LLMTransportError(LLMError):
    """The HTTP exchange failed before a usable response existed."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(f"llm-transport: {message}")


class LLMTimeoutError(LLMTransportError):
    """The transport exceeded the budget's timeout."""

    def __init__(self, *, timeout_seconds: float) -> None:
        self.timeout_seconds = timeout_seconds
        super().__init__(f"timeout after {timeout_seconds}s")


class LLMResponseError(LLMError):
    """The external response was malformed or contradicted the requested model."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"llm-response: {reason}")


def enforce_budget(usage: TokenUsage, tool_calls: int, budget: RunBudget) -> None:
    """Reject one response that exceeds the shared RunBudget; never mutates or resets it."""
    if usage.total_tokens > budget.max_tokens:
        raise LLMBudgetError(resource="tokens", used=usage.total_tokens, limit=budget.max_tokens)
    if tool_calls > budget.max_tool_calls:
        raise LLMBudgetError(resource="tool_calls", used=tool_calls, limit=budget.max_tool_calls)
