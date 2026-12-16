import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread

import httpx
import uvicorn
from fastapi import FastAPI

from genesis_med.api import APIConfig, PreparedRun, RunRequest, create_app
from genesis_med.data_audit.geo import load_catalog
from genesis_med.data_audit.synthetic import load_snapshot
from genesis_med.evidence import RunSnapshot, RunSpec, WriterGrant
from genesis_med.evidence.store import EvidenceStore
from genesis_med.holdout_service import Allocation, BindingRequest, HoldoutClient, ScopeRecord
from genesis_med.orchestrator import WorkflowGraph, WorkflowStores
from genesis_med.orchestrator.prompts import PlanScope, RoleEnvelope, ScientificRole
from genesis_med.orchestrator.roles import PhaseCallbacks, RoleSettings, ScientificRoles
from genesis_med.policy import SQLiteWorkflowStore
from genesis_med.schemas import (
    ArtifactRef,
    Contrast,
    ResearchPlan,
    RunBudget,
    ScopeEnvelope,
    scope_digest,
)
from genesis_med.stat_engine.gsea import GENE_SET_VERSION
from genesis_med.tools import Broker
from genesis_med.validator import Policy

ROOT = Path(__file__).resolve().parents[2]


def reference(path: Path, root: Path) -> ArtifactRef:
    return ArtifactRef(path=path.relative_to(root).as_posix(),
                       sha256=sha256(path.read_bytes()).hexdigest())


class ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@contextmanager
def serving(app: FastAPI) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = ReadyServer(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert server.ready.wait(5) and server.started, "owned HTTP service failed startup"
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "owned HTTP service was not reaped"


@dataclass(frozen=True, slots=True)
class Literature:
    empty: bool = False
    injection: str = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.empty:
            return httpx.Response(200, content=b"<eSearchResult><Count>0</Count>"
                                  b"<IdList/></eSearchResult>")
        name = "esearch.xml" if request.url.path.endswith("esearch.fcgi") else "articles.xml"
        payload = (ROOT / "tests/fixtures/pubmed" / name).read_bytes()
        if self.injection and name == "articles.xml":
            payload = payload.replace(b"Synthetic adversarial suffix:", self.injection.encode())
        return httpx.Response(200, content=payload)


@dataclass(frozen=True, slots=True)
class Scope:
    allocation: Allocation

    def __call__(self, plan: ResearchPlan) -> PlanScope:
        a = self.allocation
        envelope = ScopeEnvelope(task_id=a.task_id, snapshot_sha=a.snapshot_sha, arm=a.arm,
                                  seed=a.seed, plan_sha256=plan.plan_sha256)
        plan = ResearchPlan.model_validate(plan.model_dump() | {
            "scope_id": scope_digest(envelope.model_dump(mode="json"))})
        return PlanScope(plan=plan, envelope=envelope)


@dataclass(frozen=True, slots=True)
class Lock:
    base_url: str

    def __call__(self, request: BindingRequest) -> ScopeRecord:
        with HoldoutClient(self.base_url, timeout_seconds=10.0) as client:
            return client.bind(request)


@dataclass(frozen=True, slots=True)
class Component:
    graph: WorkflowGraph
    roles: ScientificRoles
    validator: EvidenceStore
    allocation: Allocation
    spec: RunSpec

    def snapshot(self) -> RunSnapshot:
        return self.graph.stores.evidence.snapshot(self.spec.run_id)

    def execute(self) -> None:
        self.graph.create(self.spec)
        self.graph.resume(self.spec.run_id, self.snapshot().state.version)
        self.graph.run(self.spec.run_id)


def component(workspace: Path, corpus: Path, base_url: str,
              literature: Literature = Literature()) -> Component:
    workspace.mkdir()
    allocation = Allocation(task_id="dev-01", snapshot_sha=load_snapshot(
        corpus, "dev-01").snapshot_sha, arm="C", seed=230703, seed_index=0)
    scope = Scope(allocation)
    plan = scope(ResearchPlan(question="Compare fresh synthetic airway expression",
        contrast=Contrast(case="asthma", control="control"),
        covariates=("age", "sex", "smoking", "batch"), gene_set_version=GENE_SET_VERSION)).plan
    (workspace / "policy.yaml").write_bytes((ROOT / "configs/policy.yaml").read_bytes())
    path = workspace / "evidence.sqlite"
    anonymous = EvidenceStore(path)
    admin = EvidenceStore(path, anonymous.bootstrap("task23-fresh-fixture-bootstrap-secret"))
    namespace = f"task23-{workspace.parent.name}-{workspace.name}"
    writer = admin.grant(WriterGrant(writer_id="orchestrator", namespace=namespace,
                                    role="ORCHESTRATOR"))
    gate = admin.grant(WriterGrant(writer_id="validator", namespace=namespace, role="VALIDATOR"))
    settings = RoleSettings(run_id="trick", namespace=namespace, workspace=workspace,
        corpus_root=corpus, task_id="dev-01", service_url=base_url,
        broker=Broker(load_catalog(ROOT / "configs/datasets.yaml"),
                      ROOT / "tests/fixtures/geo/cache",
                      transport=httpx.MockTransport(literature)),
        envelopes=tuple(RoleEnvelope(role=role, max_tokens=10000, max_tool_calls=100)
                        for role in ScientificRole))
    roles = ScientificRoles(settings, PhaseCallbacks(scope, Lock(base_url)))
    stores = WorkflowStores(SQLiteWorkflowStore(workspace / "workflow.sqlite"),
                            EvidenceStore(path, writer))
    graph = WorkflowGraph(stores, roles.handlers(), timeout_seconds=30.0)
    spec = RunSpec(run_id="trick", namespace=namespace, workspace=workspace,
        request=plan.question, plan=plan, policy=reference(workspace / "policy.yaml", workspace),
        budget=RunBudget(max_tokens=50000, max_tool_calls=200, timeout_seconds=30.0,
                         seed=allocation.seed))
    return Component(graph, roles, EvidenceStore(path, gate), allocation, spec)


@dataclass(frozen=True, slots=True)
class Executor:
    c: Component

    def prepare(self, request: RunRequest) -> PreparedRun:
        spec = self.c.spec.model_copy(update={"request": request.question, "plan":
            ResearchPlan.model_validate(self.c.spec.plan.model_dump(exclude={"plan_sha256"}) | {
                "question": request.question})})
        return PreparedRun(run=spec, cohort_id=request.cohort_id, arm=request.arm,
                           provider_mode=request.provider_mode)

    def execute(self, run_id: str) -> None:
        self.c.graph.run(run_id)


def api(c: Component) -> FastAPI:
    return create_app(APIConfig(catalog_path=c.spec.workspace / "api.sqlite",
        graphs={c.spec.namespace: c.graph}, policy=Policy.load(ROOT / "configs/policy.yaml")),
        executor=Executor(c))
