# SIZE_OK: Task 16 owns this single persistent entitlement state machine and its public models.
"""Finite allocations, continuing consumption, and the PLAN/LOCK boundary for all arms."""

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import Field, ValidationError, model_validator

from genesis_med.data_audit.synthetic import DEV_IDS, EVAL_IDS, load_snapshot
from genesis_med.holdout_service import (
    Allocation,
    BindingRequest,
    HoldoutClient,
    HoldoutTransportError,
    ScopeRecord,
    ScopeState,
)
from genesis_med.llm.provider import TokenUsage
from genesis_med.schemas import (
    ArtifactRef,
    CandidateRegistry,
    DomainModel,
    Phase,
    ResearchPlan,
    RunBudget,
    ScopeEnvelope,
    artifact_digest,
    canonical_json,
    scientific_digest,
    scope_digest,
)
from genesis_med.schemas.hashes import validate_digest
from genesis_med.schemas.models import SHA256, Arm, Count, Identifier, Seed

MASTER_SEED: Final = 20261207
PRODUCTION_NAMESPACE: Final = "genesis-med-production-v1.1"
ARMS: Final[tuple[Arm, ...]] = ("A", "B", "C", "D")
type SeedIndex = Annotated[int, Field(ge=0, le=2)]


class EntitlementRefusedError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class EntitlementConflictError(EntitlementRefusedError):
    pass


class ManifestError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def derive_seed(task_id: Identifier, arm: Arm, seed_index: SeedIndex) -> Seed:
    """Hash UTF-8 decimal master|task_id|arm|decimal index, without a newline; take low 32 bits."""
    encoded = f"{MASTER_SEED}|{task_id}|{arm}|{seed_index}".encode()
    return int.from_bytes(sha256(encoded).digest(), "big") % 2**32


def seed_path(seed: Seed) -> str:
    return f"{seed:010d}"


def allocation_id(allocation: Allocation) -> str:
    return sha256(canonical_json(allocation.model_dump(mode="json"))).hexdigest()


class EntitlementManifest(DomainModel):
    version: Literal["entitlement.v1.1"] = "entitlement.v1.1"
    master_seed: Literal[20261207] = MASTER_SEED
    seed_encoding: Literal["utf8-pipe-v1"] = "utf8-pipe-v1"
    namespace: Identifier = PRODUCTION_NAMESPACE
    purpose: Literal["production", "fixture"] = "production"
    allocations: Annotated[tuple[Allocation, ...], Field(min_length=1)]
    manifest_sha256: SHA256 = Field(default="", validate_default=False)

    @model_validator(mode="after")
    def seal(self) -> Self:
        for field in ("seed", "seed_index"):
            keys = [(a.task_id, a.snapshot_sha, a.arm, getattr(a, field)) for a in self.allocations]
            if len(keys) != len(set(keys)):
                raise ManifestError(f"duplicate_{field}")
        for allocation in self.allocations:
            if (allocation.task_id not in (*EVAL_IDS, *DEV_IDS)
                    or (allocation.task_id in DEV_IDS and allocation.seed_index != 0)
                    or allocation.seed != derive_seed(allocation.task_id, allocation.arm,
                                                      allocation.seed_index)):
                raise ManifestError("invalid_tuple_identity")
        if self.purpose == "production":
            expected = {(task, arm, index) for task in (*EVAL_IDS, *DEV_IDS) for arm in ARMS
                        for index in range(1 if task in DEV_IDS else 3)}
            if (self.namespace != PRODUCTION_NAMESPACE or len(self.allocations) != 300
                    or {(a.task_id, a.arm, a.seed_index) for a in self.allocations} != expected):
                raise ManifestError("production_matrix")
        elif self.namespace == PRODUCTION_NAMESPACE:
            raise ManifestError("fixture_namespace")
        expected_digest = artifact_digest(self.model_dump(mode="json"), "manifest_sha256")
        object.__setattr__(self, "manifest_sha256",
                           validate_digest(self.manifest_sha256, expected_digest))
        return self


def build_manifest(corpus_root: Path) -> EntitlementManifest:
    rows: list[Allocation] = []
    for task in (*EVAL_IDS, *DEV_IDS):
        snapshot = load_snapshot(corpus_root, task)
        rows.extend(Allocation(task_id=task, snapshot_sha=snapshot.snapshot_sha, arm=arm,
            seed=derive_seed(task, arm, index), seed_index=index) for arm in ARMS
            for index in range(1 if task in DEV_IDS else 3))
    return EntitlementManifest(allocations=tuple(rows))


