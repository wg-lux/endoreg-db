"""
pytest configuration for Django tests.

This file configures pytest-django and sets up test fixtures and configurations.
Includes session-scoped fixtures for video files and database optimization.
"""

from __future__ import annotations


import json
import logging
import os
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from endoreg_db.utils.paths import get_runtime_paths
from endoreg_db.config.settings.test import TEST_DIR, TERMINOLOGY_ROOT

# Establish the process-owned runtime root before Django or endoreg_db settings
# are imported. Django FileField storage snapshots MEDIA_ROOT during setup.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

TEST_RUN_NAMESPACE = os.environ["ENDOREG_TEST_RUN_NAMESPACE"]
TEST_ASSET_DIR = Path(__file__).parent / "assets"
CELERY_TASK_ALWAYS_EAGER = True
CELERY_BROKER_URL = "memory://"


def _configure_test_runtime_env(runtime_root: Path) -> None:
    """Configure the one canonical test runtime root before Django imports."""

    runtime_root = runtime_root.expanduser().resolve()
    os.environ["LX_RUNTIME_ROOT"] = str(runtime_root)
    os.environ.setdefault(
        "LX_ANNOTATE_MASTER_KEY",
        "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
    )
    os.environ.setdefault("WATCHER_STABLE_AFTER_SECONDS", "0")
    os.environ.setdefault("WATCHER_POLL_INTERVAL_SECONDS", "0.01")


_configure_test_runtime_env(get_runtime_paths().runtime_root)

import pytest
from django.core.files.storage import Storage
from django.test import Client as DjangoClient
from django.test import override_settings
from pytest_postgresql.executors import PostgreSQLExecutor

from endoreg_db.config.env import DEFAULT_VIDEO_FPS, RUNTIME_ROOT_ENV, env_bool
from endoreg_db.import_files.context import ImportContext
from endoreg_db.models import AiModel, Label, ModelMeta, ModelType
from endoreg_db.models.label import LabelSet, LabelType
import endoreg_db.utils.paths as paths_module
from endoreg_db.utils.file_operations import (
    atomic_copy_file,
    atomic_write_file,
    ensure_directory,
    safe_rmtree,
)
from lx_dtypes.models.contracts.json_types import JsonValue
from lx_dtypes.models.interface.KnowledgeBaseResolver import (
    clear_knowledge_base_resolver_caches,
)
from tests.helpers.model_weights import (
    cleanup_managed_stub_weight_collisions,
    ensure_managed_stub_weights,
)
from tests.plugins.cache import CacheManager

if TYPE_CHECKING:
    from endoreg_db.models import AiModel, LabelSet, VideoFile

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    postgresql_proc: PostgreSQLExecutor,
    django_db_modify_db_settings_parallel_suffix: None,
) -> None:
    """Connect Django to pytest-postgresql's temporary server.

    pytest-postgresql owns the server process.
    pytest-django still owns database creation, migrations, and teardown.
    """
    from django.conf import settings
    from django.db import connections

    database = settings.DATABASES["default"]

    if database["ENGINE"] != "django.db.backends.postgresql":
        raise RuntimeError(
            "The temporary PostgreSQL fixture requires PostgreSQL test settings."
        )

    # Avoid keeping a connection opened with earlier configuration.
    connections.close_all()

    # Update the existing dictionary in place. Do not replace TEST["NAME"]:
    # pytest-django's parallel-suffix fixture may already have adjusted it.
    database.update(
        {
            "NAME": "lx_test",
            "USER": postgresql_proc.user,
            "PASSWORD": postgresql_proc.password or "",
            "HOST": postgresql_proc.host,
            "PORT": str(postgresql_proc.port),
        }
    )


@pytest.fixture
def packaged_registry() -> Iterator[Path]:
    """Provision the shipped KB catalog through the canonical terminology service.

    The service was bound to the runtime ``terminology`` directory before Django
    imported the lx-dtypes routes, so direct loaders and HTTP routes share the
    same registry.
    """

    from lx_dtypes.terminology.terminology_loader import get_terminology_service

    service = get_terminology_service()
    expected_registry = (TERMINOLOGY_ROOT / "registry.json").resolve()
    if service.registry_path.resolve() != expected_registry:
        raise AssertionError(
            "Terminology service is bound to the wrong test runtime root: "
            f"{service.registry_path} != {expected_registry}"
        )

    service.provision()
    clear_knowledge_base_resolver_caches()
    try:
        yield service.registry_path
    finally:
        clear_knowledge_base_resolver_caches()


