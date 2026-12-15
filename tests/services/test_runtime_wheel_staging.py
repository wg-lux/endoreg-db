from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from endoreg_db.services.runtime.runtime_wheel_staging import reap_runtime_wheel_staging


pytestmark = pytest.mark.no_db


def _wheel(root: Path, version: str, content: bytes = b"wheel") -> Path:
    path = root / f"lx_annotate-{version}-py3-none-any.whl"
    path.write_bytes(content)
    return path


def test_runtime_wheel_staging_defaults_to_dry_run(tmp_path: Path) -> None:
    second = _wheel(tmp_path, "1.0.2", b"old-two")
    first = _wheel(tmp_path, "1.0.1", b"old-one")
    unrelated = tmp_path / os.fsdecode(b"unrelated-\xff.whl")
    unrelated.write_bytes(b"keep")

    result = reap_runtime_wheel_staging(runtime_root=tmp_path)

    assert result.mode == "dry_run"
    assert result.candidate_count == 2
    assert result.scanned_entries == 3
    assert tuple(candidate.name for candidate in result.candidates) == (
        first.name,
        second.name,
    )
    assert result.candidate_bytes == 14
    assert result.removed_count == 0
    assert result.removed_bytes == 0
    assert first.exists()
    assert second.exists()
    assert unrelated.exists()


def test_runtime_wheel_staging_apply_removes_only_valid_candidates(
    tmp_path: Path,
) -> None:
    removed = _wheel(tmp_path, "1.0.1", b"obsolete")
    os.utime(removed, ns=(-1, -1))
    preserved = _wheel(tmp_path, "1.0.2", b"preserved")
    nested = tmp_path / "data"
    nested.mkdir()
    nested.joinpath("lx_annotate-0.1.0-py3-none-any.whl").write_bytes(b"nested")

    result = reap_runtime_wheel_staging(
        runtime_root=tmp_path,
        apply=True,
        keep_names=frozenset({preserved.name}),
    )

    assert result.mode == "apply"
    assert result.candidate_count == 1
    assert result.removed_count == 1
    assert result.removed_bytes == len(b"obsolete")
    assert not removed.exists()
    assert preserved.exists()
    assert nested.exists()


def test_runtime_wheel_staging_rejects_ambiguous_matching_name(
    tmp_path: Path,
) -> None:
    tmp_path.joinpath("lx_annotate-not-a-wheel.whl").write_bytes(b"ambiguous")

    with pytest.raises(ValueError, match="Ambiguous LX-Annotate wheel"):
        reap_runtime_wheel_staging(runtime_root=tmp_path, apply=True)


def test_runtime_wheel_staging_rejects_matching_symlink(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-wheel-target"
    outside.write_bytes(b"must remain")
    candidate = tmp_path / "lx_annotate-1.0.1-py3-none-any.whl"
    candidate.symlink_to(outside)

    with pytest.raises(ValueError, match="not a regular file"):
        reap_runtime_wheel_staging(runtime_root=tmp_path, apply=True)

    assert outside.read_bytes() == b"must remain"
    assert candidate.is_symlink()


def test_runtime_wheel_staging_enforces_bounded_inventory(tmp_path: Path) -> None:
    _wheel(tmp_path, "1.0.1")
    tmp_path.joinpath("data").mkdir()

    with pytest.raises(ValueError, match="more than the bounded 1 entries"):
        reap_runtime_wheel_staging(runtime_root=tmp_path, max_entries=1)


def test_runtime_wheel_staging_propagates_disappearing_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _wheel(tmp_path, "1.0.1")

    def disappear_during_filename_validation(name: str) -> None:
        assert name == candidate.name
        candidate.unlink()

    monkeypatch.setattr(
        "endoreg_db.services.runtime.runtime_wheel_staging._validate_lx_annotate_wheel_name",
        disappear_during_filename_validation,
    )

    with pytest.raises(FileNotFoundError) as failure:
        reap_runtime_wheel_staging(runtime_root=tmp_path, apply=True)

    assert failure.value.errno == errno.ENOENT
    assert failure.value.strerror == os.strerror(errno.ENOENT)
    assert failure.value.filename == str(candidate)


def test_runtime_wheel_staging_sorts_by_python_filename_order(tmp_path: Path) -> None:
    names = (
        f"lx_annotate-1.0-py3-{os.fsdecode(b'\xff')}-any.whl",
        "lx_annotate-1.0-py3-\U00010000-any.whl",
    )
    for name in reversed(names):
        (tmp_path / name).write_bytes(b"wheel")

    result = reap_runtime_wheel_staging(
        runtime_root=tmp_path,
        max_entries=10**80,
        keep_names=frozenset({"lx_annotate-1.0-py3-\ud800-any.whl"}),
    )

    assert tuple(candidate.name for candidate in result.candidates) == names


def test_runtime_wheel_staging_rejects_replacement_after_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = _wheel(tmp_path, "1.0.1")
    replacement = b"new contents"

    def replace_after_inventory(_logger: object, event: str, **_fields: object) -> None:
        assert event == "runtime_wheel_staging.inventory"
        candidate.write_bytes(replacement)

    monkeypatch.setattr(
        "endoreg_db.services.runtime.runtime_wheel_staging.emit_structured_event",
        replace_after_inventory,
    )

    with pytest.raises(RuntimeError, match="candidate changed during cleanup"):
        reap_runtime_wheel_staging(runtime_root=tmp_path, apply=True)

    assert candidate.read_bytes() == replacement


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root can enumerate unreadable directories"
)
def test_runtime_wheel_staging_propagates_inventory_permission_error(
    tmp_path: Path,
) -> None:
    root = tmp_path / "unreadable"
    root.mkdir(mode=0o700)
    root.chmod(0)
    try:
        with pytest.raises(PermissionError) as failure:
            reap_runtime_wheel_staging(runtime_root=root, apply=True)
    finally:
        root.chmod(0o700)

    assert failure.value.errno == errno.EACCES
    assert failure.value.strerror == os.strerror(errno.EACCES)
    assert failure.value.filename == str(root)
