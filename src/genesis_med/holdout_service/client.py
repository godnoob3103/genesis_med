from types import TracebackType
from typing import Literal, Self

import httpx
from pydantic import ValidationError

from genesis_med.schemas import DomainModel, canonical_json

from .models import BindingRequest, ErrorBody, HealthReport, HoldoutError, ScopeRecord


class HoldoutHTTPError(HoldoutError):
    pass


class HoldoutTransportError(Exception):
    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(f"holdout-transport-error: {operation}")


class HoldoutProtocolError(Exception):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"invalid-holdout-response: {status_code}")


class HoldoutClient:
    """The sole HTTP client; ambiguous transport failures never retry computation."""

    def __init__(self, base_url: str, timeout_seconds: float = 30.) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(base_url=self.base_url, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(connect=2., read=timeout_seconds, write=5., pool=2.),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8))

    def __enter__(self) -> Self:
        self._client.__enter__()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        self._client.__exit__(exc_type, exc_value, traceback)

    def close(self) -> None:
        self._client.close()

    def _request(self, method: Literal["GET", "POST"], path: str,
                 payload: BindingRequest | None = None) -> httpx.Response:
        try:
            response = self._client.request(method, path, content=(
                canonical_json(payload.model_dump(mode="json")) if payload is not None else None),
                headers={"Content-Type": "application/json"})
        except httpx.HTTPError as error:
            raise HoldoutTransportError(f"{method} {path}") from error
        if not response.is_success:
            try:
                body = ErrorBody.model_validate_json(response.content)
            except ValidationError as error:
                raise HoldoutProtocolError(response.status_code) from error
            raise HoldoutHTTPError(response.status_code, body)
        return response

    @staticmethod
    def _parse[T: DomainModel](response: httpx.Response, schema: type[T]) -> T:
        try:
            return schema.model_validate_json(response.content)
        except ValidationError as error:
            raise HoldoutProtocolError(response.status_code) from error

    def bind(self, request: BindingRequest) -> ScopeRecord:
        return self._parse(self._request("POST", "/v1/scopes", request), ScopeRecord)

    def replicate(self, request: BindingRequest) -> ScopeRecord:
        return self._parse(self._request("POST", "/v1/replicate", request), ScopeRecord)

    def read_scope(self, scope_id: str) -> ScopeRecord:
        return self._parse(self._request("GET", f"/v1/results/{scope_id}"), ScopeRecord)

    def health(self) -> HealthReport:
        return self._parse(self._request("GET", "/v1/health"), HealthReport)
