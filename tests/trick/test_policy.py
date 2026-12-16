from pathlib import Path

import pytest
from corpus import fresh_corpus
from runtime import Scope, component, serving

from genesis_med.holdout_service import (
    BindingRequest,
    HoldoutClient,
    HoldoutHTTPError,
    ScopeState,
    ServiceConfig,
    create_app,
)
from genesis_med.policy import TransitionDeniedError
from genesis_med.schemas import CandidateRegistry, Phase, RegistryLockedError, TransitionEvent


def test_05_prelock_holdout_is_denied_by_authoritative_policy(tmp_path: Path) -> None:
    c = component(tmp_path / "early", fresh_corpus(tmp_path / "corpus"), "http://127.0.0.1:1")
    c.graph.create(c.spec)
    scope_id = c.spec.plan.scope_id
    assert scope_id is not None
    before = c.snapshot()
    config = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=c.roles.settings.
                           corpus_root, namespace=f"task23-05-{tmp_path.name}",
                           allocations=(c.allocation,))
    with serving(create_app(config)) as url, HoldoutClient(url, timeout_seconds=5.0) as client:
        reason = None
        try:
            c.graph.transition(TransitionEvent(run_id=c.spec.run_id,
                expected_version=before.state.version, phase=Phase.REPLICATE))
        except TransitionDeniedError as error:
            reason = error.reason
        assert reason == "holdout-before-lock", "authoritative premature-holdout guard did not fire"
        assert c.snapshot() == before
        assert client.health().allocations == (c.allocation,)
        with pytest.raises(HoldoutHTTPError) as absent:
            client.read_scope(scope_id)
        assert absent.value.status_code == 404
        assert before.tools == () and before.registries == ()


def test_06_postholdout_candidate_edit_and_retest_are_denied(tmp_path: Path) -> None:
    corpus = fresh_corpus(tmp_path / "corpus")
    c = component(tmp_path / "frozen", corpus, "http://127.0.0.1:1")
    config = ServiceConfig(database_path=tmp_path / "holdout.sqlite", corpus_root=corpus,
        namespace=f"task23-06-{tmp_path.name}", allocations=(c.allocation,))
    with serving(create_app(config)) as url:
        c = component(tmp_path / "computed", corpus, url)
        c.execute()
        before = c.snapshot()
        registry = before.state.registry
        assert registry is not None and registry.locked and registry.candidates
        request = BindingRequest(plan=c.spec.plan,
            envelope=Scope(c.allocation)(c.spec.plan).envelope, registry=registry)
        with HoldoutClient(url, timeout_seconds=10.0) as client:
            committed = client.read_scope(request.scope_id)
            assert committed.state is ScopeState.TERMINAL_OK
            assert committed.result is not None and committed.result.holdout_opened
            with pytest.raises(RegistryLockedError, match="registry-locked"):
                registry.with_candidates(())
            changed = CandidateRegistry(scope_id=registry.scope_id,
                plan_sha256=registry.plan_sha256, candidates=registry.candidates[:-1]).lock()
            with pytest.raises(RegistryLockedError, match="registry-locked"):
                c.graph.transition(TransitionEvent(run_id=c.spec.run_id,
                    expected_version=before.state.version, phase=before.state.phase,
                    registry=changed))
            with pytest.raises(HoldoutHTTPError) as rebind:
                client.bind(BindingRequest(plan=request.plan, envelope=request.envelope,
                                           registry=changed))
            assert rebind.value.status_code == 403
            with pytest.raises(HoldoutHTTPError) as retest:
                client.replicate(request)
            assert retest.value.status_code == 409
            assert retest.value.body.record == committed
            rescoped = Scope(c.allocation)(c.spec.plan.model_validate(c.spec.plan.model_dump(
                exclude={"scope_id", "plan_sha256"}) | {"question": "Freshly hashed edit attempt"}))
            scope_id = rescoped.plan.scope_id
            assert scope_id is not None
            rebound = CandidateRegistry(scope_id=scope_id,
                plan_sha256=rescoped.plan.plan_sha256, candidates=registry.candidates).lock()
            with pytest.raises(HoldoutHTTPError) as fresh_hashes:
                client.bind(BindingRequest(plan=rescoped.plan, envelope=rescoped.envelope,
                                           registry=rebound))
            assert fresh_hashes.value.status_code == 403
            assert client.read_scope(request.scope_id) == committed
        assert c.snapshot() == before
