import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

import anyio
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask

from genesis_med.eval.entitlement import SlotState
from genesis_med.evidence import EvidenceError, ToolOutput, ToolRun
from genesis_med.evidence.bundle import build_bundle
from genesis_med.holdout_service.models import ReplicationResult
from genesis_med.orchestrator import OrchestrationError
from genesis_med.policy import StoreError
from genesis_med.schemas import Phase, WorkflowStatus
from genesis_med.validator.policy import load_output, public_content

from .app import API, Authorization, RunAccess, RunRequest, _BenchmarkHost, failure

if TYPE_CHECKING:
    from genesis_med.eval.benchmark import BenchmarkResult


def _fixed_pipeline_result(api: API, access: RunAccess) -> "BenchmarkResult | None":
    state = access.projection.state
    if (access.entry.arm != "A" or state.status is not WorkflowStatus.HALTED
            or state.phase is not Phase.AUTHORIZE or state.version != 5
            or state.reason != "fixed-pipeline-completed" or state.registry is not None
            or access.projection.completed_phases or access.snapshot.tools
            or access.snapshot.claims or access.snapshot.release is not None):
        return None
    executor = api.executor
    if not isinstance(executor, _BenchmarkHost):
        return None
    runner = executor.runner
    allocation = runner.allocation_for(access.entry.run_id)
    if runner.store.read(allocation).state is not SlotState.TERMINAL_OK:
        return None
    from genesis_med.eval.benchmark import BenchmarkRefusedError, BenchmarkResult

    try:
        result = BenchmarkResult.model_validate(
            runner.execute(allocation, resume=True).model_dump())
    except BenchmarkRefusedError as error:
        if error.code == "result-provenance-invalid":
            return None
        raise failure(error.code) from error
    if (result.action != "skipped" or result.state is not SlotState.TERMINAL_OK
            or result.provenance.run_namespace != access.entry.namespace
            or result.provenance.plan != access.snapshot.run.plan
            or result.provenance.budget != access.snapshot.run.budget
            or result.provenance.workflow_status is not WorkflowStatus.HALTED):
        raise failure("result-provenance-inconsistent")
    return result


def _safe_empty_replication(access: RunAccess) -> tuple[ToolRun, ToolOutput] | None:
    state = access.projection.state
    snapshot = access.snapshot
    registry = state.registry
    release = snapshot.release
    if (state.phase is not Phase.REPORT or state.status is not WorkflowStatus.COMPLETED or
            registry is None or not registry.locked or registry.candidates or
            snapshot.claims or release is None or release.decision.allowed or
            release.decision.run_id != snapshot.run.run_id):
        return None
    reasons = release.decision.reasons
    if (len(reasons) != 1 or reasons[0].code != "no-claims" or
            reasons[0].message != "No grounded scientific claim" or release.decision.checks):
        return None
    tools = tuple(tool for tool in snapshot.tools
                  if tool.phase is Phase.REPLICATE and tool.tool_name == "REPLICATE")
    if (len(tools) != 1 or tools[0].status != "success" or tools[0].exit_code != 0):
        return None
    try:
        output = load_output(snapshot.run.workspace, tools[0])
        payloads = tuple(value.value for value in output.values if value.field == "payload")
        if len(payloads) != 1 or not isinstance(payloads[0], str):
            return None
        result = ReplicationResult.model_validate_json(payloads[0])
    except (EvidenceError, ValidationError):
        return None
    valid = (
        result.verdict == "no_candidates" and
        result.reason == "no_candidates" and
        result.frozen_count == 0 and
        result.measurable_count == 0 and
        result.bh_family_size == 0 and
        not result.evaluated and
        not result.holdout_opened and
        not result.protected_hashes_verified and
        result.adequacy is None and
        not result.genes and
        not result.sample_exclusions and
        not result.dropped_covariates and
        registry.plan_sha256 == snapshot.run.plan.plan_sha256 and
        result.scope_id == registry.scope_id == snapshot.run.plan.scope_id and
        result.plan_sha256 == snapshot.run.plan.plan_sha256 and
        result.registry_sha256 == registry.registry_sha256 and
        json.loads(payloads[0]).get("result_sha256") == result.result_sha256
    )
    if not valid:
        return None
    return tools[0], ToolOutput(values=tuple(
        value for value in output.values
        if value.field == "payload" or
        (value.field == "component_boundary" and isinstance(value.value, str))))


