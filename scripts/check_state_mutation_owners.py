"""Check lifecycle, lease, retry and publication writers against reviewed policy.

Literal ORM and SQL writes, including saves through simple local aliases,
are subject to review. See docs/state_mutation_ownership.md for limitations.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
import re
import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OWNERS = PROJECT_ROOT / "quality" / "state_mutation_owners.yml"
SCANNED_PACKAGE = "endoreg_db"
MEDIA_FLAGS = frozenset(
    [
        "anonymization_validated",
        "anonymized",
        "frame_annotations_generated",
        "frames_extracted",
        "frames_initialized",
        "initial_prediction_completed",
        "lvs_created",
        "outside_segments_removed",
        "pdf_meta_extracted",
        "processing_error",
        "processing_started",
        "ready_for_export",
        "segment_annotations_created",
        "segment_annotations_validated",
        "sensitive_meta_processed",
        "text_meta_extracted",
        "video_meta_extracted",
        "was_created",
    ]
)
AUTHORITY_FIELDS = frozenset(
    """
    owner owner_id attempt_id claim_token fencing_token heartbeat_at lease_expires_at
    operation_owner operation_fencing_token operation_heartbeat_at operation_lease_expires_at
    processing_lease_owner processing_fencing_token processing_heartbeat_at processing_lease_expires_at
    cleanup_fencing_token attempt_count retry_count next_retry_at finished_at completed_at cancelled_at
    artifact_paths artifact_reference artifact_key
""".split()
)
WATCHED_FIELD = re.compile(
    r"^(?:(?:\w+_)?(?:status|state)|failure_class|"
    + "|".join(sorted(MEDIA_FLAGS | AUTHORITY_FIELDS))
    + r")$"
)


class WriterKind(StrEnum):
    """Reviewed safety level of one module's writes to a state machine."""

    # The only writer of the field: locks the row and asks a native table.
    NATIVE_SINGLE_WRITER = "native_single_writer"
    # Writes under a row lock after native transition validation.
    NATIVE_VALIDATED = "native_validated"
    # Model method that only its owning locked lifecycle service calls.
    MODEL_TRANSITION_METHOD = "model_transition_method"
    # Writes under a row lock or conditional update with Python-only checks.
    LOCKED = "locked"
    # Assigns a foreign key to a state row; no status value changes.
    STATE_RELATION = "state_relation"
    # Status recorded on a result, report, metric or exception object.
    RESULT_RECORD = "result_record"
    # Direct write without verified lock and native validation; pending review.
    UNREVIEWED = "unreviewed"


class StateWriter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(pattern=rf"^{SCANNED_PACKAGE}/.+\.py$")
    fields: tuple[str, ...] = Field(min_length=1)
    machine: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    kind: WriterKind
    # For native single writers: the only functions allowed to write the fields.
    functions: tuple[str, ...] = ()
    note: str = ""
    save_only: bool = False
    decision: str = ""

    @model_validator(mode="after")
    def _fields_are_watched(self) -> StateWriter:
        unwatched = [field for field in self.fields if not WATCHED_FIELD.match(field)]
        if unwatched:
            raise ValueError(f"{self.path}: fields are not watched: {unwatched}")
        if (self.kind is WriterKind.NATIVE_SINGLE_WRITER) != bool(self.functions):
            raise ValueError(
                f"{self.path}: native single writers, and only they, name their functions"
            )
        if (
            self.save_only or AUTHORITY_FIELDS.intersection(self.fields)
        ) and not self.decision.strip():
            raise ValueError(
                f"{self.path}: name the decision responsible for these writes"
            )
        return self


