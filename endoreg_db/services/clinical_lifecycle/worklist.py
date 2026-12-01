"""Read model of the clinical workflow for lx-annotate.

Wire shape: lx-annotate ``docs/guides/media-workflow-frontend-contract.md``
(media_workflow_state_machine/persistence_and_api). Every decision comes from
the reducer and the evidence guard; this module only describes the result.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from lx_dtypes.models.contracts.media_workflow import WorklistStage
from lx_dtypes.models.contracts.media_workflow_api import StageCount, StageCounts

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile

from .facts import report_record_facts, video_record_facts
from .persistence import (
    WorkflowStateDriftError,
    resolve_workflow_state,
    stored_workflow_rows,
)
from .state_machine import (
    AnnotationStage,
    ClinicalLifecycleEvent,
    ClinicalLifecycleInvariantError,
    ClinicalRecordFacts,
    ClinicalRecordKind,
    ClinicalRecordState,
    PrivacyStage,
    ReleaseStage,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WorklistStageCounts:
    """Contract stage rows plus the records no stage may be assigned to.

    ``unmappable`` is part of the endoreg_db wire shape of
    ``workflow/stages/`` but not of the lx-dtypes ``StageCounts`` model.
    """

    stages: StageCounts
    unmappable: int

    def __post_init__(self) -> None:
        if self.unmappable < 0:
            raise ValueError("unmappable must not be negative")


def allowed_events(
    state: ClinicalRecordState, facts: ClinicalRecordFacts
) -> tuple[ClinicalLifecycleEvent, ...]:
    """Events the reducer and the evidence guard accept in ``state``.

    This is not a list of events a person may trigger.
    """
    tokens = native.clinical_workflow_allowed_events(
        state.privacy,
        state.annotation,
        state.release,
        facts,
        facts.kind is ClinicalRecordKind.REPORT,
    )
    return tuple(map(ClinicalLifecycleEvent, tokens))


def stage_counts(
    videos: Iterable[VideoFile], reports: Iterable[RawPdfFile]
) -> WorklistStageCounts:
    """Worklist counts over already center-scoped records.

    Each record resolves through ``resolve_workflow_state``. Records whose
    facts violate lifecycle invariants, or whose stored row disagrees with
    them, are counted as ``unmappable`` and logged, never assigned a stage.
    """

    def resolved_states() -> Iterator[
        tuple[PrivacyStage, AnnotationStage, ReleaseStage, bool] | None
    ]:
        groups = (
            (ClinicalRecordKind.VIDEO, list(videos)),
            (ClinicalRecordKind.REPORT, list(reports)),
        )
        for kind, records in groups:
            rows = stored_workflow_rows(kind, [int(record.pk) for record in records])
            for record in records:
                facts = (
                    video_record_facts(record)
                    if isinstance(record, VideoFile)
                    else report_record_facts(record)
                )
                try:
                    state = resolve_workflow_state(
                        kind, int(record.pk), facts, rows.get(int(record.pk))
                    ).state
                except WorkflowStateDriftError:
                    # resolve_workflow_state already emitted the structured event.
                    yield None
                except ClinicalLifecycleInvariantError as exc:
                    logger.warning(
                        "clinical workflow record unmappable: kind=%s id=%s violations=%s",
                        kind.value,
                        record.pk,
                        ",".join(violation.value for violation in exc.violations),
                    )
                    yield None
                else:
                    yield (
                        state.privacy,
                        state.annotation,
                        state.release,
                        kind is ClinicalRecordKind.VIDEO,
                    )

    validate, annotate, approve_export, unmappable = (
        native.clinical_workflow_stage_totals(resolved_states())
    )
    totals = {
        WorklistStage.VALIDATE: validate,
        WorklistStage.ANNOTATE: annotate,
        WorklistStage.APPROVE_EXPORT: approve_export,
    }
    stages = StageCounts(
        stages=tuple(
            StageCount(stage=stage, count=totals[stage][0], transient=totals[stage][1])
            for stage in WorklistStage
        )
    )
    return WorklistStageCounts(stages=stages, unmappable=unmappable)
