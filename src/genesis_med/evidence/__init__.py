"""Task 6 persistence payloads; scientific records remain in genesis_med.schemas."""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import Field, model_validator

from genesis_med.schemas import (
    ArtifactRef,
    CandidateRegistry,
    DomainModel,
    EvidenceItem,
    GroundedClaim,
    Phase,
    ReleaseDecision,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    TransitionEvent,
    WorkflowState,
)
from genesis_med.schemas.models import SHA256, Identifier

type Role = Literal["ORCHESTRATOR", "ARCHIVIST", "HYPOTHESIS", "BIOLOGIST", "EXPERIMENTER",
                    "NEMESIS", "VALIDATOR"]


class EvidenceError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class WriterKey(DomainModel):
    writer_id: Identifier
    secret: Annotated[str, Field(min_length=1, repr=False)]


class WriterGrant(DomainModel):
    writer_id: Identifier
    namespace: Identifier
    role: Role


class ArtifactValue(DomainModel):
    field: Identifier
    value: str | float | bool


class RetrievedMetadata(DomainModel):
    source: Literal["pubmed", "doi", "geo"]
    identifier: Identifier
    title: Identifier
    genes: tuple[Identifier, ...] = ()


class ToolOutput(DomainModel):
    values: tuple[ArtifactValue, ...] = ()
    genes: tuple[Identifier, ...] = ()
    citations: tuple[RetrievalProvenance, ...] = ()

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({v.field for v in self.values}) != len(self.values):
            raise EvidenceError("duplicate-artifact-field")
        if len(set(self.genes)) != len(self.genes):
            raise EvidenceError("duplicate-artifact-gene")
        return self


class ToolRun(DomainModel):
    tool_run_id: Identifier
    tool_name: Identifier
    phase: Phase
    output: ArtifactRef
    code: ArtifactRef
    log: ArtifactRef
    resources: tuple[ArtifactRef, ...] = ()
    input_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    elapsed_seconds: Annotated[float, Field(ge=0.0)]
    exit_code: Annotated[int, Field(ge=0, le=255)] = 0
    status: Literal["success", "failed"] = "success"
    provider: str | None = None
    model: str | None = None

    @model_validator(mode="after")
    def exit_integrity(self) -> Self:
        if (self.status == "success") != (self.exit_code == 0):
            raise EvidenceError("tool-exit-mismatch")
        return self


class RunSpec(DomainModel):
    run_id: Identifier
    namespace: Identifier
    workspace: Path
    request: Identifier
    plan: ResearchPlan
    budget: RunBudget
    policy: ArtifactRef
    manifests: tuple[ArtifactRef, ...] = ()


class WorkflowRecord(DomainModel):
    event: TransitionEvent
    state: WorkflowState


class ReleaseRecord(DomainModel):
    decision: ReleaseDecision
    policy_sha256: SHA256
    snapshot_sha256: SHA256


