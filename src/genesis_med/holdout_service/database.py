import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from .models import ErrorBody, HoldoutError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS configuration (body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS allocations (
    task_id TEXT NOT NULL, snapshot_sha TEXT NOT NULL, arm TEXT NOT NULL,
    seed INTEGER NOT NULL CHECK(seed BETWEEN 0 AND 4294967295),
    seed_index INTEGER NOT NULL CHECK(seed_index BETWEEN 0 AND 2),
    PRIMARY KEY(task_id, snapshot_sha, arm, seed),
    UNIQUE(task_id, snapshot_sha, arm, seed_index)
);
CREATE TABLE IF NOT EXISTS scopes (
    scope_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, snapshot_sha TEXT NOT NULL,
    arm TEXT NOT NULL, seed INTEGER NOT NULL, binding_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN
        ('reserved','running','terminal_ok','terminal_fail','indeterminate')),
    result_json TEXT, interruption_reason TEXT,
    UNIQUE(task_id, snapshot_sha, arm, seed),
    FOREIGN KEY(task_id, snapshot_sha, arm, seed)
        REFERENCES allocations(task_id, snapshot_sha, arm, seed),
    CHECK((state IN ('terminal_ok','terminal_fail')) = (result_json IS NOT NULL)),
    CHECK((state = 'indeterminate') = (interruption_reason IS NOT NULL))
);
CREATE TRIGGER IF NOT EXISTS immutable_binding
BEFORE UPDATE OF scope_id, task_id, snapshot_sha, arm, seed, binding_json ON scopes
BEGIN SELECT RAISE(ABORT, 'immutable-binding'); END;
CREATE TRIGGER IF NOT EXISTS immutable_scope_delete BEFORE DELETE ON scopes
BEGIN SELECT RAISE(ABORT, 'immutable-scope'); END;
CREATE TRIGGER IF NOT EXISTS scope_transition BEFORE UPDATE ON scopes
WHEN NOT (
    OLD.state = 'reserved' AND NEW.state IN ('running','indeterminate') OR
    OLD.state = 'running' AND NEW.state IN ('terminal_ok','terminal_fail','indeterminate'))
BEGIN SELECT RAISE(ABORT, 'invalid-transition'); END;
CREATE TRIGGER IF NOT EXISTS immutable_allocation_update BEFORE UPDATE ON allocations
BEGIN SELECT RAISE(ABORT, 'immutable-allocation'); END;
CREATE TRIGGER IF NOT EXISTS immutable_allocation_delete BEFORE DELETE ON allocations
BEGIN SELECT RAISE(ABORT, 'immutable-allocation'); END;
CREATE TRIGGER IF NOT EXISTS immutable_configuration_update BEFORE UPDATE ON configuration
BEGIN SELECT RAISE(ABORT, 'immutable-configuration'); END;
CREATE TRIGGER IF NOT EXISTS immutable_configuration_delete BEFORE DELETE ON configuration
BEGIN SELECT RAISE(ABORT, 'immutable-configuration'); END;
"""


@contextmanager
def exclusive_service(database: Path) -> Iterator[None]:
    """Exclude a second service owner before recovering abandoned reservations."""
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_suffix(database.suffix + ".lease").open("a+b") as lease:
        if lease.tell() == 0:
            lease.write(b"\0")
            lease.flush()
        lease.seek(0)
        try:
            if sys.platform == "win32":
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise HoldoutError(503, ErrorBody(code="service_already_active")) from error
        try:
            yield
        finally:
            lease.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(lease.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lease.fileno(), fcntl.LOCK_UN)


def row_record_query() -> str:
    return """SELECT scopes.*, allocations.seed_index FROM scopes JOIN allocations
        USING(task_id, snapshot_sha, arm, seed)"""


def initialize(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)
