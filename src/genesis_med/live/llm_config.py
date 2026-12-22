"""Local gitignored .env configuration for real OpenAI-compatible LLM providers."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr

from genesis_med.llm.openai_compat import (
    API_KEY_ENV,
    BASE_URL_ENV,
    MODEL_ENV,
    OpenAICompatConfig,
    OpenAICompatibleAdapter,
)
from genesis_med.llm.provider import LLMConfigError, LLMMessage, LLMRequest, MessageRole
from genesis_med.schemas import DomainModel, RunBudget

ALLOW_ALIAS_ENV: Final = "GENESIS_MED_LLM_ALLOW_MODEL_ALIAS"
TIMEOUT_ENV: Final = "GENESIS_MED_LLM_TIMEOUT_SECONDS"


class LLMPreset(DomainModel):
    id: str
    label: str
    base_url: str
    default_model: str
    needs_key: bool = True


DEFAULT_PRESETS: Final[tuple[LLMPreset, ...]] = (
    LLMPreset(
        id="gemini",
        label="Google Gemini (OpenAI-compatible)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-3.5-flash-lite",
        needs_key=True,
    ),
    LLMPreset(
        id="nvidia",
        label="NVIDIA NIM",
        base_url="https://integrate.api.nvidia.com/v1",
        default_model="qwen/qwen4-35b-a3b",
        needs_key=True,
    ),
    LLMPreset(
        id="openai",
        label="OpenAI API",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        needs_key=True,
    ),
    LLMPreset(
        id="ollama",
        label="Ollama (Local)",
        base_url="http://127.0.0.1:11434/v1",
        default_model="qwen2.5:7b",
        needs_key=False,
    ),
)


class PublicLLMStatus(DomainModel):
    """Safe frontend view; never contains the raw API key."""

    configured: bool
    source: str
    base_url: str
    model: str
    api_key_set: bool
    api_key_hint: str
    allow_model_alias: bool
    timeout_seconds: float
    presets: tuple[LLMPreset, ...] = DEFAULT_PRESETS


class LLMSettingsUpdate(DomainModel):
    base_url: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=256)
    api_key: str | None = Field(default=None, max_length=1024)
    clear_api_key: bool = False
    allow_model_alias: bool = True
    timeout_seconds: float = Field(default=90.0, ge=5.0, le=600.0)


class LLMConnectionTest(DomainModel):
    ok: bool
    requested_model: str
    returned_model: str | None = None
    model_matched: bool = False
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    reply_preview: str | None = None
    error: str | None = None


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}...{key[-4:]}"


def _parse_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _write_dotenv(path: Path, updates: Mapping[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(updates)
    out_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                val = remaining.pop(k)
                safe = val.replace("\r", "").replace("\n", "")
                out_lines.append(f"{k}={safe}")
                continue
        out_lines.append(line)
    for k, val in remaining.items():
        safe = val.replace("\r", "").replace("\n", "")
        out_lines.append(f"{k}={safe}")
    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _validate_base_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("Base URL must start with http:// or https://")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Base URL must not include credentials, query, or fragment")
    return cleaned


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_timeout(value: str | None, default: float = 90.0) -> float:
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value.strip())
    except ValueError:
        return default
    return min(600.0, max(5.0, parsed))


def _is_loopback_http(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class LLMConfigStore:
    """Reads/writes local gitignored .env settings with process-env fallback."""

    def __init__(self, env_path: Path) -> None:
        self.env_path = env_path

    def _raw(self) -> tuple[dict[str, str], str]:
        file_values = _parse_dotenv(self.env_path)
        has_file = any(
            file_values.get(k, "").strip() for k in (BASE_URL_ENV, MODEL_ENV, API_KEY_ENV)
        )
        merged: dict[str, str] = {}
        for key in (BASE_URL_ENV, MODEL_ENV, API_KEY_ENV, ALLOW_ALIAS_ENV, TIMEOUT_ENV):
            fval = file_values.get(key, "").strip()
            eval_ = os.environ.get(key, "").strip()
            merged[key] = fval if fval else eval_
        source = ".env" if has_file else ("environment" if any(merged.values()) else "unconfigured")
        return merged, source

    def public_status(self) -> PublicLLMStatus:
        raw, source = self._raw()
        base_url = raw[BASE_URL_ENV]
        model = raw[MODEL_ENV]
        api_key = raw[API_KEY_ENV]
        if not api_key and base_url and _is_loopback_http(base_url):
            api_key_set = True
            api_key_hint = "local (no key)"
        else:
            api_key_set = bool(api_key)
            api_key_hint = _mask_key(api_key)
        configured = bool(base_url and model and api_key_set)
        return PublicLLMStatus(
            configured=configured,
            source=source,
            base_url=base_url,
            model=model,
            api_key_set=api_key_set,
            api_key_hint=api_key_hint,
            allow_model_alias=_parse_bool(raw.get(ALLOW_ALIAS_ENV), True),
            timeout_seconds=_parse_timeout(raw.get(TIMEOUT_ENV), 90.0),
        )

    def update(self, settings: LLMSettingsUpdate) -> PublicLLMStatus:
        base_url = _validate_base_url(settings.base_url)
        model = settings.model.strip()
        if not model:
            raise ValueError("Model ID is required")
        raw, _ = self._raw()
        if settings.clear_api_key:
            api_key = ""
        elif settings.api_key is not None and settings.api_key.strip():
            api_key = settings.api_key.strip()
        else:
            api_key = raw[API_KEY_ENV]
        if not api_key and not _is_loopback_http(base_url):
            raise ValueError("API key is required for non-local providers")
        _write_dotenv(
            self.env_path,
            {
                BASE_URL_ENV: base_url,
                MODEL_ENV: model,
                API_KEY_ENV: api_key,
                ALLOW_ALIAS_ENV: "true" if settings.allow_model_alias else "false",
                TIMEOUT_ENV: f"{settings.timeout_seconds:g}",
            },
        )
        return self.public_status()

    def build_adapter(
        self, *, transport: httpx.BaseTransport | None = None
    ) -> tuple[OpenAICompatibleAdapter, float]:
        raw, _ = self._raw()
        base_url = raw[BASE_URL_ENV]
        model = raw[MODEL_ENV]
        api_key = raw[API_KEY_ENV]
        if not base_url or not model:
            missing = tuple(
                name
                for name, val in ((BASE_URL_ENV, base_url), (MODEL_ENV, model))
                if not val
            )
            raise LLMConfigError(missing=missing)
        if not api_key:
            if _is_loopback_http(base_url):
                api_key = "local"
            else:
                raise LLMConfigError(missing=(API_KEY_ENV,))
        config = OpenAICompatConfig(
            base_url=_validate_base_url(base_url),
            model=model,
            api_key=SecretStr(api_key),
            allow_model_alias=_parse_bool(raw.get(ALLOW_ALIAS_ENV), True),
        )
        timeout = _parse_timeout(raw.get(TIMEOUT_ENV), 90.0)
        return OpenAICompatibleAdapter(config, transport=transport), timeout


def _sanitize_error(message: str) -> str:
    # Strip anything that looks like an API key/token before returning to UI.
    redacted = re.sub(
        r"(?:nvapi-|ccsk-|sk-|AIza|AQ\.|ghp_|github_pat_)[A-Za-z0-9._-]+",
        "[REDACTED]",
        message,
    )
    return redacted[:400]


def test_llm_connection(
    store: LLMConfigStore, *, transport: httpx.BaseTransport | None = None
) -> LLMConnectionTest:
    status = store.public_status()
    started = time.monotonic()
    try:
        adapter, timeout = store.build_adapter(transport=transport)
    except Exception as exc:
        return LLMConnectionTest(
            ok=False,
            requested_model=status.model,
            latency_ms=int((time.monotonic() - started) * 1000),
            error=_sanitize_error(str(exc)),
        )
    req = LLMRequest(
        role="HEALTHCHECK",
        step=0,
        messages=(
            LLMMessage(role=MessageRole.SYSTEM, content="Reply briefly with OK."),
            LLMMessage(role=MessageRole.USER, content="OK?"),
        ),
    )
    budget = RunBudget(
        max_tokens=2048, max_tool_calls=0, timeout_seconds=min(timeout, 30.0), seed=1
    )
    try:
        resp = adapter.complete(req, budget)
    except Exception as exc:
        return LLMConnectionTest(
            ok=False,
            requested_model=adapter.model,
            returned_model=adapter.last_returned_model,
            latency_ms=int((time.monotonic() - started) * 1000),
            error=_sanitize_error(str(exc)),
        )
    returned = adapter.last_returned_model
    return LLMConnectionTest(
        ok=True,
        requested_model=adapter.model,
        returned_model=returned,
        model_matched=(returned == adapter.model),
        latency_ms=int((time.monotonic() - started) * 1000),
        input_tokens=resp.usage.input_tokens,
        output_tokens=resp.usage.output_tokens,
        reply_preview=resp.content.strip()[:120],
    )
