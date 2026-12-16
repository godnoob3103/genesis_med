import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import assert_never

from pydantic import ValidationError

from genesis_med.schemas import ScopeEnvelope, artifact_digest, canonical_json, scientific_digest
from genesis_med.schemas import scope_digest as digest_scope
from genesis_med.stat_engine.protocol import (
    DROP_ORDER,
    EFFECT_THRESHOLD,
    METHOD_VERSION,
    Q_THRESHOLD,
)

from .database import initialize, row_record_query
from .models import (
    Allocation,
    BindingRequest,
    ErrorBody,
    HoldoutError,
    ReplicationResult,
    ScopeRecord,
    ScopeState,
    ServiceConfig,
)


class HoldoutStore:
    def __init__(self, config: ServiceConfig) -> None:
        self.config = config
        with self.connection() as connection:
            initialize(connection)
        with self.connection(write=True) as connection:
            fingerprint = canonical_json(config.model_dump(mode="json", exclude={"database_path"}))
            existing = connection.execute("SELECT body FROM configuration").fetchone()
            if existing is None:
                connection.execute("INSERT INTO configuration VALUES (?)", (fingerprint,))
                connection.executemany("INSERT INTO allocations VALUES (?,?,?,?,?)", (
                    (a.task_id, a.snapshot_sha, a.arm, a.seed, a.seed_index)
                    for a in config.allocations))
            elif existing["body"] != fingerprint:
                raise HoldoutError(503, ErrorBody(code="configuration_mismatch"))

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.config.database_path, timeout=30.0,
                                         isolation_level=None)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA synchronous=FULL")
                with connection:
                    if write:
                        connection.execute("BEGIN IMMEDIATE")
                    yield connection
        except sqlite3.DatabaseError as error:
            raise HoldoutError(503, ErrorBody(code="store_error")) from error
        except (ValidationError, ValueError) as error:
            raise HoldoutError(503, ErrorBody(code="store_corrupt")) from error

    def verify(self, request: BindingRequest) -> Allocation:
        envelope, plan, registry = request.envelope, request.plan, request.registry
        allocation = next((a for a in self.config.allocations
                           if (a.task_id, a.snapshot_sha, a.arm, a.seed) == (
                               envelope.task_id, envelope.snapshot_sha, envelope.arm,
                               envelope.seed)), None)
        if allocation is None:
            raise HoldoutError(403, ErrorBody(code="unknown_allocation"))
        expected_plan = scientific_digest(plan.model_dump(mode="json"))
        expected_envelope = ScopeEnvelope(task_id=allocation.task_id,
            snapshot_sha=allocation.snapshot_sha, arm=allocation.arm, seed=allocation.seed,
            plan_sha256=expected_plan)
        expected_scope = digest_scope(expected_envelope.model_dump(mode="json"))
        if (envelope != expected_envelope or plan.plan_sha256 != expected_plan
                or plan.scope_id != expected_scope or registry.scope_id != expected_scope
                or registry.plan_sha256 != expected_plan or not registry.locked
                or registry.registry_sha256 != artifact_digest(
                    registry.model_dump(mode="json"), "registry_sha256")
                or plan.method_version != METHOD_VERSION or plan.q_threshold != Q_THRESHOLD
                or plan.effect_threshold != EFFECT_THRESHOLD
                or any(name not in DROP_ORDER for name in plan.covariates)):
            raise HoldoutError(403, ErrorBody(code="binding_mismatch"))
        return allocation

    @staticmethod
    def record(row: sqlite3.Row) -> ScopeRecord:
        allocation = Allocation.model_validate({field: row[field] for field in (
            "task_id", "snapshot_sha", "arm", "seed", "seed_index")})
        return ScopeRecord(allocation=allocation,
            binding=BindingRequest.model_validate_json(row["binding_json"]),
            state=ScopeState(row["state"]), result=(
                ReplicationResult.model_validate_json(row["result_json"])
                if row["result_json"] is not None else None),
            interruption_reason=row["interruption_reason"])

    def read_scope(self, scope_id: str) -> ScopeRecord:
        with self.connection() as connection:
            row = connection.execute(row_record_query() + " WHERE scope_id=?",
                                     (scope_id,)).fetchone()
            if row is None:
                raise HoldoutError(404, ErrorBody(code="unknown_scope"))
            return self.record(row)

    def reserve(self, request: BindingRequest) -> ScopeRecord:
        allocation = self.verify(request)
        if not request.registry.candidates:
            raise HoldoutError(422, ErrorBody(code="no_candidates"))
        with self.connection(write=True) as connection:
            row = connection.execute(row_record_query() + " WHERE task_id=? AND snapshot_sha=?"
                " AND arm=? AND seed=?", (allocation.task_id, allocation.snapshot_sha,
                                         allocation.arm, allocation.seed)).fetchone()
            if row is not None:
                record = self.record(row)
                if record.binding != request:
                    raise HoldoutError(403, ErrorBody(code="allocation_already_bound"))
                return record
            record = ScopeRecord(allocation=allocation, binding=request,
                                 state=ScopeState.RESERVED)
            connection.execute("INSERT INTO scopes VALUES (?,?,?,?,?,?,?,?,?)", (
                request.scope_id, allocation.task_id, allocation.snapshot_sha, allocation.arm,
                allocation.seed, request.model_dump_json(), ScopeState.RESERVED.value,
                None, None))
            return record

    def claim(self, request: BindingRequest) -> ScopeRecord:
        self.verify(request)
        with self.connection(write=True) as connection:
            row = connection.execute(row_record_query() + " WHERE scope_id=?",
                                     (request.scope_id,)).fetchone()
            if row is None:
                raise HoldoutError(403, ErrorBody(code="unbound_scope"))
            record = self.record(row)
            if record.binding != request:
                raise HoldoutError(403, ErrorBody(code="binding_mismatch"))
            match record.state:
                case ScopeState.RESERVED:
                    connection.execute("UPDATE scopes SET state='running'"
                        " WHERE scope_id=? AND state='reserved'", (request.scope_id,))
                    return ScopeRecord(allocation=record.allocation, binding=request,
                                       state=ScopeState.RUNNING)
                case ScopeState.RUNNING:
                    raise HoldoutError(409, ErrorBody(code="busy", record=record))
                case ScopeState.TERMINAL_OK | ScopeState.TERMINAL_FAIL:
                    raise HoldoutError(409, ErrorBody(code="already_completed", record=record))
                case ScopeState.INDETERMINATE:
                    raise HoldoutError(409, ErrorBody(code="indeterminate", record=record))
                case unreachable:
                    assert_never(unreachable)

    def finish(self, result: ReplicationResult) -> ScopeRecord:
        state = ScopeState.TERMINAL_FAIL if result.verdict == "fail" else ScopeState.TERMINAL_OK
        with self.connection(write=True) as connection:
            row = connection.execute(row_record_query() + " WHERE scope_id=?",
                                     (result.scope_id,)).fetchone()
            if row is None:
                raise HoldoutError(403, ErrorBody(code="unbound_scope"))
            record = self.record(row)
            if (result.plan_sha256 != record.binding.plan.plan_sha256
                    or result.registry_sha256 != record.binding.registry.registry_sha256):
                raise HoldoutError(503, ErrorBody(code="result_binding_mismatch"))
            changed = connection.execute("UPDATE scopes SET state=?,result_json=?"
                " WHERE scope_id=? AND state='running'", (state.value, result.model_dump_json(),
                                                         result.scope_id)).rowcount
            if changed != 1:
                raise HoldoutError(409, ErrorBody(code="indeterminate"))
            return ScopeRecord(allocation=record.allocation, binding=record.binding,
                               state=state, result=result)

    def interrupt(self, scope_id: str, reason: str) -> None:
        with self.connection(write=True) as connection:
            connection.execute("UPDATE scopes SET state='indeterminate', interruption_reason=?"
                " WHERE scope_id=? AND state IN ('reserved','running')", (reason, scope_id))

    def recover(self) -> None:
        with self.connection(write=True) as connection:
            connection.execute("UPDATE scopes SET state='indeterminate',"
                " interruption_reason='service_interrupted' WHERE state IN ('reserved','running')")
