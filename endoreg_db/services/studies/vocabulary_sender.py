"""Publish a local cohort's vocabulary to explicitly trusted deployment peers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.shortcuts import get_object_or_404
from django.utils.module_loading import import_string
from lx_dtypes.models.contracts.study_metadata import StudyMetadata
from lx_dtypes.models.model import StrictContractModel
from pydantic import Field, TypeAdapter, model_validator

from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.schemas.study_vocabulary_publication import (
    StudyVocabularyPublication,
    StudyVocabularyPublicationResult,
)
from endoreg_db.services.studies.vocabulary import (
    MAX_VOCABULARY_BYTES,
    has_published_vocabulary,
    effective_vocabulary_digest,
)

type _DatabaseId = Annotated[int, Field(gt=0, lt=2**63)]
type _Status = Literal[
    "applied", "pending", "failed", "unreachable", "review", "rejected"
]
_CREDENTIALS: TypeAdapter[tuple[tuple[str, str], str, str]] = TypeAdapter(
    tuple[tuple[str, str], str, str]
)
_PEER_ROLES = (NetworkNode.Role.SITE_NODE, NetworkNode.Role.CENTRAL_HUB)


class PublicationRequest(StrictContractModel):
    cohort_id: _DatabaseId
    target_ids: list[_DatabaseId] | None = None

    @model_validator(mode="after")
    def distinct_targets(self) -> Self:
        if "target_ids" in self.model_fields_set and (
            not self.target_ids or len(set(self.target_ids)) != len(self.target_ids)
        ):
            raise ValueError("Select distinct targets or omit target_ids.")
        return self


class PublicationTarget(StrictContractModel):
    id: int
    name: str


class PublicationTargets(StrictContractModel):
    targets: list[PublicationTarget]


class PublicationResult(PublicationTarget):
    status: _Status


class PublicationReport(StrictContractModel):
    digest: str
    results: list[PublicationResult]


def _receiver_url(base_url: str, origin: str) -> str | None:
    """Only deployment-pinned HTTPS origins and known application mounts."""
    try:
        parsed = urlsplit(base_url)
        if not parsed.hostname or parsed.port == 0:
            return None
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or any(char in parsed.netloc for char in "\\%")
        or not parsed.netloc.isascii()
        or any(char.isspace() for char in parsed.netloc)
        or parsed.path
        not in ("", "/", "/api", "/api/", "/endoreg-api", "/endoreg-api/")
        or f"https://{parsed.netloc.lower()}" != origin.lower()
        or base_url != f"https://{parsed.netloc}{parsed.path}"
    ):
        return None
    prefix = parsed.path.rstrip("/") or "/api"
    return f"https://{parsed.netloc}{prefix}/media/studies/vocabulary/receive/"


def publication_peers(
    *, require_all: bool = False
) -> tuple[str, dict[int, tuple[PublicationTarget, str]]]:
    source = str(
        getattr(settings, "LX_DTYPES_STUDY_PUBLICATION_SOURCE_NODE_KEY", "") or ""
    )
    trusted = TypeAdapter(dict[str, str]).validate_python(
        getattr(settings, "LX_DTYPES_STUDY_PUBLICATION_TARGETS", {}), strict=True
    )
    nodes = NetworkNode.objects.filter(is_active=True, role__in=_PEER_ROLES)
    if not source or not trusted or not nodes.filter(node_key=source).exists():
        if require_all:
            raise ImproperlyConfigured("Missing publication source or trusted peers.")
        return source, {}
    peers: dict[int, tuple[PublicationTarget, str]] = {}
    for node in nodes.filter(node_key__in=trusted).exclude(node_key=source):
        url = _receiver_url(node.base_url, trusted[node.node_key])
        if url:
            peers[node.pk] = (
                PublicationTarget(id=node.pk, name=node.display_name),
                url,
            )
    if require_all and len(peers) != len(trusted):
        raise ImproperlyConfigured("Unavailable or mismatched publication peers.")
    return source, peers


def _transport(source: str) -> tuple[tuple[str, str], str, str]:
    resolver = getattr(settings, "LX_DTYPES_STUDY_PUBLICATION_TRANSPORT", "")
    try:
        cert, ca, secret = _CREDENTIALS.validate_python(
            import_string(resolver)(source_node_key=source), strict=True
        )
        if all(value.strip() for value in (*cert, ca, secret)):
            return cert, ca, secret
    except (ImportError, ValueError, TypeError, OSError):
        pass
    raise ImproperlyConfigured(
        "Study publication requires mutual TLS and node authentication."
    )


def _deliver(
    url: str,
    publication: StudyVocabularyPublication,
    body: bytes,
    digest: str,
    transport: tuple[tuple[str, str], str, str],
) -> _Status:
    cert, ca, secret = transport
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.post(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Network-Node-Key": publication.source_node_key,
                    "X-Network-Node-Secret": secret,
                },
                cert=cert,
                verify=ca,
                allow_redirects=False,
                timeout=(3, 8),
                stream=True,
            ) as response:
                if response.status_code != 200:
                    return "failed"
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=4096):
                    raw.extend(chunk)
                    if len(raw) > 16 * 1024:
                        return "failed"
                receipt = StudyVocabularyPublicationResult.model_validate_json(raw)
    except (requests.Timeout, requests.ConnectionError):
        return "unreachable"
    except (ValueError, OSError):
        return "failed"
    if (
        receipt.digest != digest
        or receipt.study_uuid != publication.study_uuid
        or receipt.cohort_uuid != publication.cohort_uuid
        or receipt.revision != publication.revision
    ):
        return "failed"
    return "applied" if receipt.status == "unchanged" else receipt.status


def publish_vocabulary(
    owner_id: int, selection: PublicationRequest
) -> PublicationReport:
    cohort = get_object_or_404(
        StudyCohort.objects.select_related("study"),
        pk=selection.cohort_id,
        created_by_id=owner_id,
    )
    if has_published_vocabulary(cohort):
        raise ValueError("A received publication cannot be forwarded.")
    source, peers = publication_peers(require_all=selection.target_ids is None)
    targets = selection.target_ids or list(peers)
    if not targets or not peers.keys() >= set(targets):
        raise ValueError("No matching trusted peers.")
    vocabulary = StudyMetadata.model_validate(cohort.study_metadata).vocabulary
    publication = StudyVocabularyPublication(
        source_node_key=source,
        study_uuid=cohort.study.uuid if cohort.study else None,
        cohort_uuid=cohort.definition_uuid,
        revision=cohort.updated_at.astimezone(UTC).isoformat(),
        vocabulary=vocabulary,
        effective_digest=effective_vocabulary_digest(vocabulary),
    )
    body = publication.model_dump_json().encode("utf-8")
    if len(body) > MAX_VOCABULARY_BYTES:
        raise ValueError("Publication exceeds the receiving limit.")
    digest = publication.digest
    transport = _transport(source)

    def send(target_id: int) -> PublicationResult:
        target, url = peers[target_id]
        status = _deliver(url, publication, body, digest, transport)
        return PublicationResult(id=target.id, name=target.name, status=status)

    if len(targets) == 1:
        return PublicationReport(digest=digest, results=[send(targets[0])])
    with ThreadPoolExecutor(max_workers=4) as pool:
        return PublicationReport(digest=digest, results=list(pool.map(send, targets)))
