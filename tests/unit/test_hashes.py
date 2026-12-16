import hashlib
import json
from collections.abc import Callable, Mapping

import pytest
from pydantic import ValidationError

from genesis_med.schemas import (
    CanonicalJSONError,
    Contrast,
    ResearchPlan,
    ScopeEnvelope,
    artifact_digest,
    canonical_json,
    scientific_digest,
    scope_digest,
)


def plan() -> ResearchPlan:
    return ResearchPlan(question="Does asthma alter IL13?", contrast=Contrast(case="asthma",
                        control="control"), covariates=("age",), gene_set_version="curated.v1")


def test_canonical_json_matches_independent_utf8_vector() -> None:
    payload = {"z": [True, None, 1.25], "a": "caf\u00e9"}
    expected = '{"a":"caf\u00e9","z":[true,null,1.25]}'.encode()
    assert canonical_json(payload) == expected
    assert canonical_json(dict(reversed(tuple(payload.items())))) == expected
    assert artifact_digest(payload, "sha256") == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("payload", [float("nan"), {"nested": [float("inf")]},
                                     {"x": -float("inf")}, {1: "bad-key"}, {"x": object()},
                                     "\ud800"])
def test_canonical_json_rejects_non_json_values(payload: object) -> None:
    with pytest.raises(CanonicalJSONError):
        canonical_json(payload)


def test_scientific_digest_has_exact_independently_encoded_fields() -> None:
    research = plan()
    content = {"question": "Does asthma alter IL13?",
               "contrast": {"case": "asthma", "control": "control"}, "covariates": ["age"],
               "method_version": "smyth2004-nonrobust-moment", "q_threshold": 0.05,
               "effect_threshold": 0.5, "gene_set_version": "curated.v1"}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    expected = hashlib.sha256(encoded).hexdigest()
    assert research.plan_sha256 == expected
    payload = research.model_dump(mode="json") | {"scope_id": "a" * 64, "task_id": "other",
              "snapshot_sha": "b" * 64, "arm": "D", "seed": 99, "registry_sha256": "c" * 64}
    assert scientific_digest(payload) == expected


@pytest.mark.parametrize(("field", "value"), [
    ("question", "A different question"), ("contrast", {"case": "treated", "control": "control"}),
    ("covariates", ["sex"]), ("method_version", "stat.v2"), ("q_threshold", 0.01),
    ("effect_threshold", 0.75), ("gene_set_version", "curated.v2"),
])
def test_each_scientific_input_changes_digest_and_rejects_stale_hash(
    field: str, value: object,
) -> None:
    research = plan()
    payload = research.model_dump(mode="json") | {field: value}
    assert scientific_digest(payload) != research.plan_sha256
    with pytest.raises(ValidationError, match="digest-mismatch"):
        ResearchPlan.model_validate_json(json.dumps(payload))


def test_digest_scope_filled_plan_roundtrip_is_acyclic() -> None:
    research = plan()
    assert research.scope_id is None
    envelope = ScopeEnvelope(task_id="dev-example", snapshot_sha="b" * 64, arm="C", seed=17,
                             plan_sha256=research.plan_sha256)
    content = envelope.model_dump(mode="json")
    expected = hashlib.sha256(json.dumps(content, sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()
    scope = scope_digest(content | {"scope_id": "c" * 64, "registry_sha256": "d" * 64})
    assert scope == expected
    filled = ResearchPlan.model_validate_json(json.dumps(
        research.model_dump(mode="json") | {"scope_id": scope}))
    assert filled.scope_id == scope
    assert filled.plan_sha256 == research.plan_sha256
    assert ResearchPlan.model_validate_json(filled.model_dump_json()) == filled


@pytest.mark.parametrize(("field", "value"), [("task_id", "other"), ("snapshot_sha", "e" * 64),
                                             ("arm", "D"), ("seed", 18),
                                             ("plan_sha256", "f" * 64)])
def test_each_scope_envelope_input_changes_scope(field: str, value: object) -> None:
    content = ScopeEnvelope(task_id="dev-example", snapshot_sha="b" * 64, arm="C", seed=17,
                            plan_sha256=plan().plan_sha256).model_dump(mode="json")
    assert scope_digest(content | {field: value}) != scope_digest(content)


def test_artifact_digest_excludes_only_its_own_digest() -> None:
    payload = {"content": {"gene_id": "IL13"}, "registry_sha256": "a" * 64,
               "plan_sha256": "b" * 64}
    baseline = artifact_digest(payload, "registry_sha256")
    assert artifact_digest(payload | {"registry_sha256": "c" * 64}, "registry_sha256") == baseline
    assert artifact_digest(payload | {"plan_sha256": "d" * 64}, "registry_sha256") != baseline


@pytest.mark.parametrize("digest", [scientific_digest, scope_digest])
def test_incomplete_digest_inputs_fail_with_typed_error(
    digest: Callable[[Mapping[str, object]], str],
) -> None:
    with pytest.raises(CanonicalJSONError, match="missing-digest-field"):
        digest({"question": "incomplete", "task_id": "incomplete"})
