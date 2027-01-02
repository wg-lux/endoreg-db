# pyright: reportPrivateUsage=false
import builtins
import gc
import importlib
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from pytest import MonkeyPatch

from endoreg_db.apps import EndoregDbConfig


@pytest.mark.unit
@pytest.mark.no_db
def test_upload_job_file_import_without_django_typing_patch() -> None:
    from endoreg_db.models.hub import upload_job_file

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import runpy
import sys
import django
from django.conf import settings
from django.db import models

settings.configure(INSTALLED_APPS=["django.contrib.contenttypes"])
django.setup()
assert not hasattr(models.CharField, "__class_getitem__")
# Load the actual model under an installed minimal app, without endoreg settings
# or their django_stubs_ext monkeypatch. No database connection is needed.
namespace = runpy.run_path(
    sys.argv[1], run_name="django.contrib.contenttypes.inventory_regression"
)
model = namespace["UploadJobFile"]
assert model._meta.get_field("path").max_length == 2048
assert model._meta.get_field("upload_job").remote_field.model == "UploadJob"
""",
            str(upload_job_file.__file__),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("command", ["daphne", "migrate", "worker"])
def test_reconciliation_on_database_reconnect(
    monkeypatch: MonkeyPatch, tmp_path: Path, command: str
) -> None:
    from django.db import connection
    from django.db.backends.signals import connection_created

    from endoreg_db.services.runtime import reconciliation
    from endoreg_db.utils.paths import clear_runtime_paths_cache, get_runtime_paths

    monkeypatch.setenv("LX_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("ENDOREG_DISABLE_RECONCILIATION", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(sys, "argv", ["lx-annotate", command])
    monkeypatch.setattr(reconciliation, "_reconciliation_ran", False)
    clear_runtime_paths_cache()
    lock = (
        get_runtime_paths().storage / reconciliation.ReconciliationService.lock_filename
    )
    config = EndoregDbConfig("endoreg_db", importlib.import_module("endoreg_db"))
    try:
        config.ready()
        gc.collect()
        assert not lock.exists()
        connection.close()
        connection.ensure_connection()
        if command == "daphne":
            # The lock records a fresh monotonic timestamp on every acquisition.
            first = lock.read_bytes()
            assert first
            connection.close()
            connection.ensure_connection()
            assert lock.read_bytes() == first
        else:
            assert not lock.exists()
    finally:
        connection_created.disconnect(  # pyright: ignore[reportUnknownMemberType]
            dispatch_uid="endoreg_db_startup_reconciliation"
        )


@pytest.mark.unit
def test_root_urlconf_has_one_canonical_module() -> None:
    assert settings.ROOT_URLCONF == "endoreg_db.root_urls"
    assert find_spec("endoreg_db.urls.root_urls") is None


@pytest.mark.unit
def test_ninja_namespace_release_supports_registry_free_versions(
    monkeypatch: MonkeyPatch,
) -> None:
    from ninja import NinjaAPI

    from endoreg_db.urls import _release_ninja_api_namespace

    monkeypatch.delattr(NinjaAPI, "_registry", raising=False)

    _release_ninja_api_namespace("endoreg-db-api")


@pytest.mark.unit
def test_ninja_namespace_release_cleans_legacy_registry(
    monkeypatch: MonkeyPatch,
) -> None:
    from ninja import NinjaAPI

    from endoreg_db.urls import _release_ninja_api_namespace

    registry: list[object] = ["endoreg-db-api", "other", "endoreg-db-api"]
    monkeypatch.setattr(NinjaAPI, "_registry", registry, raising=False)

    _release_ninja_api_namespace("endoreg-db-api")

    assert registry == ["other"]


@pytest.mark.unit
def test_app_ready_does_not_import_reconciliation_for_pytest(
    monkeypatch: MonkeyPatch,
) -> None:
    import endoreg_db.apps as apps_module
    import endoreg_db.utils.paths as paths_module

    monkeypatch.setattr(apps_module, "ensure_keycloak_settings", lambda: None)
    monkeypatch.setattr(
        paths_module,
        "validate_runtime_storage_contract",
        lambda: None,
        raising=True,
    )
    monkeypatch.setattr(
        sys, "argv", ["pytest", "tests/services/test_video_import_service.py"]
    )

    original_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "endoreg_db.services.runtime.reconciliation":
            raise AssertionError(
                "reconciliation must not be imported during pytest startup"
            )
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    config = EndoregDbConfig("endoreg_db", importlib.import_module("endoreg_db"))

    config.ready()