class _PytestDbFixture(Protocol):
    pass


class _StorageField(Protocol):
    storage: Storage


def _request_node(request: pytest.FixtureRequest) -> pytest.Item:
    return cast(pytest.Item, getattr(request, "node"))


def _json_payload_contains_none(data: dict[str, JsonValue | None]) -> bool:
    return any(value is None for value in data.values())


pytest_plugins = [
    "tests.plugins.cache",
]


# Disable faker logging immediately on import
def disable_faker_logging() -> None:
    """Completely disable faker logging"""
    faker_logger = logging.getLogger("faker")
    faker_logger.disabled = True
    faker_logger.setLevel(logging.CRITICAL)

    # Also disable faker.providers which can be very noisy
    faker_providers_logger = logging.getLogger("faker.providers")
    faker_providers_logger.disabled = True
    faker_providers_logger.setLevel(logging.CRITICAL)

    # Disable any other faker-related loggers
    for logger_name in ["faker.factory", "faker.generator"]:
        logger = logging.getLogger(logger_name)
        logger.disabled = True
        logger.setLevel(logging.CRITICAL)


# Call this immediately to suppress faker logging
disable_faker_logging()

# Performance optimization settings
SKIP_EXPENSIVE_TESTS = env_bool("SKIP_EXPENSIVE_TESTS", False)
RUN_VIDEO_TESTS = env_bool("RUN_VIDEO_TESTS", False)
USE_STUB_MODEL_META = env_bool("USE_STUB_MODEL_META", True)

paths_module.clear_runtime_paths_cache()
paths_module.get_runtime_paths().ensure_directories()


@pytest.fixture
def unique_ai_model(db: _PytestDbFixture) -> AiModel:
    """
    Returns a guaranteed unique AiModel for isolated unit testing.
    Use this instead of the default model to avoid unique constraint collisions
    with base_db_data or migrations.
    """
    # Create a minimal ModelType as it is often required by internal logic
    from endoreg_db.models import ModelType

    model_type, _ = ModelType.objects.get_or_create(
        name="unit_test_type", defaults={"description": "Type for isolated unit tests"}
    )

    return AiModel.objects.create(name="test_unique_model_v1", model_type=model_type)


@pytest.fixture
def base_labelset(db: _PytestDbFixture) -> LabelSet:
    """
    Returns a valid LabelSet with all required fields (including version).
    """
    labelset, _ = LabelSet.objects.get_or_create(
        name="test_labelset_default",
        defaults={"version": 1, "description": "Unit test labelset"},
    )
    return labelset


@pytest.fixture
def video_asset_path() -> Path:
    """Return a representative test video asset bundled with the test suite."""
    from django.conf import settings

    asset_dir = Path(
        getattr(settings, "ASSET_DIR", settings.BASE_DIR / "tests" / "assets")
    )
    if not asset_dir.exists():
        pytest.skip("Video assets directory is not available")

    preferred = asset_dir / "test_endoscope.mp4"
    if preferred.exists():
        return preferred

    candidates = sorted(asset_dir.glob("*.mp4"))
    if not candidates:
        pytest.skip("No MP4 test assets available")
    return candidates[0]


@pytest.fixture
def video_asset_file(tmp_path: Path, video_asset_path: Path) -> Path:
    """Provide a writable copy of the default video asset for file-operation tests."""
    ensure_directory(tmp_path)
    target = tmp_path / video_asset_path.name
    atomic_copy_file(source=video_asset_path, destination=target)
    return target


# ==========================================
# Safe Django test client
# ==========================================


