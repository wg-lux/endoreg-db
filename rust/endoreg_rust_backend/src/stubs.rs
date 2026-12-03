//! Collects the `#[gen_stub_*]` declarations into endoreg_db/endoreg_rust_backend.pyi.
//!
//! Prefer `#[gen_stub_pyfunction]` on the binding itself. Declare a function here
//! only when pyo3-stub-gen 0.6 would publish a weaker or invalid signature:
//! parameters with an explicit `#[pyo3(signature = ...)]` lose their types,
//! `Vec<u8>` is published as `Sequence[int]` instead of `bytes`, `&Bound<PyAny>`
//! as `Any` instead of `object`, `PathBuf` as an unparameterized
//! `os.PathLike`, and raw identifiers such as `r#final` leak.
use pyo3_stub_gen::{
    define_stub_info_gatherer, inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

fn stub_type_bool() -> TypeInfo {
    TypeInfo::builtin("bool")
}

fn stub_type_bytes() -> TypeInfo {
    TypeInfo::builtin("bytes")
}

fn stub_type_chunk_context() -> TypeInfo {
    TypeInfo::builtin("tuple[bytes, bytes]")
}

fn stub_type_file_identity() -> TypeInfo {
    TypeInfo::builtin("tuple[int, int, str]")
}

fn stub_type_frame_records() -> TypeInfo {
    TypeInfo::builtin("list[tuple[int, str]]")
}

fn stub_type_hub_decision() -> TypeInfo {
    TypeInfo::builtin("tuple[str, str | None, bool]")
}

fn stub_type_identifier_clear_values() -> TypeInfo {
    TypeInfo::builtin("list[tuple[str, str | None]]")
}

fn stub_type_clinical_workflow_state() -> TypeInfo {
    TypeInfo::builtin("tuple[str, str, str]")
}

fn stub_type_int() -> TypeInfo {
    TypeInfo::builtin("int")
}

fn stub_type_list_bytes() -> TypeInfo {
    TypeInfo::builtin("list[bytes]")
}

fn stub_type_list_str() -> TypeInfo {
    TypeInfo::builtin("list[str]")
}

fn stub_type_object() -> TypeInfo {
    TypeInfo::builtin("object")
}

fn stub_type_optional_int() -> TypeInfo {
    TypeInfo::builtin("int | None")
}

fn stub_type_optional_str() -> TypeInfo {
    TypeInfo::builtin("str | None")
}

fn stub_type_path() -> TypeInfo {
    TypeInfo::with_module("pathlib.Path", "pathlib".into())
}

fn stub_type_str() -> TypeInfo {
    TypeInfo::builtin("str")
}

inventory::submit! {
    PyFunctionInfo {
        name: "build_expected_frame_records",
        args: &[
            ArgInfo { name: "frame_count", r#type: stub_type_int },
            ArgInfo { name: "ext", r#type: stub_type_str },
        ],
        r#return: stub_type_frame_records,
        doc: "",
        signature: Some("frame_count: int, ext: str = ..."),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "build_frame_records",
        args: &[
            ArgInfo { name: "paths", r#type: stub_type_list_str },
            ArgInfo { name: "relative_to", r#type: stub_type_str },
            ArgInfo { name: "zero_based", r#type: stub_type_bool },
        ],
        r#return: stub_type_frame_records,
        doc: "",
        signature: Some("paths: list[str], *, relative_to: str | None = ..., zero_based: bool = ..."),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "clinical_evidence_rejection",
        args: &[
            ArgInfo { name: "event", r#type: stub_type_str },
            ArgInfo { name: "identity_verified", r#type: stub_type_bool },
            ArgInfo { name: "report", r#type: stub_type_bool },
            ArgInfo { name: "identifiers_erased", r#type: stub_type_bool },
            ArgInfo { name: "legacy_exemption", r#type: stub_type_bool },
        ],
        r#return: stub_type_optional_str,
        doc: "Return the rejection token for missing event evidence.",
        signature: Some("event: str, identity_verified: bool, report: bool = False, *, identifiers_erased: bool = False, legacy_exemption: bool = False"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "reduce_clinical_workflow",
        args: &[
            ArgInfo { name: "privacy", r#type: stub_type_str },
            ArgInfo { name: "annotation", r#type: stub_type_str },
            ArgInfo { name: "release", r#type: stub_type_str },
            ArgInfo { name: "event", r#type: stub_type_str },
            ArgInfo { name: "raw_source_present", r#type: stub_type_bool },
        ],
        r#return: stub_type_clinical_workflow_state,
        doc: "",
        signature: Some("privacy: str, annotation: str, release: str, event: str, *, raw_source_present: bool = True"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "copy_file_descriptor_to_path",
        args: &[
            ArgInfo { name: "source_fd", r#type: stub_type_int },
            ArgInfo { name: "target_path", r#type: stub_type_path },
            ArgInfo { name: "chunk_size", r#type: stub_type_int },
        ],
        r#return: stub_type_int,
        doc: "",
        signature: Some("source_fd: int, target_path: pathlib.Path, chunk_size: int = ..."),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "decrypt_encrypted_file_range",
        args: &[
            ArgInfo { name: "path", r#type: stub_type_path },
            ArgInfo { name: "master_key", r#type: stub_type_bytes },
            ArgInfo { name: "start", r#type: stub_type_int },
            ArgInfo { name: "end", r#type: stub_type_int },
        ],
        r#return: stub_type_bytes,
        doc: "",
        signature: Some("path: pathlib.Path, master_key: bytes, start: int, end: int"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "direct_identifier_clear_values",
        args: &[ArgInfo { name: "record", r#type: stub_type_object }],
        r#return: stub_type_identifier_clear_values,
        doc: "Return the schema fields that still contain direct identifiers and their cleared representations.",
        signature: None, module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "encrypted_chunk_context",
        args: &[
            ArgInfo { name: "data", r#type: stub_type_bytes },
            ArgInfo { name: "counter", r#type: stub_type_int },
            ArgInfo { name: "ciphertext_length", r#type: stub_type_int },
            ArgInfo { name: "final", r#type: stub_type_bool },
        ],
        r#return: stub_type_chunk_context,
        doc: "Validate chunk geometry and return the shared nonce and associated data.",
        signature: Some("data: bytes, counter: int, ciphertext_length: int, final: bool"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "hub_export_integrity",
        args: &[
            ArgInfo { name: "present", r#type: stub_type_bool },
            ArgInfo { name: "approved", r#type: stub_type_bool },
            ArgInfo { name: "media_digest", r#type: stub_type_str },
            ArgInfo { name: "approval_digest", r#type: stub_type_str },
            ArgInfo { name: "verify", r#type: stub_type_bool },
            ArgInfo { name: "actual", r#type: stub_type_optional_str },
        ],
        r#return: stub_type_str,
        doc: "",
        signature: None, module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "raw_video_cleanup_blockers",
        args: &[
            ArgInfo { name: "active_lease", r#type: stub_type_bool },
            ArgInfo { name: "normalization_profile", r#type: stub_type_optional_str },
            ArgInfo { name: "source_timeline_present", r#type: stub_type_bool },
            ArgInfo { name: "quality_profile", r#type: stub_type_optional_str },
            ArgInfo { name: "hls_source", r#type: stub_type_optional_str },
            ArgInfo { name: "processed_source", r#type: stub_type_str },
            ArgInfo { name: "segment_timeline_valid", r#type: stub_type_bool },
        ],
        r#return: stub_type_list_str,
        doc: "",
        signature: None, module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "reduce_hub_transfer_event",
        args: &[
            ArgInfo { name: "current_state", r#type: stub_type_str },
            ArgInfo { name: "current_failure_class", r#type: stub_type_optional_str },
            ArgInfo { name: "event", r#type: stub_type_str },
            ArgInfo { name: "remote_status", r#type: stub_type_optional_str },
            ArgInfo { name: "failure_class", r#type: stub_type_optional_str },
        ],
        r#return: stub_type_hub_decision,
        doc: "Native hub transfer transition; callers hold the row lock and write only when applied.",
        signature: Some("current_state: str, current_failure_class: str | None, event: str, remote_status: str | None = None, failure_class: str | None = None"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "segment_status_with_history",
        args: &[
            ArgInfo { name: "created", r#type: stub_type_bool },
            ArgInfo { name: "validated", r#type: stub_type_bool },
            ArgInfo { name: "outside_removed", r#type: stub_type_bool },
            ArgInfo { name: "history", r#type: stub_type_optional_str },
        ],
        r#return: stub_type_str,
        doc: "",
        signature: None, module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "stable_file_identity",
        args: &[
            ArgInfo { name: "path", r#type: stub_type_path },
            ArgInfo { name: "chunk_size", r#type: stub_type_int },
            ArgInfo { name: "master_keys", r#type: stub_type_list_bytes },
            ArgInfo { name: "require_encrypted", r#type: stub_type_bool },
        ],
        r#return: stub_type_file_identity,
        doc: "",
        signature: Some("path: pathlib.Path, chunk_size: int = ..., master_keys: list[bytes] = ..., *, require_encrypted: bool = False"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "transition_import_processing_stack",
        args: &[ArgInfo { name: "payload", r#type: stub_type_str }, ArgInfo { name: "event", r#type: stub_type_str }, ArgInfo { name: "media_id", r#type: stub_type_optional_int }, ArgInfo { name: "source_sha256", r#type: stub_type_optional_str }],
        r#return: stub_type_str, doc: "Validate and advance a durable import processing stack.", signature: Some("payload: str, event: str, media_id: int | None = None, source_sha256: str | None = None"), module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "encryption_status",
        args: &[ArgInfo { name: "path", r#type: stub_type_path }],
        r#return: stub_type_str,
        doc: "",
        signature: Some("path: pathlib.Path"),
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "is_lx_encrypted_file",
        args: &[ArgInfo { name: "path", r#type: stub_type_path }],
        r#return: stub_type_bool,
        doc: "",
        signature: Some("path: pathlib.Path"),
        module: None,
    }
}

define_stub_info_gatherer!(stub_info);
