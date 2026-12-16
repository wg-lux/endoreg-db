from __future__ import annotations
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.env import (
    get_media_url,
    get_protected_media_root,
    get_protected_media_url,
)

from endoreg_db.utils.paths import (
    get_runtime_paths,
    ensure_within_protected_media_root,
    ensure_within_storage_root,
    ensure_within_runtime_root,
)
from endoreg_db.utils.rust_backend import has_native_capability


@dataclass(frozen=True)
class ReadinessIssue:
    severity: str
    code: str
    message: str
    path: str | None = None


def _check_directory_access(path: Path, *, code_prefix: str) -> list[ReadinessIssue]:
    resolved = path.resolve()
    return [
        ReadinessIssue(
            severity="critical",
            code=f"{code_prefix}_{suffix}",
            message=f"{message}: {resolved}",
            path=str(resolved),
        )
        for suffix, message in native.runtime_directory_access_issues(
            os.fsencode(resolved)
        )
    ]


def _check_protected_media_contract() -> list[ReadinessIssue]:
    protected_media_url = get_protected_media_url()
    media_url = get_media_url()
    protected_media_root = get_protected_media_root().resolve()
    root_matches_storage = protected_media_root == get_runtime_paths().storage
    try:
        ensure_within_protected_media_root(protected_media_root)
    except ValueError:
        root_within_storage = False
    else:
        root_within_storage = True
    return [
        ReadinessIssue(severity="critical", code=code, message=message, path=path)
        for code, message, path in native.protected_media_readiness_issues(
            str(protected_media_root),
            protected_media_url,
            media_url,
            root_matches_storage,
            root_within_storage,
        )
    ]


def _check_report_native_snapshot_contract() -> list[ReadinessIssue]:
    if not bool(getattr(settings, "REPORT_IMPORT_REQUIRE_NATIVE_SNAPSHOT", False)):
        return []
    if has_native_capability(
        "report_source_snapshot",
        "report_source_snapshot_v1",
    ):
        return []
    return [
        ReadinessIssue(
            severity="critical",
            code="report_native_snapshot_unavailable",
            message=(
                "The production report-import profile requires native capability "
                "report_source_snapshot_v1, but the loaded extension does not "
                "advertise it."
            ),
        )
    ]


def _public_static_roots() -> Iterator[tuple[str, Path]]:
    for name in ("STATIC_ROOT", "WHITENOISE_ROOT"):
        root = getattr(settings, name, None)
        if root:
            yield name, Path(root).resolve()

    # Django accepts both bare directories and (URL prefix, directory) pairs.
    sources: list[str | Path | tuple[str, str | Path]] = getattr(
        settings, "STATICFILES_DIRS", []
    )
    for source in sources:
        directory = source[1] if isinstance(source, (tuple, list)) else source
        yield "STATICFILES_DIRS", Path(directory).resolve()


def check_static_media_separation() -> list[ReadinessIssue]:
    """Keep clinical directories out of public static collection and serving."""
    issues: list[ReadinessIssue] = []
    paths = get_runtime_paths()

    protected = (
        paths.storage,
        paths.import_dir,
        paths.export_dir,
        paths.quarantine,
        paths.migration_staging,
        paths.logs,
    )
    private_roots = tuple(root.resolve() for root in protected)
    for setting, public in _public_static_roots():
        if any(
            public.is_relative_to(private) or private.is_relative_to(public)
            for private in private_roots
        ):
            issues.append(
                ReadinessIssue(
                    severity="critical",
                    code="static_media_overlap",
                    message=f"{setting} must be separate from protected runtime directories.",
                )
            )

    return issues


def _check_runtime_topology_contract() -> list[ReadinessIssue]:
    issues = check_static_media_separation()
    paths = get_runtime_paths()
    runtime_paths = {
        "runtime_root": paths.runtime_root,
        "storage_root": paths.storage,
        "terminology_root": paths.terminology,
        "watcher_video_drop": paths.watcher_video_drop,
        "watcher_report_drop": paths.watcher_report_drop,
        "watcher_preanonymized_drop": paths.watcher_preanonymized_drop,
    }

    for label, path in runtime_paths.items():
        try:
            ensure_within_runtime_root(path)
        except ValueError as exc:
            issues.append(
                ReadinessIssue(
                    severity="critical",
                    code=f"{label}_outside_runtime_root",
                    message=str(exc),
                    path=str(path.resolve()),
                )
            )

    storage_paths = {
        "storage_root": paths.storage,
        "streamable_video_root": paths.streamable_videos_root,
        "streamable_raw_root": paths.streamable_videos_raw_media,
        "streamable_processed_root": paths.streamable_videos_processed_media,
    }

    for label, path in storage_paths.items():
        try:
            ensure_within_storage_root(path)
        except ValueError as exc:
            issues.append(
                ReadinessIssue(
                    severity="critical",
                    code=f"{label}_outside_storage_root",
                    message=str(exc),
                    path=str(path.resolve()),
                )
            )

    return issues


def check_environment_readiness() -> list[ReadinessIssue]:
    paths = get_runtime_paths()
    issues: list[ReadinessIssue] = []

    issues.extend(_check_runtime_topology_contract())
    issues.extend(_check_protected_media_contract())
    issues.extend(_check_report_native_snapshot_contract())

    required_directories = {
        "runtime_root": paths.runtime_root,
        "storage_root": paths.storage,
        "terminology_root": paths.terminology,
        "watcher_video_drop": paths.watcher_video_drop,
        "watcher_report_drop": paths.watcher_report_drop,
        "watcher_preanonymized_drop": paths.watcher_preanonymized_drop,
        "streamable_video_root": paths.streamable_videos_root,
        "streamable_raw_root": paths.streamable_videos_raw_media,
        "streamable_processed_root": paths.streamable_videos_processed_media,
    }

    for code_prefix, path in required_directories.items():
        issues.extend(
            _check_directory_access(
                path,
                code_prefix=code_prefix,
            )
        )

    return issues


def assert_environment_readiness() -> None:
    issues = check_environment_readiness()
    critical_issues = [issue for issue in issues if issue.severity == "critical"]
    if critical_issues:
        lines = [f"{issue.code}: {issue.message}" for issue in critical_issues]
        raise RuntimeError("Environment readiness checks failed:\n" + "\n".join(lines))
