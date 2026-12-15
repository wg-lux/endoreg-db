from pathlib import PurePosixPath

import pytest

from scripts.inventory_rust_migration import scan_source

pytestmark = pytest.mark.no_db


def test_call_inventory_resolves_lexical_and_relative_imports() -> None:
    report = scan_source(
        PurePosixPath("endoreg_db/views/example.py"),
        """\
from django.db import transaction as tx
from .. import endoreg_rust_backend as native

@tx.atomic
def review(default=tx.get_connection()):
    from lx_ai_core import run as annotate
    native.check()
    annotate()
    def nested():
        return tx.get_connection()
    return len(nested())
""",
    )

    review, nested = report.functions
    assert (review.name, review.line, review.column) == (
        "endoreg_db.views.example.review",
        5,
        0,
    )
    assert review.signals == ["ai", "rust"]
    assert [call.reference.kind for call in review.calls] == [
        "import",
        "import",
        "builtin",
        "local",
    ]
    assert review.calls[0].reference.target == "endoreg_db.endoreg_rust_backend.check"
    assert review.calls[-1].reference.target == nested.name
    assert nested.signals == ["django"]
    assert [call.reference.target for call in report.module_calls] == [
        "django.db.transaction.atomic",
        "django.db.transaction.get_connection",
    ]


def test_call_inventory_keeps_shadowed_and_computed_calls_unresolved() -> None:
    report = scan_source(
        PurePosixPath("endoreg_db/services/example/__init__.py"),
        """\
from . import current
from endoreg_db import endoreg_rust_backend as native

class Wrapper:
    from django.db import transaction

    def run(self, len):
        native.prepare()
        len()
        transaction.atomic()
        self.callback()
        current.build()()
        return [native.check() for native in self.backends()]
""",
    )

    assert report.module == "endoreg_db.services.example"
    [function] = report.functions
    assert function.signals == ["rust"]
    calls = {
        call.spelling: (call.reference.kind, call.reference.target)
        for call in function.calls
    }
    assert calls["native.prepare"] == (
        "import",
        "endoreg_db.endoreg_rust_backend.prepare",
    )
    assert calls["current.build"] == (
        "import",
        "endoreg_db.services.example.current.build",
    )
    for name in ("len", "transaction.atomic", "self.callback", "native.check", None):
        assert calls[name] == ("dynamic", None)


def test_call_inventory_traces_local_aliases_to_dotted_imports() -> None:
    report = scan_source(
        PurePosixPath("endoreg_db/services/aliased.py"),
        """\
import endoreg_db.endoreg_rust_backend

def check(condition):
    backend = endoreg_db.endoreg_rust_backend
    run = backend.prepare
    first = second
    second = first
    callback = backend.prepare
    if condition:
        callback = load_callback()
    run()
    first()
    callback()
""",
    )

    [function] = report.functions
    calls = {call.spelling: call for call in function.calls}
    assert calls["run"].reference.target == "endoreg_db.endoreg_rust_backend.prepare"
    assert calls["run"].signal == "rust"
    for name in ("first", "callback"):
        assert calls[name].reference.kind == "dynamic"
        assert calls[name].signal is None


@pytest.mark.parametrize(
    ("path", "scope"),
    [
        ("endoreg_db/config/settings/test.py", "test_support"),
        ("endoreg_db/config/settings/dev.py", "development"),
        ("endoreg_db/config/settings/dataloader.py", "production_review"),
        ("endoreg_db/migrations/0001_initial.py", "django_migration"),
        ("workflow/scripts/run_report_import.py", "production_review"),
    ],
)
def test_call_inventory_separates_source_scopes(path: str, scope: str) -> None:
    assert scan_source(PurePosixPath(path), "").scope == scope
