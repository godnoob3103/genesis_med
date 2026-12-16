import hashlib
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from math import isfinite
from pathlib import Path

from pydantic import ValidationError

from genesis_med.evidence import (
    Append,
    EvidenceError,
    ReleaseRecord,
    RunSnapshot,
    RunSpec,
    ToolRun,
    WorkflowRecord,
    WriterGrant,
    WriterKey,
    initialize_schema,
)
from genesis_med.policy import apply_transition
from genesis_med.schemas import (
    CandidateRegistry,
    DomainModel,
    EvidenceItem,
    GroundedClaim,
    TransitionEvent,
    WorkflowState,
    canonical_json,
)


class EvidenceStore:
    def __init__(self, path: Path, principal: WriterKey | None = None,
                 timeout_seconds: float = 5.0) -> None:
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise EvidenceError("invalid-timeout")
        self.path, self.principal, self.timeout_seconds = path.resolve(), principal, timeout_seconds
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            initialize_schema(db)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, timeout=self.timeout_seconds,
                                         isolation_level="IMMEDIATE")) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                key = self.principal
                db.create_function("current_writer", 0, lambda: key.writer_id if key else "")
                db.create_function("writer_hash", 0, lambda: hashlib.sha256(
                    key.secret.encode()).hexdigest() if key else "")
                with db:
                    yield db
        except sqlite3.Error as error:
            code = "release-exists" if "release-exists" in str(error) else "sqlite-rejected"
            raise EvidenceError(code, str(error)) from error

    def bootstrap(self, secret: str) -> WriterKey:
        if len(secret) < 32:
            raise EvidenceError("weak-bootstrap-secret")
        key = WriterKey(writer_id="__admin__", secret=secret)
        bootstrap = EvidenceStore(self.path, key, self.timeout_seconds)
        with bootstrap._connection() as db:
            db.execute("INSERT INTO writers VALUES(?,?,?,?,?)", (
                key.writer_id, "*", "ADMIN", hashlib.sha256(secret.encode()).hexdigest(), "{}"))
        return key

    def grant(self, grant: WriterGrant) -> WriterKey:
        grant = WriterGrant.model_validate(grant)
        key = WriterKey(writer_id=grant.writer_id, secret=secrets.token_urlsafe(32))
        with self._connection() as db:
            db.execute("INSERT INTO writers VALUES(?,?,?,?,?)", (
                grant.writer_id, grant.namespace, grant.role,
                hashlib.sha256(key.secret.encode()).hexdigest(), grant.model_dump_json()))
        return key

    def _guard(self, db: sqlite3.Connection, run_id: str) -> RunSpec:
        key = self.principal
        if key is None:
            raise EvidenceError("unauthorized-writer")
        row = db.execute("SELECT r.body FROM runs r JOIN writers w ON w.namespace=r.namespace "
                         "WHERE r.run_id=? AND w.writer_id=? AND w.secret_hash=?", (
                             run_id, key.writer_id, hashlib.sha256(key.secret.encode()).hexdigest()
                         )).fetchone()
        if row is None:
            raise EvidenceError("unauthorized-or-missing-run", run_id)
        return RunSpec.model_validate_json(row[0])

    def _insert(self, db: sqlite3.Connection, row: Append) -> None:
        payload = type(row.payload).model_validate(row.payload)
        writer = self.principal.writer_id if self.principal else ""
        columns = "run_id,item_id,writer_id,body"
        values: tuple[str, ...] = (row.run_id, row.item_id, writer, payload.model_dump_json())
        if row.tool_run_id is not None:
            columns, values = columns + ",tool_run_id", (*values, row.tool_run_id)
        db.execute(f"INSERT INTO {row.table}({columns}) VALUES({','.join('?' for _ in values)})",
                   values)

    def create_run(self, run: RunSpec) -> WorkflowState:
        from genesis_med.validator.policy import Policy, public_bytes

        run = RunSpec.model_validate(run)
        policy = Policy.model_validate_json(public_bytes(run.workspace, run.policy))
        reasons = policy.check_request(run.request + "\n" + run.plan.question)
        if reasons:
            raise EvidenceError("policy-denied", ",".join(r.code for r in reasons))
        for ref in run.manifests:
            public_bytes(run.workspace, ref)
        with self._connection() as db:
            db.execute("INSERT INTO runs VALUES(?,?,?,?)", (run.run_id, run.namespace,
                       self.principal.writer_id if self.principal else "", run.model_dump_json()))
        return WorkflowState(run_id=run.run_id)

    def append_tool(self, run_id: str, tool: ToolRun) -> None:
        from genesis_med.validator.policy import load_output

        tool = ToolRun.model_validate(tool)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(db, run_id)
            if tool.phase is not snapshot.state.phase:
                raise EvidenceError("tool-phase-mismatch")
            load_output(snapshot.run.workspace, tool)
            self._insert(db, Append("tool_runs", run_id, tool.tool_run_id, tool))

    def append_evidence(self, run_id: str, evidence: EvidenceItem) -> None:
        from genesis_med.validator.policy import public_content

        public_content(evidence.content.encode())
        with self._connection() as db:
            self._guard(db, run_id)
            self._insert(db, Append("evidence_items", run_id, evidence.evidence_id,
                                   evidence, evidence.tool_run_id))

    def append_claim(self, run_id: str, claim: GroundedClaim) -> None:
        with self._connection() as db:
            self._guard(db, run_id)
            self._insert(db, Append("claims", run_id, claim.claim_id, claim))

    def transition(self, event: TransitionEvent) -> WorkflowState:
        event = TransitionEvent.model_validate(event)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(db, event.run_id)
            state = apply_transition(snapshot.state, event)
            if state.registry is not None and state.registry != snapshot.state.registry:
                if (state.registry.scope_id != snapshot.run.plan.scope_id or
                        state.registry.plan_sha256 != snapshot.run.plan.plan_sha256):
                    raise EvidenceError("registry-plan-mismatch")
                self._insert(db, Append("registries", event.run_id,
                                       state.registry.registry_sha256, state.registry))
            self._insert(db, Append("events", event.run_id, str(state.version),
                                   WorkflowRecord(event=event, state=state)))
        return state

    def _snapshot(self, db: sqlite3.Connection, run_id: str) -> RunSnapshot:
        run = self._guard(db, run_id)

        def records[T: DomainModel](table: str, model: type[T]) -> tuple[T, ...]:
            rows = db.execute(f"SELECT body FROM {table} WHERE run_id=? ORDER BY rowid",
                              (run_id,)).fetchall()
            return tuple(model.model_validate_json(row[0]) for row in rows)

        events = records("events", WorkflowRecord)
        state = WorkflowState(run_id=run_id)
        for record in events:
            state = apply_transition(state, record.event)
            if state != record.state:
                raise EvidenceError("event-integrity")
        releases = records("release_decisions", ReleaseRecord)
        return RunSnapshot(run=run, state=state, events=events, tools=records("tool_runs", ToolRun),
                           evidence=records("evidence_items", EvidenceItem),
                           claims=records("claims", GroundedClaim),
                           registries=records("registries", CandidateRegistry),
                           release=releases[0] if releases else None)

    def snapshot(self, run_id: str) -> RunSnapshot:
        try:
            with self._connection() as db:
                db.execute("BEGIN")
                return self._snapshot(db, run_id)
        except ValidationError as error:
            raise EvidenceError("stored-record-invalid", str(error)) from error

    def release(self, run_id: str) -> ReleaseRecord:
        from genesis_med.validator import Policy, Validator
        from genesis_med.validator.policy import public_bytes

        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._snapshot(db, run_id)
            if snapshot.release is not None:
                raise EvidenceError("release-exists", run_id)
            policy = Policy.model_validate_json(public_bytes(snapshot.run.workspace,
                                                             snapshot.run.policy))
            decision = Validator(policy).evaluate(snapshot)
            release = ReleaseRecord(decision=decision, policy_sha256=snapshot.run.policy.sha256,
                                    snapshot_sha256=hashlib.sha256(canonical_json(
                                        snapshot.model_dump(mode="json", exclude={"release"})
                                    )).hexdigest())
            self._insert(db, Append("release_decisions", run_id, "release", release))
        return release

    def read_release(self, run_id: str) -> ReleaseRecord:
        release = self.snapshot(run_id).release
        if release is None:
            raise EvidenceError("release-missing", run_id)
        return release
