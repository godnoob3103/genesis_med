# SIZE_OK: Task 17 owns exactly two modules; this is the single nine-phase integration owner.
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Protocol, assert_never

import numpy as np
from pydantic import ValidationError

from genesis_med.data_audit.geo import (
    GeoError,
    batch_phenotype_table,
    perfect_batch_separation,
    quantile_normalize,
)
from genesis_med.data_audit.synthetic import CohortData, load_discovery, load_snapshot
from genesis_med.evidence import (
    ArtifactValue,
    EvidenceError,
    RetrievedMetadata,
    RunSnapshot,
    ToolOutput,
    ToolRun,
)
from genesis_med.holdout_service import BindingRequest, HoldoutClient, ScopeRecord, ScopeState
from genesis_med.holdout_service.client import HoldoutProtocolError, HoldoutTransportError
from genesis_med.holdout_service.corpus import covariate
from genesis_med.holdout_service.models import HoldoutError, empty_result
from genesis_med.llm import ScriptedProvider, ScriptedTurn
from genesis_med.llm.provider import (
    LLMBudgetError,
    LLMError,
    LLMMessage,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    MessageRole,
    TokenUsage,
    ToolCall,
    UsageProvenance,
)
from genesis_med.policy import apply_transition
from genesis_med.schemas import (
    ArtifactRef,
    AuditVerdict,
    ClaimSlot,
    DomainModel,
    EvidenceItem,
    GroundedClaim,
    Phase,
    ResearchPlan,
    RetrievalProvenance,
    RunBudget,
    TransitionEvent,
    WorkflowStatus,
    scope_digest,
)
from genesis_med.stat_engine import (
    CovariateColumn,
    DEConfig,
    DEResult,
    Smyth2004Runner,
    StatisticalInputError,
)
from genesis_med.stat_engine.bootstrap import BootstrapConfig, cluster_bootstrap
from genesis_med.stat_engine.gsea import GSEAConfig, run_gsea
from genesis_med.stat_engine.registry import build_registry
from genesis_med.stat_engine.score import (
    Completeness,
    ScoreEvidence,
    load_score_rules,
    score_candidates,
)
from genesis_med.tools import ARCHIVIST_TOOLS, Archivist, Broker, BrokerError
from genesis_med.validator import Grounding, Policy, Validator
from genesis_med.validator.policy import load_output, public_bytes, public_path

from .prompts import (
    ROLE_INSTRUCTIONS,
    AdmissionReport,
    ArchivistOutput,
    BiologistOutput,
    BudgetBinding,
    BudgetConsumption,
    ChallengeReport,
    ComputedArtifact,
    ExperimenterOutput,
    HypothesisOutput,
    NemesisOutput,
    PhaseObservation,
    PlanScope,
    RoleConsumption,
    RoleEnvelope,
    RoleHalt,
    RoleOutput,
    RoleReply,
    RoleTurn,
    ScientificRole,
    SensitivityResult,
    UsageAttempt,
    UsageTotals,
    role_schema_hint,
    system_prompt,
)
from .states import PhaseAction, PhaseCompleted, PhaseHandler, PhaseStopped


class RoleError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PlanCallback(Protocol):
    def __call__(self, plan: ResearchPlan) -> PlanScope: ...


class LockCallback(Protocol):
    def __call__(self, request: BindingRequest) -> ScopeRecord: ...


class UsageCallback(Protocol):
    def __call__(self, event_id: str, attempt: UsageAttempt, usage: TokenUsage) -> None: ...


@dataclass(frozen=True, slots=True)
class PhaseCallbacks:
    plan: PlanCallback
    lock: LockCallback
    usage: UsageCallback | None = None


@dataclass(frozen=True, slots=True)
class RoleSettings:
    run_id: str
    namespace: str
    workspace: Path
    corpus_root: Path
    task_id: str
    service_url: str
    broker: Broker
    envelopes: tuple[RoleEnvelope, ...]
    critic_enabled: bool = True
    single_agent: bool = False


def scripted_turns(plan: ResearchPlan, cohort: CohortData) -> dict[str, tuple[ScriptedTurn, ...]]:
    outputs: tuple[RoleOutput, ...] = (
        ArchivistOutput(query="airway gene expression methods"),
        HypothesisOutput(hypotheses=(plan.question,), plan=plan),
        BiologistOutput(phenotype=cohort.manifest.phenotype, tissue=cohort.manifest.tissue,
            platform=cohort.manifest.platform, covariates=plan.covariates,
            gene_ids=cohort.annotation.gene_ids),
        ExperimenterOutput(), NemesisOutput(),
    )
    scripts: dict[str, tuple[ScriptedTurn, ...]] = {
        out.role: (ScriptedTurn(content=out.model_dump_json(), tool_calls=(
        (ToolCall(call_id="literature", name="pubmed_search",
                  arguments={"query": "airway gene expression methods"}),)
        if out.role == "ARCHIVIST" else ())),) for out in outputs}
    scripts["SINGLE_AGENT"] = tuple(scripts[role][0] for role in (
        "ARCHIVIST", "BIOLOGIST", "HYPOTHESIS", "EXPERIMENTER"))
    return scripts


