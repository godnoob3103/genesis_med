import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from genesis_med.schemas.models import SHA256
from genesis_med.stat_engine import Smyth2004Runner, StatisticalRunner

from .corpus import CorpusReader
from .database import exclusive_service
from .identity import ProcessIdentity, process_identity
from .models import (
    BindingRequest,
    ErrorBody,
    HealthReport,
    HoldoutError,
    ScopeRecord,
    ScopeState,
    ServiceConfig,
)
from .replication import Replicator
from .store import HoldoutStore


async def parse_binding(request: Request) -> BindingRequest:
    try:
        return BindingRequest.model_validate_json(await request.body())
    except ValidationError as error:
        raise HoldoutError(403, ErrorBody(code="invalid_binding")) from error


def create_app(config: ServiceConfig, runner: StatisticalRunner | None = None) -> FastAPI:
    """Own one configured allocation pool and one exclusive durable service lifetime."""
    store: HoldoutStore | None = None
    identity: ProcessIdentity | None = None
    reader = CorpusReader(config.corpus_root)
    replicator = Replicator(reader, runner if runner is not None else Smyth2004Runner())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal store, identity
        with exclusive_service(config.database_path):
            for allocation in config.allocations:
                reader.snapshot(allocation)
            identity = process_identity()
            store = HoldoutStore(config)
            store.recover()
            try:
                yield
            finally:
                store.recover()
                store = None

    app = FastAPI(title="GENESIS MED holdout", lifespan=lifespan)

    def active_store() -> HoldoutStore:
        if store is None:
            raise HoldoutError(503, ErrorBody(code="service_unavailable"))
        return store

    @app.exception_handler(HoldoutError)
    async def holdout_error(_: Request, error: HoldoutError) -> JSONResponse:
        return JSONResponse(status_code=error.status_code,
                            content=error.body.model_dump(mode="json"))

    @app.exception_handler(RequestValidationError)
    async def malformed_request(_: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=403, content=ErrorBody(code="invalid_request").model_dump())

    @app.exception_handler(Exception)
    async def service_error(_: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content=ErrorBody(code="service_error").model_dump())

    @app.post("/v1/scopes", response_model=ScopeRecord)
    def reserve(request: Annotated[BindingRequest, Depends(parse_binding)]) -> ScopeRecord:
        current = active_store()
        record = current.reserve(request)
        if (record.state is ScopeState.RESERVED
                and os.environ.get("HOLDOUT_FAULT_AFTER_RESERVE") == "1"):
            current.interrupt(request.scope_id, "fault_after_reserve")
            raise HoldoutError(503, ErrorBody(code="fault_after_reserve",
                                             record=current.read_scope(request.scope_id)))
        return record

    @app.post("/v1/replicate", response_model=ScopeRecord)
    def replicate(request: Annotated[BindingRequest, Depends(parse_binding)]) -> ScopeRecord:
        current = active_store()
        record = current.claim(request)
        completed = False
        try:
            if os.environ.get("HOLDOUT_FAULT_AFTER_RUNNING") == "1":
                raise HoldoutError(503, ErrorBody(code="fault_after_running"))
            result = replicator.run(record)
            committed = current.finish(result)
            completed = True
            return committed
        finally:
            if not completed:
                current.interrupt(request.scope_id, "computation_interrupted")

    @app.get("/v1/results/{scope_id}", response_model=ScopeRecord)
    def read_scope(scope_id: SHA256) -> ScopeRecord:
        return active_store().read_scope(scope_id)

    @app.get("/v1/health", response_model=HealthReport)
    def health() -> HealthReport:
        if identity is None:
            raise HoldoutError(503, ErrorBody(code="service_unavailable"))
        protected = config.corpus_root / "data/holdout_locked"
        paths = (protected, *protected.rglob("*"))
        writable = tuple(path.relative_to(config.corpus_root).as_posix()
                         for path in paths if os.access(path, os.W_OK))
        return HealthReport(pid=os.getpid(), identity=identity.name,
            identity_id=identity.identifier,
            namespace=config.namespace, allocations=config.allocations, read_only=not writable,
            writable_paths=writable)

    return app
