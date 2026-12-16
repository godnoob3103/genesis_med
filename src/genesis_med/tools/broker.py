from __future__ import annotations

import math
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final

import httpx

from genesis_med.data_audit.geo import (
    DatasetCatalog,
    DatasetRole,
    GeoResource,
    StaleCacheError,
    UnknownAccessionError,
    load_cache_manifest,
)
from genesis_med.schemas import RetrievalProvenance

MAX_RESOURCE_BYTES: Final = 2 * 1024 * 1024
MAX_SEARCH_RESULTS: Final = 10
EUTILS: Final = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
GEO: Final = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"
PMID: Final = re.compile(r"[1-9][0-9]{0,8}")


class BrokerError(RuntimeError):
    pass


class AccessDeniedError(BrokerError):
    pass


class BrokerTransportError(BrokerError):
    pass


class BrokerTimeoutError(BrokerTransportError):
    pass


class BrokerResponseError(BrokerError):
    pass


@dataclass(frozen=True, slots=True)
class RetrievedResource:
    payload: bytes
    provenance: RetrievalProvenance


def decode_resource(payload: bytes) -> str:
    if len(payload) > MAX_RESOURCE_BYTES:
        raise BrokerResponseError("resource-too-large")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise BrokerResponseError("invalid-utf8") from error


def parse_xml(payload: bytes) -> ET.Element:
    text = decode_resource(payload)
    if re.search(r"<!\s*(?:ENTITY\b|DOCTYPE\b[^>]*\[)", text, re.IGNORECASE):
        raise BrokerResponseError("xml-entity-or-internal-dtd")
    try:
        return ET.fromstring(text)
    except ET.ParseError as error:
        raise BrokerResponseError("invalid-xml") from error


class Broker:
    def __init__(self, catalog: DatasetCatalog, cache_dir: Path | None = None, *,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.catalog = catalog
        self.cache_dir = cache_dir
        self.transport = transport

    def _approve(self, accession: str, resource_type: str) -> GeoResource:
        if (not isinstance(accession, str) or not re.fullmatch(r"GSE[1-9][0-9]*", accession)
                or accession == "GSE4302"):
            raise AccessDeniedError("accession-not-approved")
        try:
            entry = self.catalog.entry(accession)
        except UnknownAccessionError as error:
            raise AccessDeniedError("accession-not-approved") from error
        if entry.role != DatasetRole.DISCOVERY:
            raise AccessDeniedError("dataset-role-not-approved")
        try:
            return GeoResource(resource_type)
        except ValueError as error:
            raise AccessDeniedError("resource-type-not-approved") from error

    def _get(self, url: str, params: dict[str, str], deadline: float) -> httpx.Response:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BrokerTimeoutError("retrieval-deadline-exceeded")
        try:
            with httpx.Client(transport=self.transport, timeout=min(remaining, 5.0),
                              trust_env=False, follow_redirects=False,
                              limits=httpx.Limits(max_connections=1,
                                                  max_keepalive_connections=0)) as client:
                response = client.get(url, params=params)
        except httpx.TimeoutException as error:
            raise BrokerTimeoutError("retrieval-timeout") from error
        except httpx.RequestError as error:
            raise BrokerTransportError("retrieval-transport-error") from error
        if time.monotonic() > deadline:
            raise BrokerTimeoutError("retrieval-deadline-exceeded")
        if response.status_code != 200:
            raise BrokerTransportError(f"http-status:{response.status_code}")
        if len(response.content) > MAX_RESOURCE_BYTES:
            raise BrokerResponseError("resource-too-large")
        return response

    @staticmethod
    def _deadline(timeout_seconds: float) -> float:
        if (isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds)
                or timeout_seconds <= 0):
            raise AccessDeniedError("invalid-retrieval-timeout")
        return time.monotonic() + timeout_seconds

    def pubmed_search(self, query: str, *, timeout_seconds: float = 5.0
                      ) -> RetrievedResource | None:
        if (not isinstance(query, str) or not query.strip() or len(query) > 512
                or any(ord(char) < 32 or ord(char) == 127 for char in query)):
            raise AccessDeniedError("invalid-pubmed-query")
        deadline = self._deadline(timeout_seconds)
        search = self._get(EUTILS + "esearch.fcgi", {
            "db": "pubmed", "term": query, "retmode": "xml",
            "retmax": str(MAX_SEARCH_RESULTS), "retstart": "0",
        }, deadline)
        root = parse_xml(search.content)
        if root.tag != "eSearchResult" or root.find(".//ERROR") is not None:
            raise BrokerResponseError("invalid-search-result")
        count = root.findtext("Count", "")
        identifiers = tuple((node.text or "").strip() for node in root.findall("IdList/Id"))
        if (root.find("IdList") is None or not re.fullmatch(r"[0-9]{1,12}", count)
                or any(not PMID.fullmatch(value) for value in identifiers)
                or len(set(identifiers)) != len(identifiers)
                or len(identifiers) > MAX_SEARCH_RESULTS or int(count) < len(identifiers)
                or bool(int(count)) != bool(identifiers)):
            raise BrokerResponseError("invalid-search-identifiers")
        if not identifiers:
            return None
        response = self._get(EUTILS + "efetch.fcgi", {
            "db": "pubmed", "id": ",".join(identifiers), "retmode": "xml",
        }, deadline)
        return RetrievedResource(response.content, RetrievalProvenance(
            source="pubmed", identifier=",".join(identifiers), retrieved_at=datetime.now(UTC),
            url=str(response.url), resource_sha256=sha256(response.content).hexdigest()))

    def resource(self, accession: str, resource_type: str, *, timeout_seconds: float = 5.0
                 ) -> RetrievedResource:
        resource = self._approve(accession, resource_type)
        deadline = self._deadline(timeout_seconds)
        if self.cache_dir is not None:
            manifest = load_cache_manifest(self.cache_dir, accession)
            pin = next(pin for pin in manifest.resources if pin.name == resource.value)
            path = self.cache_dir / accession / resource.value
            payload = path.read_bytes()
            observed = sha256(payload).hexdigest()
            if observed != pin.sha256:
                raise StaleCacheError(path, pin.sha256, observed)
            decode_resource(payload)
            if time.monotonic() > deadline:
                raise BrokerTimeoutError("retrieval-deadline-exceeded")
            return RetrievedResource(payload, RetrievalProvenance(
                source="geo", identifier=accession, retrieved_at=manifest.retrieved_at,
                url=pin.url, resource_sha256=observed))
        if resource != GeoResource.SOFT:
            raise AccessDeniedError("raw-resource-requires-approved-cache")
        response = self._get(GEO, {
            "acc": accession, "targ": "all", "form": "text", "view": "full",
        }, deadline)
        return RetrievedResource(response.content, RetrievalProvenance(
            source="geo", identifier=accession, retrieved_at=datetime.now(UTC),
            url=str(response.url), resource_sha256=sha256(response.content).hexdigest()))

    def fetch(self, accession: str, resource: GeoResource) -> bytes:
        return self.resource(accession, resource.value).payload
