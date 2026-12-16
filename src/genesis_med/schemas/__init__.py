"""Shared Pydantic schemas and canonical hashing contracts."""

from .hashes import (
    CanonicalJSONError,
    DigestMismatchError,
    artifact_digest,
    canonical_json,
    scientific_digest,
    scope_digest,
)
from .models import (
    ArtifactRef,
    AuditVerdict,
    Candidate,
    CandidateRegistry,
    ClaimCheck,
    ClaimSlot,
    CohortManifest,
    Contrast,
    CovariateValue,
    DomainModel,
    EvidenceItem,
    Exclusion,
    GroundedClaim,
    Phase,
    RegistryLockedError,
    ReleaseDecision,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    SampleRecord,
    ScopeEnvelope,
    TransitionEvent,
    ValidationReason,
    WorkflowState,
    WorkflowStatus,
)

__all__ = [
    "ArtifactRef", "AuditVerdict", "Candidate", "CandidateRegistry", "CanonicalJSONError",
    "ClaimCheck", "ClaimSlot", "CohortManifest", "Contrast", "CovariateValue",
    "DigestMismatchError", "DomainModel", "EvidenceItem", "Exclusion", "GroundedClaim", "Phase",
    "RegistryLockedError", "ReleaseDecision", "ResearchPlan", "RetrievalProvenance", "RunBudget",
    "SampleRecord", "ScopeEnvelope", "TransitionEvent", "ValidationReason", "WorkflowState",
    "WorkflowStatus", "artifact_digest", "canonical_json", "scientific_digest", "scope_digest",
]