def router(api: API) -> APIRouter:
    routes = APIRouter(prefix="/api")

    @routes.post("/runs", status_code=201)
    def create(request: RunRequest) -> JSONResponse:
        view = api.create(request).view().model_copy(update={"mode": "LIVE"})
        return JSONResponse(status_code=201, content=view.model_dump(mode="json"))

    @routes.post("/runs/{run_id:path}/authorize")
    def authorize(run_id: str, authorization: Authorization) -> JSONResponse:
        view = api.authorize(run_id, authorization).view().model_copy(update={"mode": "LIVE"})
        return JSONResponse(content=view.model_dump(mode="json"))

    @routes.get("/runs/{run_id:path}/state")
    def state(run_id: str) -> JSONResponse:
        return JSONResponse(content=api.read(run_id).view().model_dump(mode="json"))

    @routes.get("/runs/{run_id:path}/results")
    def results(run_id: str) -> JSONResponse:
        access = api.read(run_id)
        fixed = _fixed_pipeline_result(api, access)
        if fixed is not None:
            payload = access.view().model_dump(mode="json") | {
                "result": fixed.model_dump(mode="json"), "tools": [], "outputs": [], "claims": [],
            }
            public_content(json.dumps(payload).encode())
            return JSONResponse(content=payload)
        if not api.verify_terminal_result(run_id):
            raise failure("result-provenance-invalid")
        if access.projection.state.status is not WorkflowStatus.COMPLETED:
            raise failure("results-unavailable", 409, access)
        release = access.snapshot.release
        if release is None:
            raise failure("release-pending", 409, access)
        if release.decision.allowed:
            tools = access.snapshot.tools
            outputs = tuple(load_output(access.snapshot.run.workspace, tool) for tool in tools)
        else:
            empty = _safe_empty_replication(access)
            if empty is None:
                raise failure("release-denied", 409, access)
            tools, outputs = (empty[0],), (empty[1],)
        payload = access.view().model_dump(mode="json") | {
            "tools": [tool.model_dump(mode="json") for tool in tools],
            "outputs": [output.model_dump(mode="json") for output in outputs],
            "claims": [claim.model_dump(mode="json") for claim in access.snapshot.claims],
        }
        public_content(json.dumps(payload).encode())
        return JSONResponse(content=payload)

    @routes.get("/runs/{run_id:path}/evidence")
    def evidence(run_id: str) -> JSONResponse:
        access = api.read(run_id)
        snapshot = access.snapshot
        payload = access.view().model_dump(mode="json") | {
            "tools": [tool.model_dump(mode="json") for tool in snapshot.tools],
            "evidence": [item.model_dump(mode="json") for item in snapshot.evidence],
            "claims": [claim.model_dump(mode="json") for claim in snapshot.claims],
            "edges": [{"from": item.tool_run_id, "to": item.evidence_id, "kind": "produced"}
                      for item in snapshot.evidence] + [
                          {"from": slot.evidence_id, "to": claim.claim_id, "kind": "grounds"}
                          for claim in snapshot.claims for slot in claim.slots],
        }
        public_content(json.dumps(payload).encode())
        return JSONResponse(content=payload)

    @routes.get("/runs/{run_id:path}/release")
    def release(run_id: str) -> JSONResponse:
        access = api.read(run_id)
        if access.snapshot.release is None:
            raise failure("release-pending", 409, access)
        return JSONResponse(content=access.view().model_dump(mode="json"))

    @routes.get("/runs/{run_id:path}/bundle")
    def bundle(run_id: str) -> FileResponse:
        access = api.read(run_id)
        receipt = build_bundle(access.graph.stores.evidence, run_id,
                               access.snapshot.run.workspace / f"download-{uuid4().hex}.zip")
        return FileResponse(receipt.path, media_type="application/zip",
                            filename="reproducibility.zip",
                            headers={"X-Release-SHA256": receipt.release_sha256,
                                     "X-Bundle-SHA256": receipt.sha256,
                                     "X-Run-Mode": "PERSISTED"},
                            background=BackgroundTask(Path.unlink, receipt.path, missing_ok=True))

    @routes.get("/replays")
    def replays() -> JSONResponse:
        items = []
        for entry in api.entries():
            access = api.read(entry.run_id)
            fixed = _fixed_pipeline_result(api, access)
            if fixed is None and not api.verify_terminal_result(entry.run_id):
                continue
            if access.snapshot.release is not None or fixed is not None:
                item = access.view().model_copy(update={"mode": "REPLAY"}).model_dump(mode="json")
                if fixed is not None:
                    item["result"] = fixed.model_dump(mode="json")
                items.append(item)
        return JSONResponse(content={"mode": "REPLAY", "replays": items})

    @routes.get("/runs/{run_id:path}/events")
    async def events(run_id: str, request: Request,
                     after: Annotated[int, Query(ge=0)] = 0, follow: bool = True,
                     last_event_id: Annotated[str | None, Header()] = None) -> StreamingResponse:
        if last_event_id is not None:
            if (len(last_event_id) > 10 or not last_event_id.isascii() or
                    not last_event_id.isdecimal()):
                raise failure("invalid-event-id", 422)
            after = max(after, int(last_event_id))
        initial = await anyio.to_thread.run_sync(api.read, run_id)
        maximum = initial.projection.state.version + int(initial.snapshot.release is not None)
        if after > maximum:
            raise failure("event-cursor-ahead", 409, initial)

        async def stream() -> AsyncIterator[str]:
            cursor, access = after, initial
            deadline = anyio.current_time() + 30.0
            while True:
                for record in access.snapshot.events:
                    if record.state.version > cursor:
                        cursor = record.state.version
                        yield (f"id: {cursor}\nevent: state\ndata: "
                               f"{record.state.model_dump_json()}\n\n")
                release = access.snapshot.release
                if release is not None and access.projection.state.version + 1 > cursor:
                    cursor = access.projection.state.version + 1
                    yield f"id: {cursor}\nevent: release\ndata: {release.model_dump_json()}\n\n"
                    return
                if (not follow or anyio.current_time() >= deadline or
                        await request.is_disconnected()):
                    return
                yield ": keepalive\n\n"
                await anyio.sleep(0.2)
                try:
                    access = await anyio.to_thread.run_sync(api.read, run_id)
                except (EvidenceError, OrchestrationError, StoreError, HTTPException):
                    yield 'event: error\ndata: {"code":"evidence-unavailable"}\n\n'
                    return

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return routes