_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


def _prompt_evidence(items: Sequence[EvidenceItem]) -> list[dict[str, object]]:
    return [
        {
            "evidence_id": item.evidence_id,
            "tool_run_id": item.tool_run_id,
            "source": item.provenance.source,
            "identifier": item.provenance.identifier,
            "flags": list(item.flags),
            "verified": item.verified,
            "excerpt": item.content[:400],
        }
        for item in items
    ]


def _parse_role_output(role: ScientificRole, response: LLMResponse) -> RoleOutput:
    raw = response.content.strip()
    if not raw and role is ScientificRole.ARCHIVIST and response.tool_calls:
        first = response.tool_calls[0]
        value = first.arguments.get("query") if first.name == "pubmed_search" else (
            first.arguments.get("accession") if first.name == "geo_metadata" else None
        )
        if isinstance(value, str) and value.strip():
            return ArchivistOutput(query=value.strip())
    match = _FENCE_RE.match(raw)
    cleaned = match.group(1).strip() if match else raw
    return RoleReply.model_validate_json('{"output":' + cleaned + "}").output


def _write(path: Path, model: DomainModel) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as destination:
        destination.write(model.model_dump_json())
        destination.flush()
        os.fsync(destination.fileno())


class ScientificRoles:
    def __init__(self, settings: RoleSettings, callbacks: PhaseCallbacks,
                 provider: LLMProvider | None = None) -> None:
        if (len(settings.envelopes) != len(ScientificRole)
                or {e.role for e in settings.envelopes} != set(ScientificRole)):
            raise RoleError("role-envelopes-required")
        self.settings, self.callbacks, self.provider = settings, callbacks, provider
        if settings.single_agent and settings.critic_enabled:
            raise RoleError("single-agent-critic-conflict")

    def handlers(self) -> Mapping[Phase, PhaseHandler]:
        return dict.fromkeys(Phase, self)

    def _root(self, snapshot: RunSnapshot) -> Path:
        run, settings = snapshot.run, self.settings
        if ((run.run_id, run.namespace, run.workspace.resolve()) !=
                (settings.run_id, settings.namespace, settings.workspace.resolve())):
            raise RoleError("role-namespace-mismatch")
        root = public_path(run.workspace, "role-records")
        root.mkdir(exist_ok=True)
        binding = BudgetBinding(run_id=run.run_id, namespace=run.namespace, plan=run.plan,
            budget=run.budget, envelopes=settings.envelopes, critic_enabled=settings.critic_enabled,
            single_agent=settings.single_agent,
            task_id=settings.task_id, snapshot_sha256=load_snapshot(settings.corpus_root,
                settings.task_id).snapshot_sha, service_url=settings.service_url,
            implementation_sha256=sha256(Path(__file__).read_bytes() +
                Path(__file__).with_name("prompts.py").read_bytes()).hexdigest())
        path = root / "budget.json"
        if not path.exists():
            _write(path, binding)
        elif BudgetBinding.model_validate_json(path.read_bytes()) != binding:
            raise RoleError("role-budget-binding-mismatch")
        return root

    def usage(self, snapshot: RunSnapshot) -> BudgetConsumption:
        root = self._root(snapshot)
        used = {role: [0, 0, 0, 0] for role in ScientificRole}
        blocked = None
        for path in sorted(root.glob("attempt-*.json")):
            attempt = UsageAttempt.model_validate_json(path.read_bytes())
            counts = used[attempt.role]
            counts[3] += 1
            if attempt.provider:
                response_path = path.with_name("response-" + path.name.removeprefix("attempt-"))
                if not response_path.exists():
                    blocked = "role-usage-indeterminate"
                    continue
                response = LLMResponse.model_validate_json(response_path.read_bytes())
                counts[0] += response.usage.input_tokens
                counts[1] += response.usage.output_tokens
                counts[2] += response.usage.tool_calls
        block_path = root / "blocked.json"
        if block_path.exists():
            blocked = RoleHalt.model_validate_json(block_path.read_bytes()).reason
        rows = tuple(RoleConsumption(role=role, usage=UsageTotals(input_tokens=c[0],
            output_tokens=c[1], provider_tool_calls=c[2], tool_calls=c[3]))
            for role, c in used.items())
        total = tuple(sum(counts[i] for counts in used.values()) for i in range(4))
        if (total[0] < sum(t.input_tokens for t in snapshot.tools)
                or total[1] < sum(t.output_tokens for t in snapshot.tools)
                or total[3] < len(snapshot.tools)):
            blocked = "role-usage-stale"
        return BudgetConsumption(roles=rows, aggregate=UsageTotals(input_tokens=total[0],
            output_tokens=total[1], provider_tool_calls=total[2], tool_calls=total[3]),
            blocked_reason=blocked)

    def _block(self, snapshot: RunSnapshot, reason: str) -> None:
        path = self._root(snapshot) / "blocked.json"
        if not path.exists():
            _write(path, RoleHalt(phase=snapshot.state.phase, reason=reason))

    def _start(self, snapshot: RunSnapshot, attempt: UsageAttempt) -> Path:
        if self.settings.single_agent:
            attempt = attempt.model_copy(update={"role": ScientificRole.EXPERIMENTER})
        usage = self.usage(snapshot)
        if usage.blocked_reason:
            raise RoleError(usage.blocked_reason)
        envelope = next(e for e in self.settings.envelopes if e.role is attempt.role)
        consumed = next(r.usage for r in usage.roles if r.role is attempt.role)
        if (usage.aggregate.tool_calls >= snapshot.run.budget.max_tool_calls
                or (not self.settings.single_agent
                    and consumed.tool_calls >= envelope.max_tool_calls)):
            self._block(snapshot, "role-budget-exhausted")
            raise RoleError("role-budget-exhausted")
        path = self._root(snapshot) / f"attempt-{usage.aggregate.tool_calls:05}.json"
        _write(path, attempt)
        if self.callbacks.usage is not None:
            self.callbacks.usage(path.stem, attempt, TokenUsage(
                input_tokens=0, output_tokens=0, tool_calls=1,
                provenance=UsageProvenance.SCRIPTED))
        return path

    def _spend(self, snapshot: RunSnapshot, role: ScientificRole, name: str) -> None:
        self._start(snapshot, UsageAttempt(role=role, phase=snapshot.state.phase, name=name))

    def invoke(self, role: ScientificRole, snapshot: RunSnapshot) -> RoleTurn:
        if role is ScientificRole.NEMESIS and snapshot.state.phase >= Phase.LOCK:
            apply_transition(snapshot.state, TransitionEvent(run_id=snapshot.run.run_id,
                expected_version=snapshot.state.version, phase=Phase.CHALLENGE))
        allowed = {ScientificRole.ARCHIVIST: Phase.RETRIEVE,
            ScientificRole.BIOLOGIST: Phase.AUDIT_DATA,
            ScientificRole.HYPOTHESIS: Phase.PLAN, ScientificRole.EXPERIMENTER: Phase.DISCOVER,
            ScientificRole.NEMESIS: Phase.CHALLENGE}
        if snapshot.state.phase is not allowed[role]:
            raise RoleError("role-phase-mismatch")
        usage = self.usage(snapshot)
        if usage.blocked_reason:
            raise RoleError(usage.blocked_reason)
        identity = ScientificRole.EXPERIMENTER if self.settings.single_agent else role
        envelope = next(e for e in self.settings.envelopes if e.role is identity)
        consumed = next(r.usage for r in usage.roles if r.role is identity)
        remaining = min(snapshot.run.budget.max_tokens - usage.aggregate.total_tokens,
                        snapshot.run.budget.max_tokens if self.settings.single_agent
                        else envelope.max_tokens - consumed.total_tokens)
        if remaining <= 0:
            self._block(snapshot, "role-budget-exhausted")
            raise RoleError("role-budget-exhausted")
        cohort = load_discovery(self.settings.corpus_root, self.settings.task_id)
        provider = self.provider if self.provider is not None else ScriptedProvider(
            scripted_turns(snapshot.run.plan, cohort))
        root = self._root(snapshot)
        step = sum(UsageAttempt.model_validate_json(p.read_bytes()).role is identity
                   for p in root.glob("attempt-*.json")
                   if UsageAttempt.model_validate_json(p.read_bytes()).provider)
        context = json.dumps({"namespace": snapshot.run.namespace,
            "phase": snapshot.state.phase.name, "output_contract": ROLE_INSTRUCTIONS[role],
            "output_schema": role_schema_hint(role),
            "plan": snapshot.run.plan.model_dump(mode="json"),
            **({"manifest": cohort.manifest.model_dump(mode="json"),
                "annotation": cohort.annotation.model_dump(mode="json")}
                if not self.settings.single_agent or step == 0 else {}),
            "evidence": _prompt_evidence(snapshot.evidence),
            "registry": (snapshot.state.registry.model_dump(mode="json")
                         if snapshot.state.registry else None)}, ensure_ascii=True)
        messages: tuple[LLMMessage, ...] = (LLMMessage(
            role=MessageRole.SYSTEM, content=system_prompt(
            role, single_agent=self.settings.single_agent)),)
        if self.settings.single_agent and step:
            previous_path = sorted(root.glob("request-*.json"))[-1]
            previous = LLMRequest.model_validate_json(previous_path.read_bytes())
            previous_response = LLMResponse.model_validate_json(previous_path.with_name(
                "response-" + previous_path.name.removeprefix("request-")).read_bytes())
            assistant_text = previous_response.content or (
                json.dumps({"role": "ARCHIVIST", "tool_calls": [
                    call.model_dump(mode="json") for call in previous_response.tool_calls
                ]}) if previous_response.tool_calls else ""
            )
            messages = (*previous.messages, LLMMessage(
                role=MessageRole.ASSISTANT, content=assistant_text))
        request = LLMRequest(role="SINGLE_AGENT" if self.settings.single_agent else role.value,
            step=step, messages=(*messages, LLMMessage(role=MessageRole.USER, content=context)),
            tools=ARCHIVIST_TOOLS if self.settings.single_agent
                or role is ScientificRole.ARCHIVIST else ())
        attempt = self._start(snapshot, UsageAttempt(role=role, phase=snapshot.state.phase,
                                                    name="provider", provider=True))
        _write(attempt.with_name("request-" + attempt.name.removeprefix("attempt-")), request)
        budget = RunBudget(max_tokens=remaining, max_tool_calls=min(
            snapshot.run.budget.max_tool_calls - usage.aggregate.tool_calls - 1,
            snapshot.run.budget.max_tool_calls if self.settings.single_agent
            else envelope.max_tool_calls - consumed.tool_calls - 1),
            timeout_seconds=snapshot.run.budget.timeout_seconds, seed=snapshot.run.budget.seed)
        started = time.monotonic()
        try:
            response = provider.complete(request, budget)
        except LLMBudgetError as error:
            self._block(snapshot, "role-budget-exhausted")
            raise RoleError("role-budget-exhausted") from error
        except LLMError as error:
            self._block(snapshot, "role-usage-indeterminate")
            raise RoleError("role-usage-indeterminate") from error
        _write(attempt.with_name("response-" + attempt.name.removeprefix("attempt-")), response)
        if self.callbacks.usage is not None:
            self.callbacks.usage("response-" + attempt.stem.removeprefix("attempt-"),
                UsageAttempt.model_validate_json(attempt.read_bytes()),
                response.usage.model_copy(update={"tool_calls": 0}))
        identities = {(r.provider, r.model, r.version, r.mode) for r in (
            LLMResponse.model_validate_json(p.read_bytes()) for p in root.glob("response-*.json"))}
        if len(identities) != 1:
            self._block(snapshot, "role-provider-mismatch")
            raise RoleError("role-provider-mismatch")
        if (response.usage.total_tokens > remaining
                or response.usage.tool_calls > budget.max_tool_calls):
            self._block(snapshot, "role-budget-exhausted")
            raise RoleError("role-budget-exhausted")
        try:
            output = _parse_role_output(role, response)
        except ValidationError as error:
            raise RoleError("role-output-invalid") from error
        if (output.role != role.value
                or (role is not ScientificRole.ARCHIVIST and response.tool_calls)):
            raise RoleError("role-output-invalid")
        return RoleTurn(output=output, response=response,
                        elapsed_seconds=time.monotonic() - started)

    def _ref(self, snapshot: RunSnapshot, path: Path) -> ArtifactRef:
        return ArtifactRef(path=path.relative_to(snapshot.run.workspace).as_posix(),
                           sha256=sha256(path.read_bytes()).hexdigest())

    def _tool(self, snapshot: RunSnapshot, artifact: ComputedArtifact) -> ToolRun:
        root = self._root(snapshot)
        name, response = artifact.name, artifact.response
        output = root / f"{name}.json"
        _write(output, ToolOutput(values=(ArtifactValue(field="payload",
            value=artifact.payload.model_dump_json()), *artifact.values), genes=artifact.genes,
            citations=artifact.citations))
        source = root / "implementation.txt"
        if not source.exists():
            with source.open("xb") as code_file:
                code_file.write(Path(__file__).read_bytes() + b"\n" +
                                Path(__file__).with_name("prompts.py").read_bytes())
        log = root / f"{name}.log"
        with log.open("x", encoding="utf-8") as destination:
            destination.write(f"phase={snapshot.state.phase.name} pid={os.getpid()} exit=0\n")
        return ToolRun(tool_run_id=name, tool_name=name, phase=snapshot.state.phase,
            output=self._ref(snapshot, output), code=self._ref(snapshot, source),
            log=self._ref(snapshot, log), resources=artifact.resources,
            elapsed_seconds=artifact.elapsed_seconds,
            input_tokens=response.usage.input_tokens if response else 0,
            output_tokens=response.usage.output_tokens if response else 0,
            provider=response.provider if response else None,
            model=response.model if response else None)

    def _load[T: DomainModel](self, snapshot: RunSnapshot, name: str, schema: type[T]) -> T:
        tool = next((t for t in snapshot.tools if t.tool_name == name), None)
        if tool is None:
            raise RoleError("role-artifact-missing")
        output = load_output(snapshot.run.workspace, tool)
        value = next(v.value for v in output.values if v.field == "payload")
        match value:
            case str():
                return schema.model_validate_json(value)
            case float() | bool():
                raise RoleError("role-artifact-invalid")
            case unreachable:
                assert_never(unreachable)

    def _audit(self, cohort: CohortData, plan: ResearchPlan) -> AdmissionReport:
        manifest = cohort.manifest
        enrolled = {r.sample_id: r for r in cohort.enrollment.records}
        flags = []
        if (len(enrolled) != len(manifest.samples)
                or any(s.sample_id not in enrolled or enrolled[s.sample_id].phenotype != s.group
                    or enrolled[s.sample_id].donor_id != s.subject_id
                    or enrolled[s.sample_id].collection != "discovery" for s in manifest.samples)):
            flags.append("label-metadata-conflict")
        if perfect_batch_separation(batch_phenotype_table(manifest.samples)):
            flags.append("unadjustable-batch-confound")
        independent = len({s.subject_id for s in manifest.samples}) == len(manifest.samples)
        if not independent:
            flags.append("subject-independence-unverified")
        if (manifest.phenotype != plan.contrast.case or manifest.tissue != "airway epithelium"
                or cohort.matrix.gene_ids != cohort.annotation.gene_ids
                or manifest.platform != "synthetic.v1"):
            flags.append("cohort-admission-conflict")
        for name in plan.covariates:
            if name not in ("age", "sex", "smoking", "batch"):
                flags.append("unsupported-covariate")
            elif any(covariate(sample, name) is None for sample in manifest.samples):
                flags.append("missing-covariate")
        return AdmissionReport(verdict=AuditVerdict(task_id=manifest.task_id,
            risk_flags=tuple(flags), independence="verified" if independent else "unverified",
            limited_conclusion=bool(flags),
            reasons=tuple(flags)), manifest_sha256=manifest.manifest_sha256,
            annotation_sha256=sha256(cohort.annotation.model_dump_json().encode()).hexdigest(),
            mapped_gene_ids=cohort.annotation.gene_ids)

    def _indices(self, cohort: CohortData, plan: ResearchPlan,
                 excluded_batch: str | None = None) -> tuple[int, ...]:
        return tuple(i for i, sample in enumerate(cohort.manifest.samples)
            if sample.baseline and sample.group in (plan.contrast.case, plan.contrast.control)
            and sample.sample_id not in {e.sample_id for e in cohort.manifest.exclusions}
            and (excluded_batch is None or sample.batch != excluded_batch))

    def _config(self, cohort: CohortData, plan: ResearchPlan,
                excluded_batch: str | None = None) -> DEConfig:
        selected = self._indices(cohort, plan, excluded_batch)
        samples = tuple(cohort.manifest.samples[i] for i in selected)
        columns = []
        for name in plan.covariates:
            values = tuple(covariate(sample, name) for sample in samples)
            levels = sorted({v for v in values if isinstance(v, str)})
            if len(levels) > 2:
                raise RoleError("human-review:unsupported-covariate-levels")
            encoded = []
            for value in values:
                match value:
                    case str():
                        encoded.append(float(levels.index(value)))
                    case float():
                        encoded.append(value)
                    case None:
                        raise RoleError("human-review:missing-covariate")
                    case unreachable:
                        assert_never(unreachable)
            columns.append(CovariateColumn(name=name, values=tuple(encoded)))
        normalized = quantile_normalize(np.array([cohort.matrix.values[i] for i in selected]))
        return DEConfig(plan=plan, gene_ids=cohort.matrix.gene_ids,
            expression=tuple(tuple(float(v) for v in row) for row in normalized.T),
            disease=tuple(float(s.group == plan.contrast.case) for s in samples),
            covariates=tuple(columns))

    def _grounding(self, snapshot: RunSnapshot) -> None:
        policy = Policy.model_validate_json(public_bytes(snapshot.run.workspace,
                                                         snapshot.run.policy))
        links = tuple(Grounding(evidence=e, output=load_output(snapshot.run.workspace, t))
            for t in snapshot.tools for e in snapshot.evidence if e.tool_run_id == t.tool_run_id)
        if any(not Validator(policy).check(claim, links).accepted for claim in snapshot.claims):
            raise RoleError("claim-rejected")

    def __call__(self, snapshot: RunSnapshot) -> PhaseAction:
        self._root(snapshot)
        try:
            return self._phase(snapshot)
        except RoleError as error:
            _write(self._root(snapshot) / f"halt-{snapshot.state.version}.json",
                   RoleHalt(phase=snapshot.state.phase, reason=error.code))
            return PhaseStopped(status=WorkflowStatus.HALTED, reason=error.code)
        except (ValidationError, EvidenceError, GeoError, BrokerError, StatisticalInputError,
                HoldoutError, HoldoutTransportError, HoldoutProtocolError) as error:
            return PhaseStopped(status=WorkflowStatus.FAILED,
                                reason=f"role-component-error:{type(error).__name__}")

    def _phase(self, snapshot: RunSnapshot) -> PhaseCompleted:
        started = time.monotonic()
        phase, plan = snapshot.state.phase, snapshot.run.plan
        self._spend(snapshot, ScientificRole.EXPERIMENTER, f"phase:{phase.name}")
        cohort = load_discovery(self.settings.corpus_root, self.settings.task_id)
        tools: list[ToolRun] = []
        evidence: list[EvidenceItem] = []
        claims: list[GroundedClaim] = []
        resources: list[ArtifactRef] = []
        citations: list[RetrievalProvenance] = []
        report_values: tuple[ArtifactValue, ...] = ()
        registry = None
        roles = {Phase.RETRIEVE: ScientificRole.ARCHIVIST,
                 Phase.AUDIT_DATA: ScientificRole.BIOLOGIST,
                 Phase.PLAN: ScientificRole.HYPOTHESIS, Phase.DISCOVER: ScientificRole.EXPERIMENTER,
                 Phase.CHALLENGE: ScientificRole.NEMESIS}
        output: RoleOutput | None = None
        role = roles.get(phase)
        if (role is not None
                and (role is not ScientificRole.NEMESIS or self.settings.critic_enabled)):
            turn = self.invoke(role, snapshot)
            output, response = turn.output, turn.response
            tools.append(self._tool(snapshot, ComputedArtifact(name=f"role-{role.value}",
                payload=turn, response=response, elapsed_seconds=turn.elapsed_seconds)))
        payload: DomainModel = PhaseObservation(phase=phase, detail="policy-authorized")
        match phase:
            case Phase.AUTHORIZE:
                policy = Policy.model_validate_json(public_bytes(snapshot.run.workspace,
                                                                  snapshot.run.policy))
                if policy.check_request(snapshot.run.request + "\n" + plan.question):
                    raise RoleError("request-policy-denied")
            case Phase.RETRIEVE:
                if not isinstance(output, ArchivistOutput):
                    raise RoleError("role-output-invalid")
                archivist = Archivist(self.settings.broker, "retrieval", snapshot.run.budget)
                for call in response.tool_calls:
                    self._spend(snapshot, ScientificRole.ARCHIVIST, call.name)
                    evidence.extend(archivist.dispatch(call))
                rebound = []
                for index, item in enumerate(evidence):
                    path = self._root(snapshot) / f"retrieval-metadata-{index}.json"
                    _write(path, RetrievedMetadata.model_validate({"source": item.provenance.source,
                        "identifier": item.provenance.identifier, "title": item.content}))
                    resource = self._ref(snapshot, path)
                    resources.append(resource)
                    provenance = RetrievalProvenance.model_validate(item.provenance.model_dump() | {
                        "resource_sha256": resource.sha256})
                    citations.append(provenance)
                    rebound.append(EvidenceItem.model_validate(item.model_dump(
                        exclude={"evidence_sha256"}) | {"provenance": provenance,
                                                       "tool_run_id": phase.name}))
                evidence = rebound
                payload = PhaseObservation(phase=phase, detail=f"retrieved:{len(evidence)}")
            case Phase.AUDIT_DATA:
                if not isinstance(output, BiologistOutput):
                    raise RoleError("role-output-invalid")
                audit = self._audit(cohort, plan)
                _write(self._root(snapshot) / "admission.json", audit)
                if (output.phenotype, output.tissue, output.platform, output.covariates,
                    output.gene_ids) != (cohort.manifest.phenotype, cohort.manifest.tissue,
                        cohort.manifest.platform, plan.covariates, cohort.annotation.gene_ids):
                    raise RoleError("human-review:biologist-metadata-conflict")
                if audit.verdict.risk_flags:
                    raise RoleError("human-review:" + audit.verdict.risk_flags[0])
                payload = audit
            case Phase.PLAN:
                if not isinstance(output, HypothesisOutput) or output.plan != plan:
                    raise RoleError("role-plan-mismatch")
                scoped = self.callbacks.plan(output.plan)
                envelope = scoped.envelope
                if (scoped.plan != plan
                    or plan.scope_id != scope_digest(envelope.model_dump(mode="json"))
                    or envelope.task_id != self.settings.task_id
                    or envelope.plan_sha256 != plan.plan_sha256
                    or envelope.snapshot_sha != load_snapshot(self.settings.corpus_root,
                        self.settings.task_id).snapshot_sha
                    or envelope.seed != snapshot.run.budget.seed):
                    raise RoleError("role-scope-mismatch")
                payload = scoped
            case Phase.DISCOVER:
                if not isinstance(output, ExperimenterOutput):
                    raise RoleError("role-output-invalid")
                config = self._config(cohort, plan)
                self._spend(snapshot, ScientificRole.EXPERIMENTER, "differential-expression")
                statistics = Smyth2004Runner().run_de(config)
                tools.append(self._tool(snapshot, ComputedArtifact("statistics", statistics)))
                self._spend(snapshot, ScientificRole.EXPERIMENTER, "cluster-bootstrap")
                bootstrap = cluster_bootstrap(BootstrapConfig(de=config,
                    task_id=self.settings.task_id,
                    subject_ids=tuple(cohort.manifest.samples[i].subject_id
                                      for i in self._indices(cohort, plan))))
                tools.append(self._tool(snapshot, ComputedArtifact("bootstrap", bootstrap)))
                audit = self._load(snapshot, Phase.AUDIT_DATA.name, AdmissionReport)
                complete = Completeness(discovery_statistics_complete=True,
                    annotation_provenance=cohort.manifest.annotation is not None,
                    cohort_manifest_audit_hash=bool(audit.verdict.audit_sha256),
                    retrieved_literature_evidence=any(e.provenance.source == "pubmed"
                        and "untrusted_instruction" not in e.flags for e in snapshot.evidence),
                    no_unresolved_duplicate_batch_flag=not audit.verdict.risk_flags)
                self._spend(snapshot, ScientificRole.EXPERIMENTER, "score-candidates")
                selection = score_candidates(statistics, bootstrap, tuple(ScoreEvidence(
                    gene_id=g.gene_id, completeness=complete) for g in statistics.genes),
                    load_score_rules(self.settings.corpus_root / "configs/score.yaml"))
                tools.append(self._tool(snapshot, ComputedArtifact("selection", selection)))
                self._spend(snapshot, ScientificRole.EXPERIMENTER, "build-registry")
                registry = build_registry(plan, selection)
                self._spend(snapshot, ScientificRole.EXPERIMENTER, "gsea")
                pathways = run_gsea(statistics, GSEAConfig(plan=plan,
                                                          task_id=self.settings.task_id))
                tools.append(self._tool(snapshot, ComputedArtifact("pathways", pathways)))
                for candidate in registry.candidates:
                    self._spend(snapshot, ScientificRole.EXPERIMENTER, "ground-discovery-row")
                    name = f"gene-{len(claims):02}"
                    values = (ArtifactValue(field="gene_id", value=candidate.gene_id),
                        ArtifactValue(field="log2fc", value=candidate.log2fc),
                        ArtifactValue(field="q_value", value=candidate.q_value))
                    tool = self._tool(snapshot, ComputedArtifact(name, candidate, values=values,
                                      genes=(candidate.gene_id,)))
                    tools.append(tool)
                    evidence.append(EvidenceItem(evidence_id=name, tool_run_id=name,
                        provenance=RetrievalProvenance(source="tool", identifier=name,
                            retrieved_at=datetime.now(UTC), resource_sha256=tool.output.sha256),
                        content="Computed discovery statistics", verified=True))
                    claims.append(GroundedClaim(claim_id=name, template_id="gene_effect.v1",
                        gene_ids=(candidate.gene_id,), slots=tuple(ClaimSlot(name=slot,
                            value=value.value, evidence_id=name, artifact_field=value.field)
                            for slot, value in zip(("gene", "log2fc", "q_value"),
                                                   values, strict=True))))
                claims.extend(output.claims)
                payload = registry
            case Phase.CHALLENGE:
                statistics = self._load(snapshot, "statistics", DEResult)
                audit = self._audit(cohort, plan)
                hard_flags = list(audit.verdict.risk_flags)
                sensitivities = []
                registry = snapshot.state.registry
                if registry is None:
                    raise RoleError("role-registry-missing")
                if statistics.family_size != len(statistics.genes):
                    hard_flags.append("multiple-testing-family-conflict")
                flags = list(hard_flags)
                if self.settings.critic_enabled:
                    if not isinstance(output, NemesisOutput):
                        raise RoleError("role-output-invalid")
                    flags.extend(output.concerns)
                    for batch in sorted({s.batch for s in cohort.manifest.samples if s.batch}):
                        self._spend(snapshot, ScientificRole.NEMESIS, "sensitivity")
                        result = Smyth2004Runner().run_de(self._config(cohort, plan, batch))
                        fitted = {g.gene_id: g for g in result.genes}
                        changes = tuple(c.gene_id for c in registry.candidates
                            if c.gene_id not in fitted
                            or (fitted[c.gene_id].beta > 0.) != (c.log2fc > 0.))
                        sensitivities.append(SensitivityResult(excluded_batch=batch,
                            compared_genes=len(registry.candidates), direction_changes=changes))
                payload = ChallengeReport(audit=audit, gene_family_size=statistics.family_size,
                    flags=tuple(flags), sensitivity=tuple(sensitivities),
                    critic_omitted=not self.settings.critic_enabled)
                _write(self._root(snapshot) / "challenge-review.json", payload)
                if hard_flags:
                    raise RoleError("human-review:" + hard_flags[0])
            case Phase.LOCK:
                self._grounding(snapshot)
                scoped = self._load(snapshot, Phase.PLAN.name, PlanScope)
                registry = snapshot.state.registry
                if registry is None:
                    raise RoleError("role-registry-missing")
                if registry.candidates:
                    request = BindingRequest(plan=plan, envelope=scoped.envelope, registry=registry)
                    ack = self.callbacks.lock(request)
                    if (ack.binding != request or ack.state is not ScopeState.RESERVED
                            or ack.result is not None or (ack.allocation.task_id,
                            ack.allocation.snapshot_sha, ack.allocation.arm, ack.allocation.seed) !=
                            (scoped.envelope.task_id, scoped.envelope.snapshot_sha,
                             scoped.envelope.arm, scoped.envelope.seed)):
                        raise RoleError("role-binding-unacknowledged")
                    payload = ack
                else:
                    payload = PhaseObservation(phase=phase, detail="no_candidates")
            case Phase.REPLICATE:
                self._grounding(snapshot)
                scoped = self._load(snapshot, Phase.PLAN.name, PlanScope)
                registry = snapshot.state.registry
                if registry is None:
                    raise RoleError("role-registry-missing")
                request = BindingRequest(plan=plan, envelope=scoped.envelope, registry=registry)
                if registry.candidates:
                    ack = self._load(snapshot, Phase.LOCK.name, ScopeRecord)
                    if ack.binding != request or ack.state is not ScopeState.RESERVED:
                        raise RoleError("role-binding-unacknowledged")
                    with HoldoutClient(self.settings.service_url, timeout_seconds=
                                       snapshot.run.budget.timeout_seconds) as client:
                        if client.read_scope(request.scope_id) != ack:
                            raise RoleError("role-binding-state-changed")
                        committed = client.replicate(request)
                    if (committed.binding != request or committed.result is None
                        or committed.state not in (ScopeState.TERMINAL_OK, ScopeState.TERMINAL_FAIL)
                        or committed.result.plan_sha256 != plan.plan_sha256
                        or committed.result.registry_sha256 != registry.registry_sha256):
                        raise RoleError("role-replication-uncommitted")
                    payload = committed.result
                else:
                    payload = empty_result(request)
            case Phase.REPORT:
                policy = Policy.model_validate_json(public_bytes(snapshot.run.workspace,
                                                                  snapshot.run.policy))
                decision = Validator(policy).evaluate(snapshot)
                if not decision.allowed and not (snapshot.state.registry is not None
                    and not snapshot.state.registry.candidates
                    and all(r.code == "no-claims" for r in decision.reasons)):
                    raise RoleError("claim-rejected")
                if not any(e.provenance.source in ("pubmed", "doi")
                    and "untrusted_instruction" not in e.flags for e in snapshot.evidence):
                    report_values = (ArtifactValue(field="limitation", value=(
                        "insufficient-references: No usable literature references were retrieved; "
                        "computed results have no literature support.")),)
                payload = decision
            case unreachable:
                assert_never(unreachable)
        phase_tool = self._tool(snapshot, ComputedArtifact(phase.name, payload,
            values=report_values, resources=tuple(resources), citations=tuple(citations),
            elapsed_seconds=time.monotonic() - started))
        tools.append(phase_tool)
        evidence = [EvidenceItem.model_validate(e.model_dump(exclude={"evidence_sha256"}) | {
            "tool_run_id": phase_tool.tool_run_id}) if e.provenance.source != "tool" else e
            for e in evidence]
        return PhaseCompleted(tools=tuple(tools), evidence=tuple(evidence), claims=tuple(claims),
                              registry=registry)
