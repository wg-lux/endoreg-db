"""Resolve the shared vocabulary or an explicitly requested, owned cohort."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count, QuerySet
from lx_dtypes.models.contracts.cohort_definition import CohortFilters
from lx_dtypes.models.contracts.study_metadata import StudyMetadata
from lx_dtypes.models.contracts.study_vocabulary import (
    StudyVocabulary,
    StudyVocabularyConflict,
    StudyVocabularyOverrides,
    vocabulary_conflicts,
)
from lx_dtypes.models.interface.study_vocabulary import (
    load_study_vocabulary,
    parse_study_vocabulary_overrides,
)
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from endoreg_db.authz.policy import satisfies
from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import StudyVocabularyReceipt
from endoreg_db.schemas.study_vocabulary_publication import review_digest
from endoreg_db.utils.hashs import get_bytes_hash

MAX_VOCABULARY_BYTES = 1_048_576


def read_study_vocabulary_bytes(path: Path) -> bytes:
    """Read a bounded regular file. The caller must enforce location and digest."""
    if (
        not path.is_absolute()
        or path.is_relative_to("/nix/store")
        or ".." in path.parts
    ):
        raise ValueError("Invalid vocabulary location")
    # Open each component relative to its verified parent. No link may redirect a read.
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            parent = directory
            directory = os.open(component, flags, dir_fd=parent)
            os.close(parent)
        with open(
            path.name,
            "rb",
            opener=lambda name, mode: os.open(
                name, mode | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            ),
        ) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Expected a regular file")
            raw = stream.read(MAX_VOCABULARY_BYTES + 1)
    finally:
        os.close(directory)
    if len(raw) > MAX_VOCABULARY_BYTES:
        raise ValueError("Invalid vocabulary size")
    return raw


def _read_pinned_overrides(path: Path) -> StudyVocabularyOverrides:
    root = getattr(settings, "LX_DTYPES_TERMINOLOGY_IMPORT_ROOT", None)
    if not root or path.parent != Path(root):
        raise ValueError("Invalid vocabulary location")
    raw = read_study_vocabulary_bytes(path)
    if path.name != f"lux-{get_bytes_hash(raw)}.yml":
        raise ValueError("Invalid vocabulary identity")
    return parse_study_vocabulary_overrides(raw.decode("utf-8"))


def deployment_vocabulary() -> StudyVocabularyOverrides | None:
    path = getattr(settings, "LX_DTYPES_STUDY_VOCABULARY_PATH", None)
    if path is None or path == "":
        return None
    try:
        return _read_pinned_overrides(Path(path))
    except (OSError, ValueError, TypeError):
        raise ImproperlyConfigured(
            "Pinned study vocabulary is unavailable or invalid."
        ) from None


def host_study_vocabulary(
    overrides: StudyVocabularyOverrides | None = None,
) -> StudyVocabulary:
    return load_study_vocabulary(overrides, deployment=deployment_vocabulary())


def effective_vocabulary_digest(overrides: StudyVocabularyOverrides) -> str:
    return review_digest(host_study_vocabulary(overrides).model_dump(mode="json"))


@dataclass(frozen=True)
class VocabularyState:
    metadata: StudyMetadata
    receipt: StudyVocabularyReceipt | None
    conflicts: list[StudyVocabularyConflict]
    managed: bool = False
    rejected: bool = False


def _local_definition(cohort: StudyCohort) -> tuple[CohortFilters, StudyMetadata]:
    from endoreg_db.services.studies.vocabulary_impact import project_live_definition

    return project_live_definition(
        cohort,
        CohortFilters.model_validate(cohort.filters),
        StudyMetadata.model_validate(cohort.study_metadata),
    )


def effective_cohort_filters(cohort: StudyCohort) -> CohortFilters:
    return _local_definition(cohort)[0]


def vocabulary_state(cohort: StudyCohort) -> VocabularyState:
    """Replay additions and reviewed changes, keeping local choices during review."""
    _, metadata = _local_definition(cohort)
    state = VocabularyState(metadata, None, [])
    managed = False
    history = (
        StudyVocabularyReceipt.objects.filter(cohort_uuid=cohort.definition_uuid)
        .select_related("publisher", "resolution")
        .order_by("revision")
    )
    for receipt in history:
        publication = receipt.validated_publication()
        if publication.study_uuid != (cohort.study.uuid if cohort.study else None):
            continue
        resolution = getattr(receipt, "resolution", None)
        if resolution is not None:
            if resolution.cohort_id != cohort.pk:
                raise ValidationError(
                    "Published vocabulary decision belongs to another cohort."
                )
            if all(d.action == "reject" for d in resolution.validated_decisions()):
                state = VocabularyState(
                    metadata, receipt, [], managed=managed, rejected=True
                )
                continue
        if (
            effective_vocabulary_digest(publication.vocabulary)
            != publication.effective_digest
        ):
            raise ValidationError(
                "Published vocabulary conflicts with current host choices."
            )
        if resolution is not None:
            effective = resolution.effective_vocabulary
        else:
            conflicts = vocabulary_conflicts(
                host_study_vocabulary(metadata.vocabulary),
                host_study_vocabulary(publication.vocabulary),
            )
            if conflicts:
                state = VocabularyState(metadata, receipt, conflicts, managed=True)
                continue
            effective = publication.vocabulary
        metadata = StudyMetadata.model_validate(
            {**metadata.model_dump(mode="json"), "vocabulary": effective}
        )
        managed = True
        state = VocabularyState(metadata, receipt, [], managed=True)
    return state


def has_published_vocabulary(cohort: StudyCohort) -> bool:
    return vocabulary_state(cohort).managed


def metadata_with_source(cohort: StudyCohort) -> tuple[StudyMetadata, bool]:
    state = vocabulary_state(cohort)
    return state.metadata, state.managed


def cohort_metadata(cohort: StudyCohort) -> StudyMetadata:
    return metadata_with_source(cohort)[0]


def owned_cohort_metadata(owner_id: int, cohort_id: int) -> StudyMetadata:
    try:
        cohort = StudyCohort.objects.select_related("study").get(
            pk=cohort_id, created_by_id=owner_id
        )
    except StudyCohort.DoesNotExist as error:
        raise PermissionError("Cohort access denied") from error
    return cohort_metadata(cohort)


def request_study_vocabulary(request: Request | None) -> StudyVocabulary:
    if request is None or "cohort_id" not in request.query_params:
        return host_study_vocabulary()
    values = request.query_params.getlist("cohort_id")
    if (
        len(values) != 1
        or not values[0].isascii()
        or not values[0].isdecimal()
        or len(values[0]) > 19
        or not 0 < int(values[0]) < 2**63
    ):
        raise ValidationError({"cohort_id": "Expected one positive cohort ID."})
    user = cast(User, request.user)
    if (
        not user.is_authenticated
        or not user.is_active
        or (
            not bool(getattr(user, "is_superuser", False))
            and not satisfies(
                set(Group.objects.filter(user=user).values_list("name", flat=True)),
                "patient:read",
            )
        )
    ):
        raise PermissionDenied("Cohort access denied.")
    try:
        metadata = owned_cohort_metadata(user.pk, int(values[0]))
    except PermissionError as error:
        raise PermissionDenied("Cohort access denied.") from error
    vocabulary = host_study_vocabulary(metadata.vocabulary)
    if "gender" in metadata.vocabulary:
        # A study can enable existing names but cannot provision global reference rows.
        baseline = host_study_vocabulary()
        available = {
            entry.value for entry in baseline.groups["gender"] if entry.selectable
        }
        available.update(selectable_genders(vocabulary).values_list("name", flat=True))
        for entry in vocabulary.groups["gender"]:
            if entry.value not in available:
                entry.selectable = False
    return vocabulary


def selectable_genders(vocabulary: StudyVocabulary) -> QuerySet[Gender]:
    """Table imports use an exact name lookup, so ambiguous rows are ineligible."""
    names = [entry.value for entry in vocabulary.groups["gender"] if entry.selectable]
    unique_names = (
        Gender.objects.filter(name__in=names)
        .values("name")
        .annotate(matches=Count("pk"))
        .filter(matches=1)
        .values("name")
    )
    return Gender.objects.filter(name__in=unique_names).order_by("name")
