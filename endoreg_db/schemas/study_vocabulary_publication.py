"""Portable vocabulary-only node exchange. Never serialize a whole study."""

import json
from datetime import UTC, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from lx_dtypes.models.contracts.study_vocabulary import (
    StudyVocabularyDecision,
    StudyVocabularyOverrides,
    load_study_vocabulary,
)
from lx_dtypes.models.model import FrozenContractModel
from pydantic import Field, field_validator, model_validator

from endoreg_db.utils.hashs import get_bytes_hash

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class _PublicationIdentity(FrozenContractModel):
    cohort_uuid: UUID = Field(strict=False)
    study_uuid: UUID | None = Field(default=None, strict=False)
    revision: str

    @field_validator("revision")
    @classmethod
    def utc_revision(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo != UTC or parsed.isoformat() != value:
            raise ValueError("Expected a canonical UTC revision")
        return value


class StudyVocabularyPublication(_PublicationIdentity):
    schema_version: Literal["1.0"] = "1.0"
    source_node_key: str = Field(min_length=1, max_length=255, pattern=r"^\S+$")
    effective_digest: Digest
    vocabulary: StudyVocabularyOverrides

    @field_validator("vocabulary")
    @classmethod
    def stable_group_order(
        cls, value: StudyVocabularyOverrides
    ) -> StudyVocabularyOverrides:
        load_study_vocabulary(value)
        # PostgreSQL JSONB does not preserve mapping order. Lists remain ordered.
        return dict(sorted(value.items()))

    @property
    def digest(self) -> str:
        return get_bytes_hash(self.model_dump_json().encode())


class StudyVocabularyPublicationResult(_PublicationIdentity):
    status: Literal["applied", "pending", "unchanged", "review", "rejected"]
    digest: Digest


def review_digest(payload: object) -> str:
    return get_bytes_hash(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    )


class VocabularyImpact(FrozenContractModel):
    count: int = Field(ge=0)
    cross_study_count: int = Field(ge=0)
    can_apply: bool
    snapshot_digest: Digest


class VocabularyDecisions(FrozenContractModel):
    decisions: list[StudyVocabularyDecision] = Field(min_length=1)
    dataset_mode: Literal["per_study", "in_place", "replace"] | None = None

    @model_validator(mode="after")
    def explicit_strategy(self) -> Self:
        if len({(d.group, d.value) for d in self.decisions}) != len(self.decisions):
            raise ValueError("Duplicate vocabulary decision")
        if any(d.action != "reject" for d in self.decisions) != (
            self.dataset_mode is not None
        ):
            raise ValueError("Choose a dataset strategy exactly when applying changes")
        return self


class VocabularyReviewRequest(VocabularyDecisions):
    id: int = Field(gt=-(2**63), lt=2**63)
    digest: Digest
    snapshot_digest: Digest
