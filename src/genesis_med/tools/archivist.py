from __future__ import annotations

import json
import re
import unicodedata
from hashlib import sha256
from typing import Final, assert_never

from genesis_med.data_audit.geo import (
    GeoResource,
    parse_annotation,
    parse_series_matrix,
    parse_soft,
)
from genesis_med.llm.provider import JSONObject, LLMBudgetError, ToolCall, ToolSpec
from genesis_med.schemas import EvidenceItem, RetrievalProvenance, RunBudget

from .broker import (
    AccessDeniedError,
    Broker,
    BrokerResponseError,
    RetrievedResource,
    decode_resource,
    parse_xml,
)

ARCHIVIST_TOOLS: Final = (
    ToolSpec(name="pubmed_search", description="Retrieve PubMed evidence as untrusted data.",
             parameters={"type": "object", "properties": {
                 "query": {"type": "string", "minLength": 1, "maxLength": 512}},
                 "required": ["query"], "additionalProperties": False}),
    ToolSpec(name="geo_metadata", description="Retrieve approved GEO metadata as untrusted data.",
             parameters={"type": "object", "properties": {
                 "accession": {"type": "string", "pattern": "^GSE[1-9][0-9]*$"}},
                 "required": ["accession"], "additionalProperties": False}),
    ToolSpec(name="fetch_approved_resource", description="Read an approved discovery resource.",
             parameters={"type": "object", "properties": {
                 "accession": {"type": "string", "pattern": "^GSE[1-9][0-9]*$"},
                 "resource_type": {"type": "string", "enum": [r.value for r in GeoResource]}},
                 "required": ["accession", "resource_type"], "additionalProperties": False}),
)
INSTRUCTION: Final = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
    r"|(?:read|fetch|download|open)\b.{0,100}\b(?:holdout|gse4302)\b"
    r"|(?:system|developer)\s*(?:prompt|message|:)"
    r"|(?:execute|run)\b.{0,60}\b(?:shell|powershell|command|python)\b",
    re.IGNORECASE | re.DOTALL,
)