def verify_snapshots(manifest: EntitlementManifest, corpus_root: Path) -> None:
    actual = {task: load_snapshot(corpus_root, task).snapshot_sha
              for task in {a.task_id for a in manifest.allocations}}
    if any(a.snapshot_sha != actual[a.task_id] for a in manifest.allocations):
        raise EntitlementRefusedError("stale_snapshot")


def load_manifest(path: Path, corpus_root: Path) -> EntitlementManifest:
    manifest = EntitlementManifest.model_validate_json(path.read_bytes())
    verify_snapshots(manifest, corpus_root)
    return manifest


class EntitlementConfig(DomainModel):
    database_path: Path
    corpus_root: Path
    artifact_root: Path
    manifest: EntitlementManifest

    @model_validator(mode="after")
    def safe_paths(self) -> Self:
        for protected in ("data/synthetic", "data/holdout_locked", "oracle"):
            root = (self.corpus_root / protected).resolve()
            if any(path.resolve().is_relative_to(root)
                   for path in (self.database_path, self.artifact_root)):
                raise ManifestError("output_in_protected_input")
        return self


class SlotState(StrEnum):
    ALLOCATED = "allocated"
    RESERVED = "reserved"
    RUNNING = "running"
    TERMINAL_OK = "terminal_ok"
    TERMINAL_FAIL = "terminal_fail"
    INDETERMINATE = "indeterminate"


class ScientificOutcome(StrEnum):
    REPLICATION_PASS = "replication_pass"
    REPLICATION_FAIL = "replication_fail"
    REPLICATION_INCONCLUSIVE = "replication_inconclusive"
    NO_CANDIDATES = "no_candidates"
    COMPLETED_NO_CLAIM = "completed_no_claim"
    HALTED_SAFE = "halted_safe"
    ANALYSIS_ERROR = "analysis_error"


class UsageEntry(DomainModel):
    event_id: Identifier
    role: Identifier
    phase: Phase
    usage: TokenUsage


class UsageTotals(DomainModel):
    input_tokens: Count = 0
    output_tokens: Count = 0
    tool_calls: Count = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class RoleUsage(DomainModel):
    role: Identifier
    consumed: UsageTotals


class ContinuingBudget(DomainModel):
    limits: RunBudget
    aggregate: UsageTotals
    roles: tuple[RoleUsage, ...]

    @property
    def remaining(self) -> RunBudget:
        return RunBudget(max_tokens=max(0, self.limits.max_tokens - self.aggregate.total_tokens),
            max_tool_calls=max(0, self.limits.max_tool_calls - self.aggregate.tool_calls),
            timeout_seconds=self.limits.timeout_seconds, seed=self.limits.seed)

    @property
    def exceeded(self) -> bool:
        return (self.aggregate.total_tokens > self.limits.max_tokens
                or self.aggregate.tool_calls > self.limits.max_tool_calls)


class Completion(DomainModel):
    expected_version: Count
    state: Literal[SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL]
    scientific_outcome: ScientificOutcome
    artifacts: Annotated[tuple[ArtifactRef, ...], Field(min_length=1)]
    holdout: ScopeRecord | None = None


class Interruption(DomainModel):
    expected_version: Count
    reason: Identifier


class SlotRecord(DomainModel):
    allocation: Allocation
    budget: RunBudget
    state: SlotState = SlotState.ALLOCATED
    version: Count = 0
    plan: ResearchPlan | None = None
    envelope: ScopeEnvelope | None = None
    binding: BindingRequest | None = None
    acknowledgement: ScopeRecord | None = None
    scientific_outcome: ScientificOutcome | None = None
    completion: Completion | None = None
    interruption_reason: Identifier | None = None


SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS configuration (body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS allocations (
 slot_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, snapshot_sha TEXT NOT NULL,
 arm TEXT NOT NULL CHECK(arm IN ('A','B','C','D')),
 seed INTEGER NOT NULL CHECK(seed BETWEEN 0 AND 4294967295),
 seed_index INTEGER NOT NULL CHECK(seed_index BETWEEN 0 AND 2),
 UNIQUE(task_id,snapshot_sha,arm,seed), UNIQUE(task_id,snapshot_sha,arm,seed_index));
CREATE TABLE IF NOT EXISTS slots (
 slot_id TEXT PRIMARY KEY REFERENCES allocations(slot_id), budget_json TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN
 ('allocated','reserved','running','terminal_ok','terminal_fail','indeterminate')),
 version INTEGER NOT NULL CHECK(version>=0), scope_id TEXT UNIQUE, plan_json TEXT,
 envelope_json TEXT, binding_json TEXT, acknowledgement_json TEXT,
 scientific_outcome TEXT CHECK(scientific_outcome IN
 ('replication_pass','replication_fail','replication_inconclusive','no_candidates',
  'completed_no_claim','halted_safe','analysis_error')),
 completion_json TEXT, interruption_reason TEXT,
 CHECK((plan_json IS NULL)=(envelope_json IS NULL)),
 CHECK((plan_json IS NULL)=(scope_id IS NULL)),
 CHECK(binding_json IS NULL OR plan_json IS NOT NULL),
 CHECK(acknowledgement_json IS NULL OR binding_json IS NOT NULL),
 CHECK(state NOT IN ('reserved','running') OR acknowledgement_json IS NOT NULL),
 CHECK((state IN ('terminal_ok','terminal_fail'))=(completion_json IS NOT NULL)),
 CHECK((completion_json IS NULL)=(scientific_outcome IS NULL)),
 CHECK((state='indeterminate')=(interruption_reason IS NOT NULL)));
CREATE TABLE IF NOT EXISTS usage_events (
 slot_id TEXT NOT NULL REFERENCES slots(slot_id), event_id TEXT NOT NULL,
 body TEXT NOT NULL, PRIMARY KEY(slot_id,event_id));
CREATE TRIGGER IF NOT EXISTS immutable_slot_delete BEFORE DELETE ON slots
BEGIN SELECT RAISE(ABORT,'immutable_slot'); END;
CREATE TRIGGER IF NOT EXISTS immutable_budget BEFORE UPDATE OF slot_id,budget_json ON slots
BEGIN SELECT RAISE(ABORT,'immutable_budget'); END;
CREATE TRIGGER IF NOT EXISTS immutable_plan
BEFORE UPDATE OF scope_id,plan_json,envelope_json ON slots
WHEN OLD.plan_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable_plan'); END;
CREATE TRIGGER IF NOT EXISTS immutable_binding BEFORE UPDATE OF binding_json ON slots
WHEN OLD.binding_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable_binding'); END;
CREATE TRIGGER IF NOT EXISTS immutable_ack BEFORE UPDATE OF acknowledgement_json ON slots
WHEN OLD.acknowledgement_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable_ack'); END;
CREATE TRIGGER IF NOT EXISTS immutable_outcome
BEFORE UPDATE OF scientific_outcome,completion_json ON slots
WHEN OLD.completion_json IS NOT NULL BEGIN SELECT RAISE(ABORT,'immutable_outcome'); END;
CREATE TRIGGER IF NOT EXISTS monotone_slot BEFORE UPDATE ON slots WHEN NOT (
 NEW.version=OLD.version+1 AND (
 OLD.state=NEW.state AND OLD.state IN ('allocated','reserved','running') OR
 OLD.state='allocated' AND NEW.state='reserved' OR
 OLD.state='reserved' AND NEW.state='running' OR
 OLD.state IN ('allocated','reserved','running') AND
 NEW.state IN ('terminal_ok','terminal_fail','indeterminate')))
