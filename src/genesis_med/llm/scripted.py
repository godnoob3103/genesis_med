"""Deterministic scripted provider: role/step turns, explicit exhaustion and honest usage."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from pydantic import Field, model_validator

from genesis_med.schemas import DomainModel, RunBudget, canonical_json

from .provider import (
    LLMRequest,
    LLMResponse,
    LLMScriptError,
    ProviderMode,
    ScriptExhaustedError,
    TokenUsage,
    ToolCall,
    UsageProvenance,
    enforce_budget,
)

_CHARS_PER_TOKEN = 4


def _estimate_tokens(text: str) -> int:
    """Deterministic character-based estimate; labelled scripted, never a model measurement."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / _CHARS_PER_TOKEN))


class ScriptedTurn(DomainModel):
    """One canned turn: content and/or tool calls, with optional script-declared token counts."""

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def non_empty(self) -> ScriptedTurn:
        if not self.content and not self.tool_calls:
            raise ValueError("empty-scripted-turn")
        return self


class ScriptedProvider:
    """Replays caller-supplied turns by ``(role, step)``; identical inputs give identical bytes."""

    provider = "scripted"
    mode = ProviderMode.SCRIPTED

    def __init__(
        self,
        scripts: Mapping[str, Sequence[ScriptedTurn]],
        *,
        model: str = "scripted",
        version: str = "scripted.v1",
    ) -> None:
        turns: dict[str, tuple[ScriptedTurn, ...]] = {}
        for role, sequence in scripts.items():
            if not role.strip():
                raise LLMScriptError("script-role-blank")
            if not sequence:
                raise LLMScriptError(f"script-empty: {role}")
            turns[role] = tuple(sequence)
        if not turns:
            raise LLMScriptError("script-empty")
        self._turns = turns
        self._model = model
        self._version = version

    @property
    def model(self) -> str:
        return self._model

    @property
    def version(self) -> str:
        return self._version

    def complete(self, request: LLMRequest, budget: RunBudget) -> LLMResponse:
        turns = self._turns.get(request.role, ())
        if request.step >= len(turns):
            raise ScriptExhaustedError(
                role=request.role, step=request.step, available=len(turns)
            )
        turn = turns[request.step]
        input_tokens = turn.input_tokens
        if input_tokens is None:
            prompt = canonical_json(request.model_dump(mode="json")).decode("utf-8")
            input_tokens = _estimate_tokens(prompt)
        output_tokens = turn.output_tokens
        if output_tokens is None:
            output_tokens = _estimate_tokens(turn.content)
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            tool_calls=len(turn.tool_calls),
            provenance=UsageProvenance.SCRIPTED,
        )
        enforce_budget(usage, len(turn.tool_calls), budget)
        return LLMResponse(
            provider=self.provider,
            model=self._model,
            version=self._version,
            mode=self.mode,
            content=turn.content,
            usage=usage,
            tool_calls=turn.tool_calls,
        )