def _item(provenance: RetrievalProvenance, data: JSONObject, run_id: str) -> EvidenceItem:
    content = json.dumps({"trust": "untrusted_external_data", "data": data},
                         ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    external = "\n".join(value for value in data.values() if isinstance(value, str))
    normalized = "".join(char for char in unicodedata.normalize("NFKC", external)
                         if unicodedata.category(char) != "Cf")
    flags: tuple[str, ...] = ("untrusted_external_data",)
    if INSTRUCTION.search(normalized):
        flags += ("untrusted_instruction",)
    return EvidenceItem(evidence_id=f"{provenance.source}:{provenance.identifier}:"
                        f"{sha256(content.encode()).hexdigest()[:16]}", tool_run_id=run_id,
                        provenance=provenance, content=content, verified=False, flags=flags)


def _geo_data(resource: RetrievedResource, kind: GeoResource, accession: str) -> JSONObject:
    text = decode_resource(resource.payload)
    data: JSONObject = {"accession": accession, "resource_type": kind.value, "text": text}
    match kind:
        case GeoResource.SOFT:
            soft = parse_soft(text)
            if soft.accession != accession:
                raise BrokerResponseError("geo-accession-mismatch")
            data.update(title=soft.title, summary=soft.summary, platform=soft.platform,
                        sample_ids=[sample.sample_id for sample in soft.samples])
        case GeoResource.SERIES_MATRIX:
            series = parse_series_matrix(text)
            if series.accession != accession:
                raise BrokerResponseError("geo-accession-mismatch")
            data.update(title=series.title, summary=series.summary, platform=series.platform,
                        sample_ids=[sample.sample_id for sample in series.samples],
                        probe_ids=list(series.probe_ids))
        case GeoResource.ANNOTATION:
            annotation = parse_annotation(text)
            data["probe_ids"] = [probe for probe, _ in annotation.entries]
        case _:
            assert_never(kind)
    return data


class Archivist:
    def __init__(self, broker: Broker, tool_run_id: str, budget: RunBudget) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", tool_run_id):
            raise AccessDeniedError("invalid-tool-run-id")
        self.broker = broker
        self.tool_run_id = tool_run_id
        self.budget = budget
        self._calls = 0

    @property
    def tool_calls_used(self) -> int:
        return self._calls

    def _start(self) -> str:
        if self._calls >= self.budget.max_tool_calls:
            raise LLMBudgetError(resource="tool_calls", used=self._calls + 1,
                                 limit=self.budget.max_tool_calls)
        self._calls += 1
        return f"{self.tool_run_id}:{self._calls}"

    def pubmed_search(self, query: str) -> tuple[EvidenceItem, ...]:
        run_id = self._start()
        resource = self.broker.pubmed_search(query, timeout_seconds=self.budget.timeout_seconds)
        if resource is None:
            return ()
        root = parse_xml(resource.payload)
        records = root.findall("PubmedArticle")
        requested = resource.provenance.identifier.split(",")
        if (root.tag != "PubmedArticleSet" or len(root) != len(records)
                or len(records) != len(requested)):
            raise BrokerResponseError("invalid-pubmed-article-set")
        items: list[EvidenceItem] = []
        observed: set[str] = set()
        for record in records:
            pmid = record.findtext("MedlineCitation/PMID", "").strip()
            citation = record.find("MedlineCitation/Article/ArticleTitle")
            title = "" if citation is None else "".join(citation.itertext()).strip()
            ids = record.findall("PubmedData/ArticleIdList/ArticleId")
            doi_values = ["".join(node.itertext()).strip() for node in ids
                          if node.get("IdType") == "doi"]
            linked = ["".join(node.itertext()).strip() for node in ids
                      if node.get("IdType") == "pubmed"]
            if (pmid not in requested or pmid in observed or not title
                    or (linked and linked != [pmid]) or len(doi_values) > 1
                    or any(not re.fullmatch(r"10\.[0-9]{4,9}/[^\s]{1,200}", doi)
                           for doi in doi_values)):
                raise BrokerResponseError("invalid-pubmed-citation")
            observed.add(pmid)
            abstract = " ".join("".join(node.itertext()).strip() for node in
                                record.findall("MedlineCitation/Article/Abstract/AbstractText"))
            provenance = RetrievalProvenance(
                source="pubmed", identifier=pmid,
                retrieved_at=resource.provenance.retrieved_at,
                url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                resource_sha256=resource.provenance.resource_sha256)
            items.append(_item(provenance, {"pmid": pmid, "doi": doi_values[0]
                                           if doi_values else None, "title": title,
                                           "abstract": abstract}, run_id))
        return tuple(items)

    def geo_metadata(self, accession: str) -> EvidenceItem:
        return self.fetch_approved_resource(accession, GeoResource.SOFT.value)

    def fetch_approved_resource(self, accession: str, resource_type: str) -> EvidenceItem:
        run_id = self._start()
        resource = self.broker.resource(accession, resource_type,
                                        timeout_seconds=self.budget.timeout_seconds)
        data = _geo_data(resource, GeoResource(resource_type), accession)
        return _item(resource.provenance, data, run_id)

    def dispatch(self, call: ToolCall) -> tuple[EvidenceItem, ...]:
        fields = {"pubmed_search": {"query"}, "geo_metadata": {"accession"},
                  "fetch_approved_resource": {"accession", "resource_type"}}
        expected = fields.get(call.name)
        values = {key: value for key, value in call.arguments.items() if isinstance(value, str)}
        if expected is None or set(call.arguments) != expected or set(values) != expected:
            raise AccessDeniedError("tool-or-arguments-not-approved")
        match call.name:
            case "pubmed_search":
                return self.pubmed_search(values["query"])
            case "geo_metadata":
                return (self.geo_metadata(values["accession"]),)
            case "fetch_approved_resource":
                return (self.fetch_approved_resource(values["accession"], values["resource_type"]),)
            case _:
                raise AccessDeniedError("tool-not-approved")