@pytest.fixture
def client() -> DjangoClient:
    """Safe Django test client that can handle None values by switching to JSON."""

    from django.test import Client as DjangoClient

    class SafeClient(DjangoClient):
        def post(  # type: ignore[override]
            self,
            path: str,
            data: Any = "",
            content_type: str = "",
            follow: bool = False,
            secure: bool = False,
            *,
            headers: Mapping[str, Any] | None = None,
            query_params: Any = None,
            **extra: Any,
        ) -> Any:
            post_data = data
            if isinstance(post_data, dict) and _json_payload_contains_none(
                cast(dict[str, JsonValue | None], post_data)
            ):
                return super().post(
                    path,
                    data=json.dumps(cast(dict[str, object], post_data)),
                    content_type="application/json",
                    follow=follow,
                    secure=secure,
                    headers=headers,
                    query_params=query_params,
                    **extra,
                )
            # Ensure content_type is a string to satisfy type checkers
            ct = content_type or "application/x-www-form-urlencoded"
            return super().post(
                path,
                data=cast(object, post_data),
                content_type=ct,
                follow=follow,
                secure=secure,
                headers=headers,
                query_params=query_params,
                **extra,
            )

    return SafeClient()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Remove only the filesystem tree owned by this pytest process."""
    del session, exitstatus
    safe_rmtree(TEST_DIR, missing_ok=True)


# ==========================================
# Database Optimization Fixtures
# ==========================================


# Base data loading - now using centralized caching


def ensure_base_db_data(cache: CacheManager) -> bool:
    """
    Load base data in the active test transaction, rechecking cached readiness
    against the database after rollback or flush.
    """
    from endoreg_db.models import Center
    from tests.helpers.data_loader import (
        load_ai_model_data,
        load_ai_model_label_data,
        load_base_db_data,
        load_center_data,
        load_default_ai_model,
        load_disease_data,
        load_endoscope_data,
        load_event_data,
        load_examination_data,
        load_gender_data,
        load_information_source_data,
    )
    from tests.helpers.default_objects import (
        DEFAULT_CENTER_NAME,
        DEFAULT_SEGMENTATION_MODEL_NAME,
    )

    db_cache = cache.namespace("db")
    loaded_flag = db_cache.get("base_data_loaded")
    center_available = Center.objects.filter(name=DEFAULT_CENTER_NAME).exists()

    managed_stub_names = [
        f"model_weights/{DEFAULT_SEGMENTATION_MODEL_NAME}_stub.safetensors",
        "model_weights/test_segmentation_model_stub.safetensors",
    ]

    for managed_stub_name in managed_stub_names:
        cleanup_managed_stub_weight_collisions(managed_stub_name)

    if loaded_flag and not center_available:
        db_cache.invalidate("base_data_loaded")

    # Reuse base data only while its rows are still present in this transaction.
    if not (loaded_flag and center_available):
        load_base_db_data()
        load_gender_data()
        load_disease_data()
        load_event_data()
        load_information_source_data()
        load_examination_data()
        load_center_data()
        load_endoscope_data()
        load_ai_model_label_data()
        load_ai_model_data()
        if not SKIP_EXPENSIVE_TESTS and not USE_STUB_MODEL_META:
            load_default_ai_model()

    # Create test segmentation model if it doesn't exist with metadata
    model_type, _ = ModelType.objects.get_or_create(
        name="image_multilabel_classification",
        defaults={"description": "Test model type"},
    )

    labelset = LabelSet.objects.filter(name=DEFAULT_SEGMENTATION_MODEL_NAME).first()
    if labelset is None:
        labelset, _ = LabelSet.objects.get_or_create(
            name=DEFAULT_SEGMENTATION_MODEL_NAME,
            defaults={
                "description": "Stub labelset for fast tests",
                "version": 1,
            },
        )

    if not labelset.labels.exists():
        source_labelset = (
            LabelSet.objects.filter(
                name="multilabel_classification_colonoscopy_default"
            )
            .exclude(pk=labelset.pk)
            .prefetch_related("labels")
            .order_by("-version")
            .first()
        )
        source_labels = list(source_labelset.labels.all()) if source_labelset else []
        if not source_labels:
            label_type, _ = LabelType.objects.get_or_create(name="classification")
            source_labels = [
                Label.objects.get_or_create(
                    name=label_name,
                    defaults={"label_type": label_type},
                )[0]
                for label_name in ("outside", "low_quality")
            ]
        labelset.labels.set(source_labels)

    ai_model, _ = AiModel.objects.get_or_create(
        name=DEFAULT_SEGMENTATION_MODEL_NAME,
        defaults={"model_type": model_type},
    )

    metadata_qs = ai_model.metadata_versions.all()
    if not metadata_qs.exists():
        model_meta = ModelMeta.objects.create(
            name=f"{DEFAULT_SEGMENTATION_MODEL_NAME}_default",
            version="1",
            model=ai_model,
            labelset=labelset,
            description="Stub model meta for fast tests",
        )
        ensure_managed_stub_weights(
            model_meta,
            suffix=f"{DEFAULT_SEGMENTATION_MODEL_NAME}_stub.safetensors",
        )
        ai_model.active_meta = model_meta
        ai_model.save(update_fields=["active_meta"])
    else:
        for meta in metadata_qs:
            ensure_managed_stub_weights(
                meta,
                suffix=f"{meta.name}_v{meta.version}_stub.safetensors",
            )
        if cast(Any, ai_model).active_meta is None:
            ai_model_active_meta = metadata_qs.first()
            cast(Any, ai_model).active_meta = ai_model_active_meta
            ai_model.save(update_fields=["active_meta"])

    # Additional model for compatibility
    ai_model_alt, _ = AiModel.objects.get_or_create(
        name="test_segmentation_model",
        defaults={"model_type": model_type},
    )

    metadata_alt_qs = ai_model_alt.metadata_versions.all()
    if not metadata_alt_qs.exists():
        model_meta_alt = ModelMeta.objects.create(
            name="test_segmentation_model_default",
            version="1",
            model=ai_model_alt,
            labelset=labelset,
            description="Stub alt model meta for fast tests",
        )
        ensure_managed_stub_weights(
            model_meta_alt,
            suffix="test_segmentation_model_stub.safetensors",
        )
        ai_model_alt.active_meta = model_meta_alt
        ai_model_alt.save(update_fields=["active_meta"])
    else:
        for meta in metadata_alt_qs:
            ensure_managed_stub_weights(
                meta,
                suffix=f"{meta.name}_v{meta.version}_stub.safetensors",
            )
        if cast(Any, ai_model_alt).active_meta is None:
            ai_model_alt_active_meta = metadata_alt_qs.first()
            cast(Any, ai_model_alt).active_meta = ai_model_alt_active_meta
            ai_model_alt.save(update_fields=["active_meta"])

    db_cache.set("base_data_loaded", True)
    # Return loaded data indicators
    return True


@pytest.fixture(scope="function")
def base_db_data(
    db: object,
    cache: CacheManager,
) -> bool:
    """Load seed data inside this test's database rollback boundary."""
    return ensure_base_db_data(cache)