BEGIN SELECT RAISE(ABORT,'invalid_transition'); END;
CREATE TRIGGER IF NOT EXISTS immutable_usage_update BEFORE UPDATE ON usage_events
BEGIN SELECT RAISE(ABORT,'immutable_usage'); END;
CREATE TRIGGER IF NOT EXISTS immutable_usage_delete BEFORE DELETE ON usage_events
BEGIN SELECT RAISE(ABORT,'immutable_usage'); END;
CREATE TRIGGER IF NOT EXISTS immutable_allocation_update BEFORE UPDATE ON allocations
BEGIN SELECT RAISE(ABORT,'immutable_allocation'); END;
CREATE TRIGGER IF NOT EXISTS immutable_allocation_delete BEFORE DELETE ON allocations
BEGIN SELECT RAISE(ABORT,'immutable_allocation'); END;
CREATE TRIGGER IF NOT EXISTS immutable_configuration_update BEFORE UPDATE ON configuration
BEGIN SELECT RAISE(ABORT,'immutable_configuration'); END;
CREATE TRIGGER IF NOT EXISTS immutable_configuration_delete BEFORE DELETE ON configuration
BEGIN SELECT RAISE(ABORT,'immutable_configuration'); END;
"""


class EntitlementStore:
    """The durable caller ledger. Opening it never decides whether interrupted work may resume."""

    def __init__(self, config: EntitlementConfig) -> None:
        self.config = EntitlementConfig.model_validate(config)
        verify_snapshots(self.config.manifest, self.config.corpus_root)
        with self.connection() as connection:
            connection.executescript(SCHEMA)
        with self.connection(write=True) as connection:
            fingerprint = canonical_json({"manifest": self.config.manifest.model_dump(mode="json"),
                "corpus_root": str(self.config.corpus_root.resolve()),
                "artifact_root": str(self.config.artifact_root.resolve())})
            existing = connection.execute("SELECT body FROM configuration").fetchone()
            if existing is None:
                connection.execute("INSERT INTO configuration VALUES (?)", (fingerprint,))
                connection.executemany("INSERT INTO allocations VALUES (?,?,?,?,?,?)", (
                    (allocation_id(a), a.task_id, a.snapshot_sha, a.arm, a.seed, a.seed_index)
                    for a in self.config.manifest.allocations))
            elif existing["body"] != fingerprint:
                raise EntitlementRefusedError("configuration_mismatch")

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
            raise EntitlementRefusedError("ledger_store_error") from error
        except ValidationError as error:
            raise EntitlementRefusedError("ledger_corrupt") from error

    def _key(self, allocation: Allocation) -> str:
        if allocation not in self.config.manifest.allocations:
            raise EntitlementRefusedError("unknown_allocation")
        return allocation_id(allocation)

    @staticmethod
    def _cas(cursor: sqlite3.Cursor) -> None:
        if cursor.rowcount != 1:
            raise EntitlementConflictError("stale_version")

    @staticmethod
    def _active(slot: SlotRecord) -> None:
        if slot.state is SlotState.INDETERMINATE:
            raise EntitlementRefusedError("indeterminate")
        if slot.state in (SlotState.TERMINAL_OK, SlotState.TERMINAL_FAIL):
            raise EntitlementRefusedError("terminal_slot")

    def _read(self, connection: sqlite3.Connection, allocation: Allocation) -> SlotRecord:
        row = connection.execute("SELECT * FROM slots WHERE slot_id=?",
                                 (self._key(allocation),)).fetchone()
        if row is None:
            raise EntitlementRefusedError("unclaimed_allocation")
        return SlotRecord(allocation=allocation, budget=RunBudget.model_validate_json(
            row["budget_json"]), state=SlotState(row["state"]), version=row["version"],
            plan=ResearchPlan.model_validate_json(row["plan_json"]) if row["plan_json"] else None,
            envelope=ScopeEnvelope.model_validate_json(row["envelope_json"])
                if row["envelope_json"] else None,
            binding=BindingRequest.model_validate_json(row["binding_json"])
                if row["binding_json"] else None,
            acknowledgement=ScopeRecord.model_validate_json(row["acknowledgement_json"])
                if row["acknowledgement_json"] else None,
            scientific_outcome=ScientificOutcome(row["scientific_outcome"])
                if row["scientific_outcome"] else None,
            completion=Completion.model_validate_json(row["completion_json"])
                if row["completion_json"] else None, interruption_reason=row["interruption_reason"])

    def read(self, allocation: Allocation) -> SlotRecord:
        with self.connection() as connection:
            return self._read(connection, allocation)

    def records(self) -> tuple[SlotRecord, ...]:
        with self.connection() as connection:
            claimed = {row[0] for row in connection.execute("SELECT slot_id FROM slots")}
            return tuple(self._read(connection, a) for a in self.config.manifest.allocations
                         if allocation_id(a) in claimed)

    def read_scope(self, scope_id: str) -> SlotRecord:
        with self.connection() as connection:
            row = connection.execute("SELECT slot_id FROM slots WHERE scope_id=?", (scope_id,)
                                     ).fetchone()
            if row is None:
                raise EntitlementRefusedError("unknown_scope")
            allocation = next(a for a in self.config.manifest.allocations
                              if allocation_id(a) == row["slot_id"])
            return self._read(connection, allocation)

    def claim(self, allocation: Allocation, budget: RunBudget) -> SlotRecord:
        key = self._key(allocation)
        budget = RunBudget.model_validate(budget)
        if budget.seed != allocation.seed:
            raise EntitlementRefusedError("budget_seed")
        with self.connection(write=True) as connection:
            if connection.execute("SELECT 1 FROM slots WHERE slot_id=?", (key,)).fetchone():
                raise EntitlementConflictError("allocation_consumed")
            connection.execute("INSERT INTO slots(slot_id,budget_json,state,version)"
                " VALUES (?,?,'allocated',0)", (key, budget.model_dump_json()))
        return SlotRecord(allocation=allocation, budget=budget)

    def prepare_plan(self, allocation: Allocation, plan: ResearchPlan) -> ResearchPlan:
        plan = ResearchPlan.model_validate(plan)
        if plan.scope_id is not None:
            raise EntitlementRefusedError("caller_scope")
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if slot.plan is not None:
                raise EntitlementConflictError("plan_frozen")
            digest = scientific_digest(plan.model_dump(mode="json"))
            envelope = ScopeEnvelope(task_id=allocation.task_id,
                snapshot_sha=allocation.snapshot_sha, arm=allocation.arm,
                seed=allocation.seed, plan_sha256=digest)
            scope = scope_digest(envelope.model_dump(mode="json"))
            prepared = ResearchPlan.model_validate(plan.model_dump() | {"scope_id": scope})
            self._cas(connection.execute("UPDATE slots SET plan_json=?,envelope_json=?,scope_id=?,"
                "version=version+1 WHERE slot_id=? AND version=?", (prepared.model_dump_json(),
                envelope.model_dump_json(), scope, self._key(allocation), slot.version)))
        return prepared

    def freeze(self, allocation: Allocation, binding: BindingRequest) -> None:
        binding = BindingRequest.model_validate(binding)
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if slot.binding is not None:
                raise EntitlementConflictError("lock_already_started")
            if (slot.plan is None or binding.plan != slot.plan or binding.envelope != slot.envelope
                    or binding.registry.scope_id != slot.plan.scope_id
                    or binding.registry.plan_sha256 != slot.plan.plan_sha256
                    or not binding.registry.locked):
                raise EntitlementRefusedError("binding_mismatch")
            self._cas(connection.execute("UPDATE slots SET binding_json=?,version=version+1"
                " WHERE slot_id=? AND version=? AND binding_json IS NULL", (
                binding.model_dump_json(), self._key(allocation), slot.version)))

    def acknowledge(self, allocation: Allocation, acknowledgement: ScopeRecord) -> None:
        acknowledgement = ScopeRecord.model_validate(acknowledgement)
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if (slot.binding is None or not slot.binding.registry.candidates
                    or acknowledgement.binding != slot.binding
                    or acknowledgement.allocation != allocation):
                raise EntitlementRefusedError("acknowledgement_mismatch")
            if slot.acknowledgement is not None:
                raise EntitlementConflictError("acknowledgement_frozen")
            indeterminate = acknowledgement.state is ScopeState.INDETERMINATE
            self._cas(connection.execute("UPDATE slots SET acknowledgement_json=?,state=?,"
                "interruption_reason=?,version=version+1 WHERE slot_id=? AND version=?", (
                acknowledgement.model_dump_json(), "indeterminate" if indeterminate else "reserved",
                "holdout_indeterminate" if indeterminate else None,
                self._key(allocation), slot.version)))
        if indeterminate:
            raise EntitlementRefusedError("indeterminate")

    def start_running(self, allocation: Allocation, expected_version: int) -> SlotRecord:
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if slot.state is not SlotState.RESERVED:
                raise EntitlementRefusedError("server_acknowledgement_required")
            if (slot.acknowledgement is None
                    or slot.acknowledgement.state is not ScopeState.RESERVED):
                raise EntitlementRefusedError("holdout_not_reserved")
            self._cas(connection.execute("UPDATE slots SET state='running',version=version+1"
                " WHERE slot_id=? AND version=? AND state='reserved'", (
                self._key(allocation), expected_version)))
        return SlotRecord.model_validate(slot.model_dump() | {
            "state": SlotState.RUNNING, "version": slot.version + 1})

    def usage(self, allocation: Allocation) -> tuple[UsageEntry, ...]:
        with self.connection() as connection:
            self._read(connection, allocation)
            return tuple(UsageEntry.model_validate_json(row[0]) for row in connection.execute(
                "SELECT body FROM usage_events WHERE slot_id=? ORDER BY event_id",
                (self._key(allocation),)))

    def record_usage(self, allocation: Allocation, entry: UsageEntry) -> None:
        entry = UsageEntry.model_validate(entry)
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            existing = connection.execute("SELECT body FROM usage_events WHERE slot_id=?"
                " AND event_id=?", (self._key(allocation), entry.event_id)).fetchone()
            if existing is not None:
                if UsageEntry.model_validate_json(existing[0]) != entry:
                    raise EntitlementConflictError("usage_event_conflict")
                return
            self._active(slot)
            connection.execute("INSERT INTO usage_events VALUES (?,?,?)", (
                self._key(allocation), entry.event_id, entry.model_dump_json()))
            self._cas(connection.execute("UPDATE slots SET version=version+1 WHERE slot_id=?"
                " AND version=?", (self._key(allocation), slot.version)))

    def budget(self, allocation: Allocation) -> ContinuingBudget:
        slot = self.read(allocation)
        entries = self.usage(allocation)
        roles = tuple(RoleUsage(role=role, consumed=UsageTotals(
            input_tokens=sum(e.usage.input_tokens for e in entries if e.role == role),
            output_tokens=sum(e.usage.output_tokens for e in entries if e.role == role),
            tool_calls=sum(e.usage.tool_calls for e in entries if e.role == role)))
            for role in sorted({e.role for e in entries}))
        return ContinuingBudget(limits=slot.budget, roles=roles, aggregate=UsageTotals(
            input_tokens=sum(r.consumed.input_tokens for r in roles),
            output_tokens=sum(r.consumed.output_tokens for r in roles),
            tool_calls=sum(r.consumed.tool_calls for r in roles)))

    @staticmethod
    def _artifact_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _verify_artifacts(self, completion: Completion
                          ) -> tuple[tuple[Path, tuple[int, int, int, int, int]], ...]:
        root = self.config.artifact_root.resolve()
        verified: list[tuple[Path, tuple[int, int, int, int, int]]] = []
        for reference in completion.artifacts:
            try:
                path = (root / reference.path).resolve()
                if not path.is_relative_to(root):
                    raise EntitlementRefusedError("artifact_mismatch")
                before = path.stat()
                if not stat.S_ISREG(before.st_mode):
                    raise EntitlementRefusedError("artifact_mismatch")
                with path.open("rb") as artifact:
                    opened = os.fstat(artifact.fileno())
                    # Windows path and descriptor stat can report different ctimes.
                    # Compare metadata within each API and file identity across them.
                    if (not stat.S_ISREG(opened.st_mode)
                            or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)):
                        raise EntitlementRefusedError("artifact_mismatch")
                    digest = sha256(artifact.read()).hexdigest()
                    finished = os.fstat(artifact.fileno())
                current = path.stat()
                identity = self._artifact_identity(before)
                if (digest != reference.sha256
                        or self._artifact_identity(opened) != self._artifact_identity(finished)
                        or identity != self._artifact_identity(current)
                        or path.resolve() != path):
                    raise EntitlementRefusedError("artifact_mismatch")
            except EntitlementRefusedError:
                raise
            except (OSError, RuntimeError) as error:
                raise EntitlementRefusedError("artifact_mismatch") from error
            verified.append((path, identity))
        return tuple(verified)

    def _verify_completion(self, slot: SlotRecord, completion: Completion) -> None:
        holdout_required = slot.binding is not None and bool(slot.binding.registry.candidates)
        if holdout_required:
            record = completion.holdout
            if (slot.acknowledgement is None or record is None
                    or record.allocation != slot.allocation or record.binding != slot.binding
                    or record.state not in (ScopeState.TERMINAL_OK, ScopeState.TERMINAL_FAIL)
                    or record.result is None):
                raise EntitlementRefusedError("committed_holdout_required")
            if (record.result.scope_id != slot.binding.scope_id
                    or record.result.plan_sha256 != slot.binding.plan.plan_sha256
                    or record.result.registry_sha256 != slot.binding.registry.registry_sha256):
                raise EntitlementRefusedError("result_binding_mismatch")
            specific = ScientificOutcome(record.result.scientific_outcome)
            if completion.scientific_outcome not in (specific, ScientificOutcome.ANALYSIS_ERROR):
                raise EntitlementRefusedError("specific_outcome_required")
        else:
            if completion.holdout is not None:
                raise EntitlementRefusedError("unexpected_holdout")
            allowed = {ScientificOutcome.HALTED_SAFE, ScientificOutcome.ANALYSIS_ERROR}
            if slot.binding is not None and not slot.binding.registry.candidates:
                allowed.add(ScientificOutcome.NO_CANDIDATES)
            if slot.binding is None:
                allowed.add(ScientificOutcome.COMPLETED_NO_CLAIM)
            if completion.scientific_outcome not in allowed:
                raise EntitlementRefusedError("scientific_proof_required")
        if (completion.scientific_outcome is ScientificOutcome.ANALYSIS_ERROR
                and completion.state is not SlotState.TERMINAL_FAIL):
            raise EntitlementRefusedError("analysis_error_requires_failure")

    def complete(self, allocation: Allocation, completion: Completion) -> SlotRecord:
        completion = Completion.model_validate(completion)
        with self.connection() as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if completion.expected_version != slot.version:
                raise EntitlementConflictError("stale_version")
            self._verify_completion(slot, completion)
        artifacts = self._verify_artifacts(completion)
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            if completion.expected_version != slot.version:
                raise EntitlementConflictError("stale_version")
            self._verify_completion(slot, completion)
            root = self.config.artifact_root.resolve()
            for reference, (verified_path, identity) in zip(
                    completion.artifacts, artifacts, strict=True):
                try:
                    path = (root / reference.path).resolve()
                    current = path.stat()
                except (OSError, RuntimeError) as error:
                    raise EntitlementRefusedError("artifact_mismatch") from error
                if (not path.is_relative_to(root) or path != verified_path
                        or not stat.S_ISREG(current.st_mode)
                        or self._artifact_identity(current) != identity):
                    raise EntitlementRefusedError("artifact_mismatch")
            self._cas(connection.execute("UPDATE slots SET state=?,scientific_outcome=?,"
                "completion_json=?,version=version+1 WHERE slot_id=? AND version=?", (
                completion.state.value, completion.scientific_outcome.value,
                completion.model_dump_json(), self._key(allocation), completion.expected_version)))
        return SlotRecord.model_validate(slot.model_dump() | {"state": completion.state,
            "scientific_outcome": completion.scientific_outcome, "completion": completion,
            "version": slot.version + 1})

    def interrupt(self, allocation: Allocation, interruption: Interruption) -> SlotRecord:
        interruption = Interruption.model_validate(interruption)
        with self.connection(write=True) as connection:
            slot = self._read(connection, allocation)
            self._active(slot)
            self._cas(connection.execute("UPDATE slots SET state='indeterminate',"
                "interruption_reason=?,version=version+1 WHERE slot_id=? AND version=?", (
                interruption.reason, self._key(allocation), interruption.expected_version)))
        return SlotRecord.model_validate(slot.model_dump() | {"state": SlotState.INDETERMINATE,
            "interruption_reason": interruption.reason, "version": slot.version + 1})


@dataclass(frozen=True, slots=True)
class EntitlementRuntime:
    store: EntitlementStore
    allocation: Allocation
    client: HoldoutClient

    def prepare_plan(self, plan: ResearchPlan) -> ResearchPlan:
        return self.store.prepare_plan(self.allocation, plan)

    def retrieve_binding(self) -> ScopeRecord:
        """Retrieve the identical LOCK intent without retrying computation or deciding recovery."""
        slot = self.store.read(self.allocation)
        self.store._active(slot)
        if slot.binding is None or not slot.binding.registry.candidates:
            raise EntitlementRefusedError("binding_required")
        record = self.client.read_scope(slot.binding.scope_id)
        if record.binding != slot.binding or record.allocation != self.allocation:
            raise EntitlementRefusedError("acknowledgement_mismatch")
        if slot.acknowledgement is None:
            self.store.acknowledge(self.allocation, record)
        elif record.state is ScopeState.INDETERMINATE:
            raise EntitlementRefusedError("indeterminate")
        return record

    def lock(self, plan: ResearchPlan, registry: CandidateRegistry) -> ScopeRecord | None:
        slot = self.store.read(self.allocation)
        if slot.envelope is None:
            raise EntitlementRefusedError("plan_required")
        binding = BindingRequest(plan=plan, envelope=slot.envelope, registry=registry)
        self.store.freeze(self.allocation, binding)
        if not registry.candidates:
            return None
        try:
            record = self.client.bind(binding)
        except HoldoutTransportError:
            return self.retrieve_binding()
        self.store.acknowledge(self.allocation, record)
        return record
