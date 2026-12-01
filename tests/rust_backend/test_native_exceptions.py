"""Native failures raise typed exception classes that keep their built-in base."""

from collections.abc import Callable

import pytest

from endoreg_db import endoreg_rust_backend as native

NATIVE_CLASSES: list[tuple[type[Exception], type[Exception]]] = [
    (native.NativeValidationError, ValueError),
    (native.NativeIntegrityError, ValueError),
    (native.NativeStateTransitionError, ValueError),
    (native.NativeTimelineError, ValueError),
    (native.NativeInvariantError, RuntimeError),
]


@pytest.mark.parametrize(("native_class", "builtin_base"), NATIVE_CLASSES)
def test_native_class_keeps_builtin_base(
    native_class: type[Exception], builtin_base: type[Exception]
) -> None:
    assert issubclass(native_class, builtin_base)
    assert native_class.__module__ == "endoreg_rust_backend"


@pytest.mark.parametrize(
    ("call", "expected", "message"),
    [
        pytest.param(
            lambda: native.decide_status_transition("no_such_machine", "", "pending"),
            native.NativeValidationError,
            "unknown status machine",
            id="unknown-machine-is-validation",
        ),
        pytest.param(
            lambda: native.decide_status_transition(
                "upload_job", "cancelled", "pending"
            ),
            native.NativeStateTransitionError,
            "upload_job",
            id="illegal-transition",
        ),
        pytest.param(
            lambda: native.encrypted_header_byte_length(b"\x00"),
            native.NativeIntegrityError,
            "truncated",
            id="truncated-encrypted-header",
        ),
        pytest.param(
            lambda: native.compose_frame_ancestry([], []),
            native.NativeTimelineError,
            "at least one transformation",
            id="empty-frame-ancestry",
        ),
        pytest.param(
            lambda: native.compose_frame_ancestry([3], [[2, 1]]),
            native.NativeTimelineError,
            "reverses source frame order",
            id="reversed-frame-ancestry",
        ),
    ],
)
def test_native_failure_raises_typed_class(
    call: Callable[[], object], expected: type[Exception], message: str
) -> None:
    with pytest.raises(expected, match=message):
        call()


def test_existing_value_error_handlers_still_catch_native_failures() -> None:
    with pytest.raises(ValueError):
        native.decide_status_transition("upload_job", "cancelled", "pending")