class StateMutationOwners(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    writers: tuple[StateWriter, ...]

    @model_validator(mode="after")
    def _each_write_has_one_owner(self) -> StateMutationOwners:
        seen: set[tuple[str, str]] = set()
        for writer in self.writers:
            for field in writer.fields:
                key = (writer.path, field)
                if key in seen:
                    raise ValueError(f"{writer.path}: field {field} is listed twice")
                seen.add(key)
        return self

    def owner_of(self) -> dict[tuple[str, str], StateWriter]:
        return {
            (writer.path, field): writer
            for writer in self.writers
            for field in writer.fields
        }


@dataclass(frozen=True, slots=True)
class StateWrite:
    path: str
    field: str
    line: int
    function: str = "<module>"
    save: bool = False


@dataclass(frozen=True, slots=True)
class OwnershipReport:
    unlisted: tuple[StateWrite, ...]
    stale: tuple[tuple[str, str], ...]
    shared_single_writer: tuple[str, ...]
    outside_writer_function: tuple[StateWrite, ...] = ()

    @property
    def clean(self) -> bool:
        return not (
            self.unlisted
            or self.stale
            or self.shared_single_writer
            or self.outside_writer_function
        )


def load_owners(path: Path = DEFAULT_OWNERS) -> StateMutationOwners:
    return StateMutationOwners.model_validate(
        yaml.safe_load(path.read_text(encoding="utf-8"))
    )


def _target_fields(target: ast.expr) -> Iterator[str]:
    match target:
        case ast.Attribute(attr=attr):
            yield attr
        case ast.Tuple(elts=elements) | ast.List(elts=elements):
            for element in elements:
                yield from _target_fields(element)
        case _:
            return


def _literals(node: ast.expr, aliases: dict[str, ast.expr]) -> Iterator[str]:
    if isinstance(node, ast.Name) and node.id in aliases:
        yield from _literals(
            aliases[node.id], {k: v for k, v in aliases.items() if k != node.id}
        )
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for item in node.elts:
            yield from _literals(item, aliases)
    elif isinstance(node, ast.Dict):
        for key in node.keys:
            if key is not None:
                yield from _literals(key, aliases)


def _written_fields(node: ast.AST, aliases: dict[str, ast.expr]) -> Iterator[str]:
    match node:
        case ast.Assign(targets=targets):
            for target in targets:
                yield from _target_fields(target)
        case ast.AnnAssign(target=target, value=value) if value is not None:
            yield from _target_fields(target)
        case ast.AugAssign(target=target):
            yield from _target_fields(target)
        case ast.Call(func=ast.Name(id="setattr"), args=[_, name, *_]):
            yield from _literals(name, aliases)
        case ast.Call(
            func=ast.Name(
                id="_finish_model_training_run" | "_update_model_training_run"
            ),
            keywords=keywords,
        ):
            yield from (keyword.arg for keyword in keywords if keyword.arg)
        case ast.Call(func=ast.Attribute(attr=method), args=args, keywords=keywords):
            if method == "update":
                for keyword in keywords:
                    if keyword.arg:
                        yield keyword.arg
                    else:
                        yield from _literals(keyword.value, aliases)
            elif method in {"save", "bulk_update"}:
                if method == "bulk_update" and len(args) > 1:
                    yield from _literals(args[1], aliases)
                for keyword in keywords:
                    if keyword.arg == (
                        "fields" if method == "bulk_update" else "update_fields"
                    ):
                        yield from _literals(keyword.value, aliases)
            elif method in {"execute", "executemany", "raw"} and args:
                for sql in _literals(args[0], aliases):
                    for clause in re.findall(
                        r"(?is)\bupdate\b[^;]*?\bset\b(.*?)(?=\bwhere\b|\breturning\b|;|$)",
                        sql,
                    ):
                        yield from re.findall(
                            r'(?i)(?:^|,)\s*"?([a-z_]\w*)"?\s*=', clause.lower()
                        )

        case _:
            return


def scan_source(path: str, source: str) -> list[StateWrite]:
    """Return every watched field write in one module's source."""
    writes: list[StateWrite] = []

    def visit(node: ast.AST, function: str, aliases: dict[str, ast.expr]) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
            aliases = aliases.copy()
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            ):
                if isinstance(target, ast.Name):
                    aliases[target.id] = node.value
        # The guarded service iterates a validated mapping. Attribute names are
        # dynamic only here. Literal flag writes elsewhere are always scanned.
        if (
            path == "endoreg_db/services/media/state.py"
            and function == "_apply_media_state"
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and len(node.args) == 3
            and isinstance(node.args[1], ast.Name)
            and node.args[1].id == "name"
        ):
            writes.extend(
                StateWrite(path=path, field=name, line=node.lineno, function=function)
                for name in sorted(MEDIA_FLAGS)
            )
        writes.extend(
            StateWrite(
                path=path,
                field=field,
                line=getattr(node, "lineno", 0),
                function=function,
                save=isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "save",
            )
            for field in _written_fields(node, aliases)
            if WATCHED_FIELD.match(field)
        )
        for child in ast.iter_child_nodes(node):
            visit(child, function, aliases)

    visit(ast.parse(source, filename=path), "<module>", {})
    return writes