class RunSnapshot(DomainModel):
    run: RunSpec
    state: WorkflowState
    events: tuple[WorkflowRecord, ...] = ()
    tools: tuple[ToolRun, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    claims: tuple[GroundedClaim, ...] = ()
    registries: tuple[CandidateRegistry, ...] = ()
    release: ReleaseRecord | None = None


@dataclass(frozen=True, slots=True)
class Append:
    table: str
    run_id: str
    item_id: str
    payload: DomainModel
    tool_run_id: str | None = None


TABLE_RULES: Final = {
    "events": ("ORCHESTRATOR", "json_extract(body,'$.state.version')>0 AND "
               "json_extract(body,'$.state.run_id')=run_id AND "
               "json_extract(body,'$.event.run_id')=run_id AND "
               "CAST(json_extract(body,'$.state.version') AS TEXT)=item_id"),
    "tool_runs": ("ORCHESTRATOR,ARCHIVIST,BIOLOGIST,EXPERIMENTER",
                   "json_extract(body,'$.tool_run_id')=item_id AND "
                   "json_extract(body,'$.input_tokens')>=0 AND "
                  "json_extract(body,'$.output_tokens')>=0 AND "
                  "json_extract(body,'$.elapsed_seconds')>=0 AND "
                  "json_extract(body,'$.status') IN ('success','failed') AND "
                  "((json_extract(body,'$.status')='success')="
                  "(json_extract(body,'$.exit_code')=0))"),
    "evidence_items": ("ORCHESTRATOR,ARCHIVIST,BIOLOGIST,EXPERIMENTER",
                        "json_extract(body,'$.evidence_id')=item_id AND "
                        "json_extract(body,'$.tool_run_id')=tool_run_id AND "
                        "json_extract(body,'$.verified') IN (0,1)"),
    "claims": ("ORCHESTRATOR,HYPOTHESIS,BIOLOGIST,EXPERIMENTER,NEMESIS",
                "json_extract(body,'$.claim_id')=item_id AND json_type(body,'$.slots')='array'"),
    "registries": ("ORCHESTRATOR", "json_extract(body,'$.registry_sha256')=item_id AND "
                   "json_extract(body,'$.locked') IN (0,1)"),
    "release_decisions": ("VALIDATOR", "item_id='release' AND "
                          "json_extract(body,'$.decision.run_id')=run_id AND "
                          "json_extract(body,'$.decision.allowed') IN (0,1) AND "
                          "length(json_extract(body,'$.policy_sha256'))=64 AND "
                          "length(json_extract(body,'$.snapshot_sha256'))=64"),
}


def initialize_schema(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS writers (writer_id TEXT PRIMARY KEY, "
               "namespace TEXT NOT NULL CHECK(length(namespace)>0), role TEXT NOT NULL "
               "CHECK(role IN ('ADMIN','ORCHESTRATOR','ARCHIVIST','HYPOTHESIS','BIOLOGIST',"
               "'EXPERIMENTER','NEMESIS','VALIDATOR')), secret_hash TEXT NOT NULL "
               "CHECK(length(secret_hash)=64), body TEXT NOT NULL CHECK(json_valid(body)))")
    db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY "
               "CHECK(length(run_id)>0), namespace TEXT NOT NULL CHECK(length(namespace)>0), "
               "writer_id TEXT NOT NULL REFERENCES writers(writer_id), body TEXT NOT NULL "
               "CHECK(json_valid(body) AND COALESCE(json_extract(body,'$.run_id')=run_id "
               "AND json_extract(body,'$.namespace')=namespace,0)))")
    for table, (roles, rule) in TABLE_RULES.items():
        column = ", tool_run_id TEXT NOT NULL" if table == "evidence_items" else ""
        fk = (", FOREIGN KEY(run_id,tool_run_id) REFERENCES tool_runs(run_id,item_id)"
              if table == "evidence_items" else "")
        unique = ", UNIQUE(run_id)" if table == "release_decisions" else ""
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} (run_id TEXT NOT NULL "
                   "REFERENCES runs(run_id), item_id TEXT NOT NULL CHECK(length(item_id)>0), "
                   "writer_id TEXT NOT NULL REFERENCES writers(writer_id), body TEXT NOT NULL "
                   f"CHECK(json_valid(body) AND COALESCE(({rule}),0)){column}, "
                   f"PRIMARY KEY(run_id,item_id){fk}{unique})")
        _insert_trigger(db, (table, roles, "(SELECT namespace FROM runs WHERE run_id=NEW.run_id)"))
    _insert_trigger(db, ("runs", "ORCHESTRATOR", "NEW.namespace"))
    db.execute("CREATE TRIGGER IF NOT EXISTS writers_authorize BEFORE INSERT ON writers "
               "BEGIN SELECT RAISE(ABORT,'unauthorized-writer') WHERE "
               "NOT ((NOT EXISTS(SELECT 1 FROM writers) AND NEW.role='ADMIN' "
               "AND NEW.writer_id='__admin__' AND NEW.secret_hash=writer_hash()) OR "
               "(NEW.role!='ADMIN' AND EXISTS(SELECT 1 FROM writers WHERE "
               "writer_id=current_writer() AND secret_hash=writer_hash() AND role='ADMIN'))); END")
    for table in ("writers", "runs", *TABLE_RULES):
        identity = ("writer_id=NEW.writer_id" if table == "writers" else
                    "run_id=NEW.run_id" if table == "runs" else
                    "run_id=NEW.run_id AND item_id=NEW.item_id")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_replace BEFORE INSERT ON {table} "
                   "BEGIN SELECT RAISE(ABORT,'append-only') WHERE "
                   f"EXISTS(SELECT 1 FROM {table} WHERE {identity}); END")
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_{operation.lower()} "
                       f"BEFORE {operation} ON {table} BEGIN "
                       "SELECT RAISE(ABORT,'append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS claims_links BEFORE INSERT ON claims BEGIN "
               "SELECT RAISE(ABORT,'evidence-reference') WHERE EXISTS(SELECT 1 FROM "
               "json_each(NEW.body,'$.slots') s WHERE NOT EXISTS(SELECT 1 FROM evidence_items e "
               "WHERE e.run_id=NEW.run_id AND "
               "e.item_id=json_extract(s.value,'$.evidence_id'))); END")


def _insert_trigger(db: sqlite3.Connection, rule: tuple[str, str, str]) -> None:
    table, roles, namespace = rule
    allowed = ",".join(f"'{role}'" for role in roles.split(","))
    closed = ("" if table == "runs" else "SELECT RAISE(ABORT,'release-exists') WHERE "
              "EXISTS(SELECT 1 FROM release_decisions WHERE run_id=NEW.run_id);")
    db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_authorize BEFORE INSERT ON {table} BEGIN "
               "SELECT RAISE(ABORT,'unauthorized-writer') WHERE NEW.writer_id!=current_writer() "
               "OR NOT EXISTS(SELECT 1 FROM writers WHERE writer_id=current_writer() "
               f"AND secret_hash=writer_hash() AND namespace={namespace} AND role IN ({allowed}));"
               f"{closed} END")