# ==========================================
# Video File Optimization Fixtures
# ==========================================


@pytest.fixture(scope="session", autouse=True)
def configure_optimized_video_helper_cache(cache: CacheManager) -> Iterator[None]:
    """Bind optimized video helpers to the shared cache namespace."""

    from tests.helpers import optimized_video_fixtures as optimized_helpers

    namespace = cache.namespace("optimized_video_helper")
    optimized_helpers.configure_cache(namespace)
    yield
    optimized_helpers.clear_cache()
    optimized_helpers.configure_cache(None)


@pytest.fixture
def mock_video_file(db: _PytestDbFixture) -> Iterator[VideoFile]:
    """
    Create a lightweight mock video file for fast testing.
    This avoids actual file operations while providing the model structure.
    """
    import uuid

    from endoreg_db.models import Center, EndoscopyProcessor, VideoFile
    from endoreg_db.services.video_files.state import get_or_create_video_state
    from tests.helpers.data_loader import load_center_data, load_endoscope_data
    from tests.helpers.default_objects import (
        DEFAULT_CENTER_NAME,
        DEFAULT_ENDOSCOPY_PROCESSOR_NAME,
    )

    del db
    load_center_data()
    load_endoscope_data()
    center = Center.objects.get(name=DEFAULT_CENTER_NAME)
    processor = EndoscopyProcessor.objects.get(name=DEFAULT_ENDOSCOPY_PROCESSOR_NAME)

    # Create minimal video file without actual file operations
    video_file = VideoFile.objects.create(
        uuid=uuid.uuid4(),
        center=center,
        processor=processor,
        raw_file="test_video.mp4",
        raw_video_hash="mock_hash_" + str(uuid.uuid4())[:8],
        fps=DEFAULT_VIDEO_FPS,
        width=1920,
        height=1080,
        duration=10.0,
        frame_count=int(10.0 * DEFAULT_VIDEO_FPS),
    )

    # Create associated VideoState to prevent state errors
    get_or_create_video_state(video_file)

    yield video_file

    # Cleanup
    try:
        video_file.delete()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def render_drf_response_content_on_direct_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Direct view-call tests often inspect DRF Response.content without going
    through the test client. Render the response lazily for those tests only.
    """
    from rest_framework.response import Response

    original_content = Response.content
    original_getter = original_content.fget

    def rendered_content(response: Response) -> bytes:
        if not response.is_rendered:
            response.render()
        if original_getter is None:
            raise AttributeError("unreadable attribute")
        return original_getter(response)

    monkeypatch.setattr(
        Response,
        "content",
        property(
            rendered_content,
            original_content.fset,
            original_content.fdel,
            original_content.__doc__,
        ),
        raising=True,
    )


@pytest.fixture
def api_client():
    """
    Provide a DRF API client for testing API endpoints.
    """
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def test_settings():
    """
    Provide test-specific settings overrides.
    """
    return override_settings(
        MEDIA_ROOT=TEST_DIR,
        CELERY_TASK_ALWAYS_EAGER=True,
        CELERY_TASK_EAGER_PROPAGATES=True,
    )


# ==========================================
# Performance Optimization Fixtures
# ==========================================


@pytest.fixture(scope="session", autouse=True)
def setup_test_environment() -> Iterator[None]:
    """
    Set up the test environment once per session.
    """
    from django.db import connections

    # Ensure faker logging is disabled
    disable_faker_logging()

    # Reassert the canonical root and resolve the process-wide typed topology.
    _configure_test_runtime_env(get_runtime_paths().runtime_root)
    os.environ["DJANGO_SETTINGS_MODULE"] = "endoreg_db.config.settings.test"
    paths_module.clear_runtime_paths_cache()
    paths_module.get_runtime_paths().ensure_directories()

    yield

    # Cleanup after all tests
    connections.close_all()


# ==========================================
# Test Categorization and Performance Helpers
# ==========================================


def pytest_configure(config: pytest.Config) -> None:
    """
    Configure pytest with custom markers for performance optimization.
    """

    config.addinivalue_line(
        "markers", "expensive: marks tests as expensive/resource-intensive"
    )
    config.addinivalue_line(
        "markers", "video: marks tests that require video processing"
    )
    config.addinivalue_line("markers", "slow: marks tests as slow running")
    config.addinivalue_line(
        "markers", "pipeline: marks tests that run full processing pipelines"
    )
    config.addinivalue_line(
        "markers", "ai: marks tests that require AI model inference"
    )
    config.addinivalue_line(
        "markers", "ffmpeg: marks tests that require FFmpeg operations"
    )
    config.addinivalue_line(
        "markers",
        "no_db: marks tests that must not trigger Django test database setup",
    )

    # Ensure dev cache does not leak into tests
    try:
        from django.conf import settings

        if settings.SETTINGS_MODULE.endswith(".test"):
            settings.CACHES["default"].setdefault("TIMEOUT", 60 * 30)
    except Exception:
        pass


_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _has_word(text: str, *words: str) -> bool:
    """Match whole words, splitting snake_case and camelCase.

    Substring matching is too broad for short needles: "ai" occurs in
    "claim", "failed" and "available".
    """
    spaced = _CAMEL_CASE_BOUNDARY.sub(" ", text)
    tokens = {token.lower() for token in re.split(r"[^A-Za-z0-9]+", spaced)}
    return not tokens.isdisjoint(words)


def _node_has_word(item: pytest.Item, *words: str) -> bool:
    return _has_word(item.nodeid, *words)


def _path_is_always_skipped(relative_path: str) -> bool:
    """Whether the markers below would skip every test under this path.

    The rules mirror pytest_collection_modifyitems on the path part of the
    node id, so ignoring the path changes only the skipped count. It keeps
    torch, transformers and spaCy out of every xdist process at collection.
    """
    lowered = relative_path.lower()
    expensive = "pipeline" in lowered or _has_word(relative_path, "ai", "inference")
    return SKIP_EXPENSIVE_TESTS and expensive


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Do not import modules whose tests this run skips unconditionally.

    Paths named on the command line are still collected and report their skips.
    """
    relative = collection_path.relative_to(config.rootpath).as_posix()
    return True if _path_is_always_skipped(relative) else None


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, config: pytest.Config
) -> None:
    """Report modules that collection ignored, since they produce no skips."""
    omitted = [
        path
        for path in Path(__file__).parent.rglob("test_*.py")
        if _path_is_always_skipped(path.relative_to(config.rootpath).as_posix())
    ]
    if omitted:
        terminalreporter.write_line(
            f"INCOMPLETE LANE: {len(omitted)} expensive test modules not collected"
        )


