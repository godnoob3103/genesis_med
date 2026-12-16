import multiprocessing
from dataclasses import dataclass
from pathlib import Path

from corpus import fresh_corpus
from runtime import component

from genesis_med.evidence import RunSnapshot
from genesis_med.orchestrator import PhaseAction
from genesis_med.schemas import Phase, WorkflowStatus


@dataclass(frozen=True, slots=True)
class CrashingTool:
    def __call__(self, snapshot: RunSnapshot) -> PhaseAction:
        raise TimeoutError("task23 injected tool deadline")


def test_14_tool_timeout_surfaces_failure_without_fabricated_result(tmp_path: Path) -> None:
    c = component(tmp_path / "failure", fresh_corpus(tmp_path / "corpus"),
                  "http://127.0.0.1:1")
    c.graph.handlers = dict.fromkeys(Phase, CrashingTool())
    children = {child.pid for child in multiprocessing.active_children()}
    c.execute()
    snapshot = c.snapshot()
    assert (snapshot.state.status, snapshot.state.phase, snapshot.state.reason) == (
        WorkflowStatus.FAILED, Phase.AUTHORIZE, "handler-exception:TimeoutError")
    assert snapshot.tools == () and snapshot.claims == () and snapshot.release is None
    assert snapshot.events[-1].state == snapshot.state
    assert c.graph.read_status(c.spec.run_id).completed_phases == ()
    assert {child.pid for child in multiprocessing.active_children()} == children
