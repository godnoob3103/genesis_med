"""FastAPI server for the real GENESIS MED Live AI + gene-file upload workbench."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from genesis_med.schemas import DomainModel
from genesis_med.validator.policy import Policy

from .datasets import (
    MAX_UPLOAD_BYTES,
    DatasetAudit,
    DatasetError,
    DatasetRegistry,
    DatasetSummary,
    ParseOptions,
    parse_gene_files,
)
from .llm_config import (
    LLMConfigStore,
    LLMConnectionTest,
    LLMSettingsUpdate,
    PublicLLMStatus,
    test_llm_connection,
)
from .pipeline import LivePipeline, LiveRunRequest, LiveRunStore, LiveRunSummary, LiveRunView


class DatasetUploadPayload(DomainModel):
    options: ParseOptions
    discovery_filename: str = Field(min_length=1, max_length=255)
    discovery_csv: str = Field(min_length=1)
    labels_filename: str | None = Field(default=None, max_length=255)
    labels_csv: str | None = None
    holdout_filename: str | None = Field(default=None, max_length=255)
    holdout_csv: str | None = None
    holdout_labels_filename: str | None = Field(default=None, max_length=255)
    holdout_labels_csv: str | None = None


def create_live_app(
    repo_root: Path | None = None,
    *,
    env_path: Path | None = None,
    data_root: Path | None = None,
    llm_transport: httpx.BaseTransport | None = None,
    pubmed_transport: httpx.BaseTransport | None = None,
    ensembl_transport: httpx.BaseTransport | None = None,
    sync_runs: bool = False,
) -> FastAPI:
    root = (repo_root or Path(__file__).resolve().parents[3]).resolve()
    live_root = (data_root or (root / "artifacts/live_workbench")).resolve()
    dotenv_path = (env_path or (root / ".env")).resolve()

    llm_store = LLMConfigStore(dotenv_path)
    datasets = DatasetRegistry(live_root / "datasets")
    runs = LiveRunStore(live_root / "runs.sqlite")
    policy = Policy.load(root / "configs/policy.yaml")
    pipeline = LivePipeline(
        repo_root=root,
        llm_store=llm_store,
        datasets=datasets,
        runs=runs,
        llm_transport=llm_transport,
        pubmed_transport=pubmed_transport,
        ensembl_transport=ensembl_transport,
    )

    app = FastAPI(title="GENESIS MED Live Workbench API")

    @app.exception_handler(DatasetError)
    async def dataset_error(_: Request, error: DatasetError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": error.code, "message": error.detail}},
        )

    @app.exception_handler(ValueError)
    async def value_error(_: Request, error: ValueError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"detail": {"code": "invalid-request", "message": str(error)}},
        )

    @app.get("/api/live/health")
    def health() -> dict[str, object]:
        status = llm_store.public_status()
        return {
            "status": "ok",
            "llm_configured": status.configured,
            "model": status.model,
            "provider_mode": "live",
        }

    @app.get("/api/live/llm/status", response_model=PublicLLMStatus)
    def get_llm_status() -> PublicLLMStatus:
        return llm_store.public_status()

    @app.post("/api/live/llm/config", response_model=PublicLLMStatus)
    def update_llm_config(settings: LLMSettingsUpdate) -> PublicLLMStatus:
        return llm_store.update(settings)

    @app.post("/api/live/llm/test", response_model=LLMConnectionTest)
    def ping_llm() -> LLMConnectionTest:
        return test_llm_connection(llm_store, transport=llm_transport)

    @app.get("/api/live/datasets", response_model=list[DatasetSummary])
    def list_datasets() -> tuple[DatasetSummary, ...]:
        return datasets.list()

    @app.get("/api/live/datasets/{dataset_id}", response_model=DatasetAudit)
    def get_dataset(dataset_id: str) -> DatasetAudit:
        return datasets.get_audit(dataset_id)

    @app.post("/api/live/datasets/demo", response_model=DatasetAudit)
    def load_demo_dataset() -> DatasetAudit:
        return datasets.ensure_synthetic_demo(root)

    @app.post("/api/live/datasets/upload", status_code=201, response_model=DatasetAudit)
    def upload_dataset(payload: DatasetUploadPayload) -> DatasetAudit:
        disc_bytes = payload.discovery_csv.encode("utf-8")
        if len(disc_bytes) > MAX_UPLOAD_BYTES:
            raise DatasetError("file-too-large", "Discovery file exceeds 64 MB.")
        lbl_bytes = payload.labels_csv.encode("utf-8") if payload.labels_csv else None
        hold_bytes = payload.holdout_csv.encode("utf-8") if payload.holdout_csv else None
        hold_lbl_bytes = (
            payload.holdout_labels_csv.encode("utf-8") if payload.holdout_labels_csv else None
        )
        bundle = parse_gene_files(
            discovery_filename=payload.discovery_filename,
            discovery_bytes=disc_bytes,
            labels_filename=payload.labels_filename if lbl_bytes else None,
            labels_bytes=lbl_bytes,
            holdout_filename=payload.holdout_filename if hold_bytes else None,
            holdout_bytes=hold_bytes,
            holdout_labels_filename=payload.holdout_labels_filename if hold_lbl_bytes else None,
            holdout_labels_bytes=hold_lbl_bytes,
            options=payload.options,
            policy=policy,
        )
        return datasets.save(bundle)

    @app.delete("/api/live/datasets/{dataset_id}")
    def delete_dataset(dataset_id: str) -> dict[str, bool]:
        _ = datasets.get_audit(dataset_id)
        folder = datasets.root / dataset_id
        if folder.is_dir():
            shutil.rmtree(folder)
        with closing(sqlite3.connect(datasets.db_path, timeout=5.0)) as db, db:
            db.execute("DELETE FROM datasets WHERE dataset_id=?", (dataset_id,))
        return {"deleted": True}

    @app.get("/api/live/runs", response_model=list[LiveRunSummary])
    def list_runs() -> tuple[LiveRunSummary, ...]:
        return runs.list()

    @app.get("/api/live/runs/{run_id}", response_model=LiveRunView)
    def get_run(run_id: str) -> LiveRunView:
        view = runs.get(run_id)
        if view is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "run-not-found", "message": f"Run '{run_id}' not found."},
            )
        return view

    @app.post("/api/live/runs", status_code=201, response_model=LiveRunView)
    def start_run(request: LiveRunRequest) -> LiveRunView:
        if sync_runs:
            return pipeline.execute_sync(request)
        return pipeline.start_background(request)

    @app.get("/api/live/runs/{run_id}/export")
    def export_run(run_id: str) -> JSONResponse:
        view = runs.get(run_id)
        if view is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "run-not-found", "message": f"Run '{run_id}' not found."},
            )
        return JSONResponse(
            content=view.model_dump(mode="json"),
            headers={"Content-Disposition": f'attachment; filename="{run_id}.json"'},
        )

    @app.get("/api/replays")
    def replays_empty_fallback() -> dict[str, object]:
        # Keeps the legacy REPLAY tab graceful when only the Live Workbench backend runs.
        return {"mode": "REPLAY", "replays": []}

    return app
