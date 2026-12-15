"""Receive vocabulary-only publications without granting cross-site study access."""

from datetime import datetime

from django.db import connection, transaction

from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import StudyVocabularyReceipt
from endoreg_db.schemas.study_vocabulary_publication import (
    StudyVocabularyPublication,
    StudyVocabularyPublicationResult,
)
from endoreg_db.services.studies.vocabulary import (
    effective_vocabulary_digest,
    vocabulary_state,
)

__all__ = [
    "StudyVocabularyPublication",
    "StudyVocabularyPublicationResult",
    "effective_vocabulary_digest",
    "receive_vocabulary",
]


class VocabularyConflict(ValueError):
    """The authenticated peer cannot replace the current scoped publication."""


@transaction.atomic
def receive_vocabulary(
    publisher: NetworkNode, publication: StudyVocabularyPublication
) -> StudyVocabularyPublicationResult:
    if publisher.node_key != publication.source_node_key:
        raise VocabularyConflict("Publisher mismatch")
    if (
        effective_vocabulary_digest(publication.vocabulary)
        != publication.effective_digest
    ):
        raise VocabularyConflict("Vocabulary baseline mismatch")
    # Two publishers may race before a cohort or its first receipt exists.
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                [int.from_bytes(publication.cohort_uuid.bytes[:8], signed=True)],
            )
    cohort = (
        StudyCohort.objects.select_related("study")
        .select_for_update(of=("self",))
        .filter(definition_uuid=publication.cohort_uuid)
        .first()
    )
    if (
        cohort
        and (cohort.study.uuid if cohort.study else None) != publication.study_uuid
    ):
        raise VocabularyConflict("Different study identity")
    prior = (
        StudyVocabularyReceipt.objects.filter(cohort_uuid=publication.cohort_uuid)
        .select_related("publisher")
        .order_by("-revision")
        .first()
    )
    revision = datetime.fromisoformat(publication.revision)
    digest = publication.digest
    if prior:
        previous = prior.validated_publication()
        if (
            previous.source_node_key != publisher.node_key
            or previous.study_uuid != publication.study_uuid
            or revision < prior.revision
            or (revision == prior.revision and prior.digest != digest)
        ):
            raise VocabularyConflict("Stale or conflicting publication")
    unchanged = prior is not None and prior.digest == digest
    if not unchanged:
        StudyVocabularyReceipt.objects.create(
            publisher=publisher,
            cohort_uuid=publication.cohort_uuid,
            revision=revision,
            digest=digest,
            payload=publication.model_dump(mode="json"),
        )
    state = vocabulary_state(cohort) if cohort else None
    if state is None:
        status = "pending"
    elif state.conflicts:
        status = "review"
    elif state.rejected:
        status = "rejected"
    else:
        status = "unchanged" if unchanged else "applied"
    return StudyVocabularyPublicationResult(
        study_uuid=publication.study_uuid,
        cohort_uuid=publication.cohort_uuid,
        revision=publication.revision,
        digest=digest,
        status=status,
    )