def discover_state_writes(root: Path = PROJECT_ROOT) -> list[StateWrite]:
    writes: list[StateWrite] = []
    for module in sorted((root / SCANNED_PACKAGE).rglob("*.py")):
        if "migrations" in module.parts:
            continue
        relative = module.relative_to(root).as_posix()
        writes.extend(scan_source(relative, module.read_text(encoding="utf-8")))
    return writes


def compare_ownership(
    writes: list[StateWrite], owners: StateMutationOwners
) -> OwnershipReport:
    owner_of = owners.owner_of()
    discovered = {(write.path, write.field) for write in writes}
    unlisted = tuple(
        write for write in writes if (write.path, write.field) not in owner_of
    )
    stale = tuple(sorted(owner_of.keys() - discovered))
    outside = tuple(
        write
        for write in writes
        if (owner := owner_of.get((write.path, write.field))) is not None
        and (
            (owner.functions and write.function not in owner.functions)
            or (owner.save_only and not write.save)
        )
    )
    return OwnershipReport(
        unlisted=unlisted,
        stale=stale,
        shared_single_writer=_single_writer_conflicts(owner_of),
        outside_writer_function=outside,
    )


def _single_writer_conflicts(
    owner_of: Mapping[tuple[str, str], StateWriter],
) -> tuple[str, ...]:
    """A field with a native single writer may only share it with model methods."""
    by_field: defaultdict[tuple[str, str], list[StateWriter]] = defaultdict(list)
    for (_, field), writer in owner_of.items():
        by_field[(writer.machine, field)].append(writer)
    conflicts: list[str] = []
    for (machine, field), writers in sorted(by_field.items()):
        singles = [w.path for w in writers if w.kind is WriterKind.NATIVE_SINGLE_WRITER]
        others = [
            w.path
            for w in writers
            if not w.save_only
            and w.kind
            not in {WriterKind.NATIVE_SINGLE_WRITER, WriterKind.MODEL_TRANSITION_METHOD}
        ]
        if singles and (len(singles) > 1 or others):
            conflicts.append(
                f"{machine}.{field}: native single writer {singles} shared with {others}"
            )
    return tuple(conflicts)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check that every status/state write has a reviewed owner."
    )
    parser.add_argument("--owners", type=Path, default=DEFAULT_OWNERS)
    args = parser.parse_args()

    owners = load_owners(args.owners)
    report = compare_ownership(discover_state_writes(), owners)
    for write in report.unlisted:
        print(
            f"{write.path}:{write.line}: unlisted write to '{write.field}'; "
            f"review it and add it to {DEFAULT_OWNERS.relative_to(PROJECT_ROOT)}"
        )
    for path, field in report.stale:
        print(f"{path}: listed write to '{field}' no longer exists; remove it")
    for problem in report.shared_single_writer:
        print(problem)
    for write in report.outside_writer_function:
        print(
            f"{write.path}:{write.line}: '{write.field}' written in "
            f"{write.function}, outside its authorized write mechanism or functions"
        )
    if not report.clean:
        return 1
    counts: dict[WriterKind, int] = defaultdict(int)
    for writer in owners.writers:
        counts[writer.kind] += 1
    summary = ", ".join(f"{kind.value}={counts[kind]}" for kind in WriterKind)
    print(f"State mutation owners clean: {summary}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
