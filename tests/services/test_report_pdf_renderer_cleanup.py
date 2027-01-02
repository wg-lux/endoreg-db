"""The report PDF renderer must not leave temporary report content behind."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from endoreg_db.services.reports import pdf_renderer
from endoreg_db.services.reports.pdf_renderer import (
    ReportPdfRendererError,
    render_pdf_with_rust_renderer,
)

pytestmark = pytest.mark.no_db


def _fake_renderer(tmp_path: Path) -> Path:
    """A stand-in renderer that copies its JSON input to the output path."""
    script = tmp_path / "fake_renderer"
    script.write_text(
        "#!/bin/sh\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    --input) input="$2"; shift 2 ;;\n'
        '    --output) output="$2"; shift 2 ;;\n'
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        'cp "$input" "$output"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_successful_render_removes_temporary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pdf_renderer, "get_renderer_binary", lambda: str(_fake_renderer(tmp_path))
    )
    out_dir = tmp_path / "out"
    output = render_pdf_with_rust_renderer(
        {"title": "synthetic"}, output_path=out_dir / "report.pdf"
    )
    assert output.exists()
    assert sorted(p.name for p in out_dir.iterdir()) == ["report.pdf"]


def test_cleanup_failure_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        pdf_renderer, "get_renderer_binary", lambda: str(_fake_renderer(tmp_path))
    )

    def _refuse_unlink(path: Path, *, missing_ok: bool = True) -> None:
        del path, missing_ok
        raise PermissionError("synthetic unlink failure")

    monkeypatch.setattr(pdf_renderer, "safe_unlink_file", _refuse_unlink)
    with pytest.raises(ReportPdfRendererError, match="could not be removed") as info:
        render_pdf_with_rust_renderer(
            {"title": "synthetic"}, output_path=tmp_path / "out" / "report.pdf"
        )
    assert isinstance(info.value.__cause__, PermissionError)
