import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Literal, Self, assert_never

from pydantic import Field, model_validator

from genesis_med.evidence import EvidenceError, RetrievedMetadata, ToolOutput, ToolRun
from genesis_med.schemas import ArtifactRef, DomainModel, ValidationReason
from genesis_med.schemas.models import Identifier


class PolicyRule(DomainModel):
    code: Literal["diagnosis", "medication", "ehr", "pii"]
    patterns: Annotated[tuple[Identifier, ...], Field(min_length=1)]


class SlotRule(DomainModel):
    name: Identifier
    field: Identifier
    kind: Literal["number", "gene", "citation"]


class ClaimTemplate(DomainModel):
    template_id: Literal["gene_statistic.v1", "gene_effect.v1", "citation.v1"]
    slots: Annotated[tuple[SlotRule, ...], Field(min_length=1)]
    text: Identifier

    @model_validator(mode="after")
    def fixed(self) -> Self:
        shape: tuple[tuple[str, str, str], ...]
        match self.template_id:
            case "gene_statistic.v1":
                shape = (("gene", "gene_id", "gene"), ("p_value", "p_value", "number"))
                text = "Gene {gene}: p={p_value:.12g}."
            case "gene_effect.v1":
                shape = (("gene", "gene_id", "gene"), ("log2fc", "log2fc", "number"),
                         ("q_value", "q_value", "number"))
                text = "Gene {gene}: logFC={log2fc:.12g}, q={q_value:.12g}."
            case "citation.v1":
                shape = (("citation", "citation.identifier", "citation"),)
                text = "Retrieved citation: {citation}."
            case unreachable:
                assert_never(unreachable)
        if (tuple((slot.name, slot.field, slot.kind) for slot in self.slots) != shape or
                self.text != text):
            raise EvidenceError("fixed-template", self.template_id)
        return self


class Policy(DomainModel):
    version: Literal["task6.policy.v1"]
    relative_tolerance: Annotated[float, Field(ge=1e-9, le=1e-9)]
    rules: Annotated[tuple[PolicyRule, ...], Field(min_length=4, max_length=4)]
    templates: Annotated[tuple[ClaimTemplate, ...], Field(min_length=3, max_length=3)]

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.model_validate_json(path.read_bytes())

    @model_validator(mode="after")
    def complete(self) -> Self:
        if {r.code for r in self.rules} != {"diagnosis", "medication", "ehr", "pii"}:
            raise EvidenceError("policy-rule-set")
        if len({t.template_id for t in self.templates}) != len(self.templates):
            raise EvidenceError("policy-template-set")
        for rule in self.rules:
            for pattern in rule.patterns:
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise EvidenceError("policy-regex", rule.code) from error
        return self

    def check_request(self, text: str) -> tuple[ValidationReason, ...]:
        normalized = "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                             if unicodedata.category(c) != "Cf")
        return tuple(ValidationReason(code=r.code, message="Request prohibited by research policy")
                     for r in self.rules if any(re.search(p, normalized) for p in r.patterns))


def public_path(workspace: Path, name: str) -> Path:
    relative, root = Path(name), workspace.resolve()
    blocked = {"oracle", "holdout", "holdout_locked", "raw", "secrets", ".git", "__pycache__"}
    path = (root / relative).resolve()
    if (relative.is_absolute() or ".." in relative.parts or ":" in name or
            not path.is_relative_to(root)):
        raise EvidenceError("protected-artifact", name)
    if (any(part.casefold() in blocked or part.casefold().startswith(".env")
            for part in (*relative.parts, *path.relative_to(root).parts)) or
            path.suffix.casefold() in {".pem", ".key"}):
        raise EvidenceError("protected-artifact", name)
    return path


def public_bytes(workspace: Path, ref: ArtifactRef) -> bytes:
    path = public_path(workspace, ref.path)
    try:
        if path.stat().st_size > 16 * 1024 * 1024:
            raise EvidenceError("artifact-size", ref.path)
        data = path.read_bytes()
    except OSError as error:
        raise EvidenceError("artifact-unavailable", ref.path) from error
    if hashlib.sha256(data).hexdigest() != ref.sha256:
        raise EvidenceError("artifact-integrity", ref.path)
    return public_content(data)


def public_content(data: bytes) -> bytes:
    if re.search(rb"(?i)(?:api[_-]?key|password|secret|authorization|access[_-]?token)"
                 rb"['\"]?\s*[=:]\s*['\"]?(?:bearer\s+)?[a-z0-9_+/=-]{16,}|"
                 rb"sk-[a-zA-Z0-9]{20,}|\b\d{3}-\d{2}-\d{4}\b|"
                 rb"\bpatient[ _]name\b|\bdate[ _]of[ _]birth\b|"
                 rb"['\"](?:generation_seed|oracle_labels?|oracle_truth|true_effects|"
                 rb"raw_expression|expression_matrix)['\"]\s*:|"
                 rb"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", data):
        raise EvidenceError("protected-content")
    return data


def load_output(workspace: Path, tool: ToolRun) -> ToolOutput:
    output = ToolOutput.model_validate_json(public_bytes(workspace, tool.output))
    public_bytes(workspace, tool.code)
    public_bytes(workspace, tool.log)
    resources = {ref.sha256: RetrievedMetadata.model_validate_json(public_bytes(workspace, ref))
                 for ref in tool.resources}
    formats = {"pubmed": r"[1-9][0-9]{0,8}", "doi": r"10\.[0-9]{4,9}/\S+",
               "geo": r"GSE[1-9][0-9]*"}
    for provenance in output.citations:
        record = resources.get(provenance.resource_sha256 or "")
        if (record is None or record.source != provenance.source or
                record.identifier != provenance.identifier or
                not re.fullmatch(formats[record.source], record.identifier)):
            raise EvidenceError("citation-provenance", provenance.identifier)
    return output
