from dataclasses import dataclass
from math import isclose
from typing import assert_never

from pydantic import ValidationError

from genesis_med.evidence import EvidenceError, RunSnapshot, ToolOutput
from genesis_med.schemas import (
    ClaimCheck,
    EvidenceItem,
    GroundedClaim,
    Phase,
    ReleaseDecision,
    ValidationReason,
    WorkflowStatus,
)

from .policy import Policy, load_output, public_bytes


@dataclass(frozen=True, slots=True)
class Grounding:
    evidence: EvidenceItem
    output: ToolOutput


class Validator:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy

    def check(self, claim: GroundedClaim, links: tuple[Grounding, ...]) -> ClaimCheck:
        claim = GroundedClaim.model_validate(claim)
        template = next((t for t in self.policy.templates if t.template_id == claim.template_id),
                        None)
        reasons: list[ValidationReason] = []
        if template is None:
            reasons.append(ValidationReason(code="unknown-template",
                                            message="Fixed template required"))
        elif (len(claim.slots) != len(template.slots) or
              {s.name for s in claim.slots} != {s.name for s in template.slots}):
            reasons.append(ValidationReason(code="slot-shape",
                                            message="Exact unique slots required"))
        else:
            by_id = {link.evidence.evidence_id: link for link in links}
            for rule in template.slots:
                slot = next(s for s in claim.slots if s.name == rule.name)
                link = by_id.get(slot.evidence_id)
                if link is None or not link.evidence.verified or link.evidence.flags:
                    reasons.append(ValidationReason(code="evidence-unverified",
                                                     message="Verified tool evidence required"))
                    continue
                values = {v.field: v.value for v in link.output.values}
                if slot.artifact_field != rule.field:
                    reasons.append(ValidationReason(
                        code="slot-field", message="Fixed field required",
                        artifact_field=slot.artifact_field,
                        expected=rule.field, observed=slot.artifact_field))
                    continue
                match rule.kind:
                    case "number":
                        expected = values.get(rule.field)
                        matches = (isinstance(expected, float) and isinstance(slot.value, float)
                                   and isclose(slot.value, expected, abs_tol=0.0,
                                               rel_tol=self.policy.relative_tolerance))
                        if not matches:
                            reasons.append(ValidationReason(code="field-mismatch",
                                message="Numeric slot differs from computed artifact",
                                artifact_field=rule.field, expected=expected, observed=slot.value))
                    case "gene":
                        if (slot.value != values.get(rule.field) or
                                slot.value not in link.output.genes
                                or claim.gene_ids != (slot.value,)):
                            reasons.append(ValidationReason(code="gene-missing",
                                                             message="Gene must exist in artifact"))
                    case "citation":
                        if (slot.value != link.evidence.provenance.identifier or
                                link.evidence.provenance not in link.output.citations):
                            reasons.append(ValidationReason(code="citation-provenance",
                                                             message="Retrieved citation required"))
                    case unreachable:
                        assert_never(unreachable)
            if len({slot.evidence_id for slot in claim.slots}) != 1:
                reasons.append(ValidationReason(code="mixed-artifacts",
                                                message="One row per claim"))
        return ClaimCheck(claim_id=claim.claim_id, accepted=not reasons,
                          evidence_ids=tuple(sorted({s.evidence_id for s in claim.slots})),
                          reasons=tuple(reasons))

    def render(self, claim: GroundedClaim, links: tuple[Grounding, ...]) -> str:
        if not self.check(claim, links).accepted:
            raise EvidenceError("claim-rejected", claim.claim_id)
        template = next(t for t in self.policy.templates if t.template_id == claim.template_id)
        return template.text.format_map({slot.name: slot.value for slot in claim.slots})

    def evaluate(self, snapshot: RunSnapshot) -> ReleaseDecision:
        reasons = list(self.policy.check_request(
            snapshot.run.request + "\n" + snapshot.run.plan.question))
        for ref in snapshot.run.manifests:
            try:
                public_bytes(snapshot.run.workspace, ref)
            except EvidenceError as error:
                reasons.append(ValidationReason(code="artifact-integrity", message=str(error)))
        if (snapshot.state.phase is not Phase.REPORT or snapshot.state.status not in
                (WorkflowStatus.ACTIVE, WorkflowStatus.COMPLETED)):
            reasons.append(ValidationReason(code="report-required",
                                            message="Release requires REPORT"))
        if not snapshot.claims:
            reasons.append(ValidationReason(code="no-claims",
                                            message="No grounded scientific claim"))
        if (sum(t.input_tokens + t.output_tokens for t in snapshot.tools) >
                snapshot.run.budget.max_tokens or
                len(snapshot.tools) > snapshot.run.budget.max_tool_calls):
            reasons.append(ValidationReason(code="budget-exceeded",
                                            message="Recorded usage exceeds budget"))
        links: list[Grounding] = []
        for tool in snapshot.tools:
            try:
                output = load_output(snapshot.run.workspace, tool)
            except (EvidenceError, ValidationError) as error:
                reasons.append(ValidationReason(code="artifact-integrity", message=str(error)))
                continue
            for evidence in (e for e in snapshot.evidence if e.tool_run_id == tool.tool_run_id):
                provenance = evidence.provenance
                match provenance.source:
                    case "tool" | "synthetic":
                        valid = (provenance.identifier == tool.tool_name and
                                 provenance.resource_sha256 == tool.output.sha256)
                    case "pubmed" | "doi" | "geo":
                        valid = provenance in output.citations
                    case unreachable:
                        assert_never(unreachable)
                if valid and tool.exit_code == 0 and tool.status == "success":
                    links.append(Grounding(evidence=evidence, output=output))
                else:
                    reasons.append(ValidationReason(
                        code="provenance-mismatch",
                        message=f"Evidence {evidence.evidence_id} is unbound"))
        checks = tuple(self.check(claim, tuple(links)) for claim in snapshot.claims)
        if any(not check.accepted for check in checks):
            reasons.append(ValidationReason(code="claim-rejected", message="Grounding failed"))
        frozen = ({c.gene_id for c in snapshot.state.registry.candidates}
                  if snapshot.state.registry else set())
        if any(gene not in frozen for claim in snapshot.claims for gene in claim.gene_ids):
            reasons.append(ValidationReason(code="registry-gene-missing",
                                            message="Gene not frozen at LOCK"))
        return ReleaseDecision(run_id=snapshot.run.run_id, allowed=not reasons,
                               checks=checks, reasons=tuple(reasons))
