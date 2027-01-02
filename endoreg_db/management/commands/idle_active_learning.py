"""Run one staged review request when the configured workers and frontend are idle."""

from importlib import import_module
from pathlib import Path
from typing import Annotated, Literal, cast

from celery import current_app
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from endoreg_db.management.commands.select_active_learning_candidates import (
    read_bounded,
)
from endoreg_db.models import ModelMeta, RawPdfFile
from endoreg_db.models.metadata.model_meta import ModelMetaManager
from endoreg_db.services.reports.concept_embeddings import anonymized_report_hash
from endoreg_db.services.reports.finding_ner import (
    FindingNerCandidate,
    finding_ner_candidates,
)
from endoreg_db.utils.file_operations import atomic_create_file
from endoreg_db.utils.paths import (
    ensure_within_runtime_root,
    get_report_embedding_model_path,
)


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    output_json: Path


class Imaging(ReviewRequest):
    kind: Literal["imaging"]
    dataset_id: int = Field(gt=0)
    model_name: str = Field(min_length=1)
    metadata_name: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    candidates_json: Path
    config_yaml: Path


class Ner(ReviewRequest):
    kind: Literal["ner"]
    center_id: int = Field(gt=0)
    report_id: int = Field(gt=0)
    package: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]*$")
    revision: str = Field(min_length=1)
    budget: int = Field(gt=0, le=256)


REQUEST: TypeAdapter[Imaging | Ner] = TypeAdapter(
    Annotated[Imaging | Ner, Field(discriminator="kind")]
)


def _idle(workers: list[str], wait_seconds: int) -> bool:
    native = import_module("lx_ai_core._native")

    if not hasattr(native, "wait_for_idle_selection"):
        raise CommandError("Rebuild lx-ai-core with native idle selection support.")
    directory = getattr(settings, "LX_ANNOTATE_REQUEST_THROTTLE_DIRECTORY", None)
    if not directory:
        raise CommandError("Idle selection requires the frontend request throttle.")
    inspector = current_app.control.inspect(destination=workers, timeout=2.0)

    def inspect_workers() -> list[dict[str, int] | None]:
        snapshots: list[dict[str, int] | None] = []
        for read in (inspector.active, inspector.reserved, inspector.scheduled):
            reply = read()
            snapshots.append(
                None
                if reply is None
                else {node: len(tasks) for node, tasks in reply.items()}
            )
        return snapshots

    return cast(
        bool,
        native.wait_for_idle_selection(
            Path(directory) / "activity.lock", workers, inspect_workers, wait_seconds
        ),
    )


def _rank_ner(request: Ner) -> bytes:
    import json

    import spacy

    scope = RawPdfFile.objects.filter(pk=request.report_id, center_id=request.center_id)
    report = scope.select_related("state").get()
    digest = anonymized_report_hash(report)
    candidates = finding_ner_candidates(scope)
    if request.package == "provisioned":
        nlp = spacy.load(get_report_embedding_model_path())
    elif spacy.util.is_package(request.package):
        nlp = spacy.load(request.package)
    else:
        raise ValueError("Expected an installed spaCy model package")
    if nlp.meta["version"] != request.revision or not nlp.has_pipe("ner"):
        raise ValueError("NER pipeline or revision mismatch")
    labels = set(nlp.pipe_labels["ner"])
    if any(
        item.label not in labels or item.capture.source_hash != digest
        for item in candidates
    ):
        raise ValueError("NER vocabulary or report revision mismatch")
    predicted = {
        (ent.start_char, ent.end_char, ent.label_)
        for ent in nlp(report.anonymized_text).ents
    }

    def agrees(item: FindingNerCandidate) -> bool:
        return (item.capture.start, item.capture.end, item.label) in predicted

    ranked = sorted(candidates, key=agrees)[: request.budget]
    return json.dumps(
        {
            "review_status": "pending_human_review",
            "package": request.package,
            "revision": request.revision,
            "source_hash": digest,
            "selected": [
                dict(
                    label=item.label,
                    capture=item.capture.model_dump(mode="json"),
                    model_agrees=agrees(item),
                )
                for item in ranked
            ],
        }
    ).encode()


class Command(BaseCommand):
    help = "Process a single staged imaging or NER review request. Busy workers defer the request."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--request", required=True, type=Path)
        parser.add_argument("--wait-seconds", type=int, default=0)
        parser.add_argument("--worker", action="append", required=True)

    def handle(self, *args: object, **options: object) -> None:
        try:
            root = Path(settings.MODEL_TRAINING_STAGING_ROOT).resolve(strict=True)
            path = (root / cast(Path, options["request"])).resolve(strict=True)
            if path.parent != root:
                raise CommandError(
                    "Request must be directly under the training staging root."
                )
            request = REQUEST.validate_json(read_bounded(path, 65536))
            destination = ensure_within_runtime_root(request.output_json)
            if destination.exists():
                raise CommandError("Review destination already exists.")
            wait_seconds = cast(int, options["wait_seconds"])
            if not 0 <= wait_seconds <= 86400:
                raise CommandError("Wait must be between zero and 86400 seconds.")
            if not _idle(cast(list[str], options["worker"]), wait_seconds):
                self.stdout.write("Deferred while foreground work is active.")
                return
            if isinstance(request, Imaging):
                meta = cast(ModelMetaManager, ModelMeta.objects).get_by_natural_key(
                    request.metadata_name, request.model_version, request.model_name
                )
                call_command(
                    "select_active_learning_candidates",
                    dataset_id=request.dataset_id,
                    model_meta_id=meta.pk,
                    weight_segments=True,
                    candidates_json=ensure_within_runtime_root(request.candidates_json),
                    config_yaml=ensure_within_runtime_root(request.config_yaml),
                    output_json=destination,
                    stdout=self.stdout,
                )
            else:
                payload = _rank_ner(request)
                atomic_create_file(
                    destination=destination,
                    content=[payload],
                    required_bytes=len(payload),
                    file_mode=0o600,
                    dir_mode=0o700,
                )
                self.stdout.write("NER review shortlist written.")
        except (ValueError, RuntimeError, OSError, ObjectDoesNotExist) as exc:
            raise CommandError(
                "Idle review failed. Check staging, worker visibility and model scope."
            ) from exc