def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """
    Modify test collection to add markers and skip expensive tests conditionally.
    """
    for item in items:
        # pytest-django discovers required database aliases from collected marks
        # and fixture names, before any dynamic fixture request can run.
        if not item.get_closest_marker("no_db") and not item.get_closest_marker(
            "django_db"
        ):
            item.add_marker(pytest.mark.django_db)

        # Auto-mark pipeline tests
        if "pipeline" in item.nodeid.lower():
            item.add_marker(pytest.mark.pipeline)
            item.add_marker(pytest.mark.expensive)

        # Auto-mark AI tests
        if _node_has_word(item, "ai", "inference"):
            item.add_marker(pytest.mark.ai)
            item.add_marker(pytest.mark.expensive)

        # Skip expensive tests if configured
        if SKIP_EXPENSIVE_TESTS:
            if any(
                mark.name in ["expensive", "pipeline", "slow"]
                for mark in item.iter_markers()
            ):
                item.add_marker(
                    pytest.mark.skip(
                        reason="Skipping expensive test (SKIP_EXPENSIVE_TESTS=true)"
                    )
                )

        # Skip video tests if disabled
        if not RUN_VIDEO_TESTS:
            if any(mark.name == "video" for mark in item.iter_markers()):
                item.add_marker(
                    pytest.mark.skip(
                        reason="Video tests disabled (RUN_VIDEO_TESTS=false)"
                    )
                )


