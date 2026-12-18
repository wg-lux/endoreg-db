from pathlib import Path

import pytest

from audit_lxdm_contracts import generate


def test_audit_resolves_public_names_and_exact_module_references(
    tmp_path: Path,
) -> None:
    contracts = tmp_path / "lx_dtypes/models/contracts"
    contracts.mkdir(parents=True)
    (contracts / "__init__.py").write_text(
        "if TYPE_CHECKING:\n    from .event import Record as PublicRecord\n"
        "__all__ = ['PublicRecord']\n"
    )
    (contracts / "event.py").write_text("type Record = str\n")
    (contracts / "event_log.py").write_text("class Record: pass\n")
    (contracts / "other.py").write_text("class Record: pass\n")
    (contracts / "config.py").write_text("VERSION = 1\n")
    host = tmp_path / "host"
    scripts = host / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "consumer.py").write_text(
        "from lx_dtypes.models.contracts import PublicRecord, config as cfg\n"
    )
    (scripts / "lookup.py").write_text(
        "import_module('lx_dtypes.models.contracts.event_log')\n"
        "# lx_dtypes.models.contracts.other\n"
    )
    tests = tmp_path / "tests/unit"
    tests.mkdir(parents=True)
    (tests / "test_event_log.py").write_text(
        "from lx_dtypes.models.contracts.event_log import Record\n"
    )

    rows = {
        row.split("`")[1]: row
        for row in generate(tmp_path, host).splitlines()
        if row.startswith("| `")
    }
    assert "`Record`" in rows["event"] and "`PublicRecord`" in rows["event"]
    assert "direct_use" in rows["event"] and "lookup.py" not in rows["event"]
    assert "test_event_log.py" not in rows["event"]
    assert "adapter_required" in rows["event_log"]
    assert "tests/unit/test_event_log.py" in rows["event_log"]
    assert "unused_or_uncertain" in rows["other"]
    assert "direct_use" in rows["config"] and "`VERSION`" in rows["config"]


def test_audit_reports_unparseable_consumer(tmp_path: Path) -> None:
    contracts = tmp_path / "lx_dtypes/models/contracts"
    contracts.mkdir(parents=True)
    (contracts / "__init__.py").touch()
    (tmp_path / "endoreg_db").mkdir()
    (tmp_path / "endoreg_db/invalid.py").write_text("from broken import")
    with pytest.raises(SyntaxError, match="invalid syntax"):
        generate(tmp_path, tmp_path)