# ==========================================
# Mock Fixtures for Fast Testing
# ==========================================


@pytest.fixture
def mock_ai_model(base_db_data: bool):
    """
    Create a mock AI model for testing without requiring real model files.
    """
    from endoreg_db.models import AiModel, ModelMeta, ModelType

    # Ensure model type exists
    model_type, _ = ModelType.objects.get_or_create(
        name="image_multilabel_classification",
        defaults={"description": "Test model type"},
    )

    # Create or get AI model
    ai_model, _ = AiModel.objects.get_or_create(
        name="test_segmentation_model", defaults={"model_type": model_type}
    )

    # Create model metadata with proper defaults
    model_meta, _ = ModelMeta.objects.get_or_create(
        ai_model=ai_model,
        version=1,
        defaults={
            "model_path": "/tmp/test_model.safetensors",
            "is_active": True,
            "batch_size": 16,
            "image_size_x": 716,
            "image_size_y": 716,
            "labels": ["blood", "polyp", "normal", "abnormal", "artifact"],
        },
    )

    # Set as active model
    ai_model.active_meta = model_meta
    ai_model.save()

    return model_meta


@pytest.fixture
def mock_ai_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Mock AI model inference for faster testing.
    """

    def mock_classifier_pipe(
        paths: list[Path] | tuple[Path, ...] = (),
        **kwargs: JsonValue,
    ) -> list[list[float]]:
        """Mock classifier.pipe - returns dummy predictions"""
        # Return prediction data for each input path/frame
        num_predictions = len(paths) if paths else 10

        # Return list of predictions (one per frame)
        return [[0.1, 0.8, 0.3, 0.2, 0.9] for _ in range(num_predictions)]

    def mock_classifier_readable(prediction: list[float]) -> dict[str, float]:
        """Mock classifier.readable - converts predictions to label dict"""
        labels = ["blood", "polyp", "normal", "abnormal", "artifact"]
        return {label: pred for label, pred in zip(labels, prediction)}

    # Mock the classifier methods used by video file AI services.
    monkeypatch.setattr(
        "endoreg_db.utils.ai.predict.Classifier.pipe", mock_classifier_pipe
    )
    monkeypatch.setattr(
        "endoreg_db.utils.ai.predict.Classifier.readable", mock_classifier_readable
    )

    return None


@pytest.fixture
def stub_video_anonymizer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt in to placeholder bytes where the anonymized content is irrelevant."""

    class StubVideoAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            assert ctx.current_video is not None
            output_dir = tmp_path / "mock_anonymized_videos"
            ensure_directory(output_dir)
            output_path = output_dir / f"{ctx.current_video.raw_video_hash}.mp4"
            atomic_write_file(
                destination=output_path, content=(b"mock-anonymized-video",)
            )
            ctx.anonymized_path = output_path
            return ctx

    monkeypatch.setattr(
        "endoreg_db.import_files.video_import_service.VideoAnonymizer",
        StubVideoAnonymizer,
    )


@pytest.fixture(autouse=True)
def require_explicit_video_anonymizer(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail a unit test that reaches the real anonymizer without choosing it."""
    node = _request_node(request)
    if "stub_video_anonymizer" in request.fixturenames or any(
        mark.name in {"integration", "expensive"} for mark in node.iter_markers()
    ):
        return

    class UnrequestedVideoAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            del ctx
            # pytest.fail is a BaseException, so import error handling cannot hide it.
            pytest.fail(
                "Video anonymization needs the stub_video_anonymizer fixture "
                "or the integration marker."
            )

    monkeypatch.setattr(
        "endoreg_db.import_files.video_import_service.VideoAnonymizer",
        UnrequestedVideoAnonymizer,
    )


@pytest.fixture(autouse=True)
def isolate_runtime_path_cache() -> Iterator[None]:
    """Do not retain a test's environment overrides in the process path cache."""
    paths_module.clear_runtime_paths_cache()
    try:
        yield
    finally:
        paths_module.clear_runtime_paths_cache()


def gen_salt_pair() -> tuple[str, bytes]:
    """Generate a 256-bit CSPRNG salt as both string and UTF-8 bytes."""
    import secrets

    s = secrets.token_hex(32)
    return s, s.encode("utf-8")


@pytest.fixture
def mock_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[paths_module.EndoregPathsModel]:
    """Provide an isolated one-root storage topology for filesystem tests.

    Runtime callers must resolve paths through ``get_runtime_paths()``. This
    fixture intentionally does not patch removed module-level constants or
    legacy environment aliases; any remaining dependency on those should fail.
    """

    from django.core.files.storage import FileSystemStorage

    import endoreg_db.models.media.pdf.raw_pdf as raw_pdf_module
    import endoreg_db.models.media.video.video_file as video_file_module

    fake_root = TEST_DIR
    monkeypatch.setenv(RUNTIME_ROOT_ENV, str(fake_root))

    paths_module.clear_runtime_paths_cache()
    fake_paths_model = paths_module.get_runtime_paths()
    fake_paths_model.ensure_directories()

    raw_pdf_file_field = cast(
        _StorageField,
        raw_pdf_module.RawPdfFile._meta.get_field("file"),
    )
    raw_pdf_processed_field = cast(
        _StorageField,
        raw_pdf_module.RawPdfFile._meta.get_field("processed_file"),
    )
    video_raw_field = cast(
        _StorageField,
        video_file_module.VideoFile._meta.get_field("raw_file"),
    )
    video_processed_field = cast(
        _StorageField,
        video_file_module.VideoFile._meta.get_field("processed_file"),
    )

    previous_report_storage: Storage = raw_pdf_file_field.storage
    previous_report_processed_storage: Storage = raw_pdf_processed_field.storage
    previous_video_storage: Storage = video_raw_field.storage
    previous_video_processed_storage: Storage = video_processed_field.storage

    storage = FileSystemStorage(location=str(fake_paths_model.storage))
    raw_pdf_file_field.storage = storage
    raw_pdf_processed_field.storage = storage
    video_raw_field.storage = storage
    video_processed_field.storage = storage

    try:
        yield fake_paths_model
    finally:
        raw_pdf_file_field.storage = previous_report_storage
        raw_pdf_processed_field.storage = previous_report_processed_storage
        video_raw_field.storage = previous_video_storage
        video_processed_field.storage = previous_video_processed_storage

        # Leave the cache empty. pytest's monkeypatch fixture restores
        # LX_RUNTIME_ROOT after this fixture finishes.
        paths_module.clear_runtime_paths_cache()
        safe_rmtree(fake_root, missing_ok=True)
