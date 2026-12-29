//! Collects the `#[gen_stub_*]` declarations into endoreg_db/endoreg_rust_backend.pyi.
//!
//! Prefer `#[gen_stub_pyfunction]` on the binding itself. Declare a function here
//! only when pyo3-stub-gen would publish a weaker or invalid signature:
//! parameters with an explicit `#[pyo3(signature = ...)]` lose their types,
//! `Vec<u8>` is published as `Sequence[int]` instead of `bytes`, `&Bound<PyAny>`
//! as `Any` instead of `object`, `PathBuf` as an unparameterized
//! `os.PathLike`, and raw identifiers such as `r#final` leak.
use pyo3_stub_gen::{
    define_stub_info_gatherer, inventory,
    type_info::{ParameterDefault, ParameterInfo, ParameterKind, PyFunctionInfo},
    TypeInfo,
};

/// Fields that hand-written declarations never set; combine with `..FUNCTION_STUB`.
pub(crate) const FUNCTION_STUB: PyFunctionInfo = PyFunctionInfo {
    name: "",
    parameters: &[],
    r#return: pyo3_stub_gen::type_info::no_return_type_output,
    doc: "",
    module: None,
    is_async: false,
    deprecated: None,
    type_ignored: None,
    is_overload: false,
    file: file!(),
    line: line!(),
    column: column!(),
    index: 0,
};

pub(crate) const fn parameter(name: &'static str, type_info: fn() -> TypeInfo) -> ParameterInfo {
    ParameterInfo {
        name,
        kind: ParameterKind::PositionalOrKeyword,
        type_info,
        default: ParameterDefault::None,
    }
}

pub(crate) const fn keyword_only(parameter: ParameterInfo) -> ParameterInfo {
    ParameterInfo {
        kind: ParameterKind::KeywordOnly,
        ..parameter
    }
}

pub(crate) const fn with_default(parameter: ParameterInfo, value: fn() -> String) -> ParameterInfo {
    ParameterInfo {
        default: ParameterDefault::Expr {
            value,
            source_module: None,
        },
        ..parameter
    }
}

/// Publish a Python annotation verbatim and import the modules it names.
///
/// `TypeInfo::with_module` qualifies only plain type names, not compound expressions.
pub(crate) fn annotation(text: &str) -> TypeInfo {
    let mut published = TypeInfo::unqualified(text);
    for name in text.split(|c: char| !(c.is_ascii_alphanumeric() || c == '_' || c == '.')) {
        if let Some((module, _)) = name
            .rsplit_once('.')
            .filter(|(module, _)| !module.starts_with('.') && !module.is_empty())
        {
            published.import.insert(module.into());
        }
    }
    published
}

fn stub_type_bool() -> TypeInfo {
    annotation("bool")
}

fn stub_type_bytes() -> TypeInfo {
    annotation("bytes")
}

fn stub_type_chunk_context() -> TypeInfo {
    annotation("tuple[bytes, bytes]")
}

fn stub_type_file_identity() -> TypeInfo {
    annotation("tuple[int, int, str]")
}

fn stub_type_frame_records() -> TypeInfo {
    annotation("list[tuple[int, str]]")
}

fn stub_type_hub_decision() -> TypeInfo {
    annotation("tuple[str, str | None, bool]")
}

fn stub_type_identifier_clear_values() -> TypeInfo {
    annotation("list[tuple[str, str | None]]")
}

fn stub_type_clinical_workflow_state() -> TypeInfo {
    annotation("tuple[str, str, str]")
}

fn stub_type_int() -> TypeInfo {
    annotation("int")
}

fn stub_type_list_str() -> TypeInfo {
    annotation("list[str]")
}

fn stub_type_object() -> TypeInfo {
    annotation("object")
}

fn stub_type_optional_str() -> TypeInfo {
    annotation("str | None")
}

fn stub_type_str() -> TypeInfo {
    annotation("str")
}

inventory::submit! {
    PyFunctionInfo {
        name: "build_expected_frame_records",
        parameters: &[
            parameter("frame_count", || annotation("int")),
            with_default(parameter("ext", || annotation("str")), || "...".into()),
        ],
        r#return: stub_type_frame_records,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "build_frame_records",
        parameters: &[
            parameter("paths", || annotation("list[str]")),
            with_default(keyword_only(parameter("relative_to", || annotation("str | None"))), || "...".into()),
            with_default(keyword_only(parameter("zero_based", || annotation("bool"))), || "...".into()),
        ],
        r#return: stub_type_frame_records,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "clinical_evidence_rejection",
        parameters: &[
            parameter("event", || annotation("str")),
            parameter("identity_verified", || annotation("bool")),
            with_default(parameter("report", || annotation("bool")), || "False".into()),
            with_default(keyword_only(parameter("identifiers_erased", || annotation("bool"))), || "False".into()),
            with_default(keyword_only(parameter("legacy_exemption", || annotation("bool"))), || "False".into()),
        ],
        r#return: stub_type_optional_str,
        doc: "Return the rejection token for missing event evidence.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "reduce_clinical_workflow",
        parameters: &[
            parameter("privacy", || annotation("str")),
            parameter("annotation", || annotation("str")),
            parameter("release", || annotation("str")),
            parameter("event", || annotation("str")),
            with_default(keyword_only(parameter("raw_source_present", || annotation("bool"))), || "True".into()),
        ],
        r#return: stub_type_clinical_workflow_state,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "copy_file_descriptor_to_path",
        parameters: &[
            parameter("source_fd", || annotation("int")),
            parameter("target_path", || annotation("pathlib.Path")),
            with_default(parameter("chunk_size", || annotation("int")), || "...".into()),
        ],
        r#return: stub_type_int,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "decrypt_encrypted_file_range",
        parameters: &[
            parameter("path", || annotation("pathlib.Path")),
            parameter("master_key", || annotation("bytes")),
            parameter("start", || annotation("int")),
            parameter("end", || annotation("int")),
        ],
        r#return: stub_type_bytes,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "direct_identifier_clear_values",
        parameters: &[
            parameter("record", stub_type_object),
        ],
        r#return: stub_type_identifier_clear_values,
        doc: "Return the schema fields that still contain direct identifiers and their cleared representations.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "encrypted_chunk_context",
        parameters: &[
            parameter("data", || annotation("bytes")),
            parameter("counter", || annotation("int")),
            parameter("ciphertext_length", || annotation("int")),
            parameter("final", || annotation("bool")),
        ],
        r#return: stub_type_chunk_context,
        doc: "Validate chunk geometry and return the shared nonce and associated data.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "hub_export_integrity",
        parameters: &[
            parameter("present", stub_type_bool),
            parameter("approved", stub_type_bool),
            parameter("media_digest", stub_type_str),
            parameter("approval_digest", stub_type_str),
            parameter("verify", stub_type_bool),
            parameter("actual", stub_type_optional_str),
        ],
        r#return: stub_type_str,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "raw_video_cleanup_blockers",
        parameters: &[
            parameter("active_lease", stub_type_bool),
            parameter("normalization_profile", stub_type_optional_str),
            parameter("source_timeline_present", stub_type_bool),
            parameter("quality_profile", stub_type_optional_str),
            parameter("hls_source", stub_type_optional_str),
            parameter("processed_source", stub_type_str),
            parameter("segment_timeline_valid", stub_type_bool),
        ],
        r#return: stub_type_list_str,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "reduce_hub_transfer_event",
        parameters: &[
            parameter("current_state", || annotation("str")),
            parameter("current_failure_class", || annotation("str | None")),
            parameter("event", || annotation("str")),
            with_default(parameter("remote_status", || annotation("str | None")), || "None".into()),
            with_default(parameter("failure_class", || annotation("str | None")), || "None".into()),
        ],
        r#return: stub_type_hub_decision,
        doc: "Native hub transfer transition; callers hold the row lock and write only when applied.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "segment_status_with_history",
        parameters: &[
            parameter("created", stub_type_bool),
            parameter("validated", stub_type_bool),
            parameter("outside_removed", stub_type_bool),
            parameter("history", stub_type_optional_str),
        ],
        r#return: stub_type_str,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "stable_file_identity",
        parameters: &[
            parameter("path", || annotation("pathlib.Path")),
            with_default(parameter("chunk_size", || annotation("int")), || "...".into()),
            with_default(parameter("master_keys", || annotation("list[bytes]")), || "...".into()),
            with_default(keyword_only(parameter("require_encrypted", || annotation("bool"))), || "False".into()),
        ],
        r#return: stub_type_file_identity,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "transition_import_processing_stack",
        parameters: &[
            parameter("payload", || annotation("str")),
            parameter("event", || annotation("str")),
            with_default(parameter("media_id", || annotation("int | None")), || "None".into()),
            with_default(parameter("source_sha256", || annotation("str | None")), || "None".into()),
        ],
        r#return: stub_type_str,
        doc: "Validate and advance a durable import processing stack.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "encryption_status",
        parameters: &[
            parameter("path", || annotation("pathlib.Path")),
        ],
        r#return: stub_type_str,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "is_lx_encrypted_file",
        parameters: &[
            parameter("path", || annotation("pathlib.Path")),
        ],
        r#return: stub_type_bool,
        doc: "",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "decide_idle_retraining",
        parameters: &[
            keyword_only(parameter("runs_queued_this_tick", || annotation("int"))),
            keyword_only(parameter("open_training_runs", || annotation("int"))),
            keyword_only(parameter("busy_queue_jobs", || annotation("typing.Optional[int]"))),
            keyword_only(parameter("quiet_seconds", || annotation("int"))),
            keyword_only(parameter("gpu_utilization_percent", || annotation("typing.Optional[float]"))),
            keyword_only(parameter("gpu_free_memory_fraction", || annotation("typing.Optional[float]"))),
            keyword_only(parameter("reviewed_segment_count", || annotation("int"))),
            keyword_only(parameter("previous_reviewed_segment_count", || annotation("typing.Optional[int]"))),
            keyword_only(parameter("last_run_epoch", || annotation("typing.Optional[float]"))),
            keyword_only(parameter("now_epoch", || annotation("float"))),
            keyword_only(parameter("min_quiet_seconds", || annotation("int"))),
            keyword_only(parameter("max_gpu_utilization_percent", || annotation("float"))),
            keyword_only(parameter("min_gpu_free_memory_fraction", || annotation("float"))),
            keyword_only(parameter("min_new_reviewed_segments", || annotation("int"))),
            keyword_only(parameter("cooldown_seconds", || annotation("int"))),
            keyword_only(parameter("max_runs_per_tick", || annotation("int"))),
            keyword_only(parameter("require_gpu", || annotation("bool"))),
        ],
        r#return: stub_type_str,
        doc: "Decide whether idle active-learning retraining may start for one dataset.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "observe_idle_quiet",
        parameters: &[
            keyword_only(parameter("busy_queue_jobs", || annotation("typing.Optional[int]"))),
            keyword_only(parameter("gpu_utilization_percent", || annotation("typing.Optional[float]"))),
            keyword_only(parameter("last_busy_epoch", || annotation("typing.Optional[float]"))),
            keyword_only(parameter("now_epoch", || annotation("float"))),
            keyword_only(parameter("max_gpu_utilization_percent", || annotation("float"))),
        ],
        r#return: || annotation("tuple[int, bool]"),
        doc: "Return (quiet_seconds, busy_now); the caller stores `now` as last busy when busy.",
        ..FUNCTION_STUB
    }
}

define_stub_info_gatherer!(gather_stubs);

pub fn stub_info() -> pyo3_stub_gen::Result<pyo3_stub_gen::StubInfo> {
    gather_stubs()
}

#[test]
fn staged_stub_matches_packaged_extension() -> pyo3_stub_gen::Result<()> {
    let packaged = pyo3_stub_gen::pyproject::PyProject::parse_toml(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../pyproject.toml"),
    )?;
    let staging = pyo3_stub_gen::pyproject::PyProject::parse_toml(
        std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("pyproject.toml"),
    )?;
    let staged = stub_info()?;
    // Callers must pass every argument, including those that accept None.
    let required = |parameters: &pyo3_stub_gen::generate::Parameters| {
        parameters
            .iter_entries()
            .filter(|parameter| {
                parameter.default == pyo3_stub_gen::generate::ParameterDefault::None
            })
            .count()
    };
    for (name, count) in [("decide_lease", 5), ("propose_lease_claim", 4)] {
        let lease = staged
            .modules
            .values()
            .find_map(|module| module.function.get(name))
            .and_then(|overloads| overloads.first())
            .expect("lease stub");
        assert_eq!(lease.parameters.iter_entries().count(), count);
        assert_eq!(required(&lease.parameters), count);
    }
    let table = staged
        .modules
        .values()
        .flat_map(|module| module.class.values())
        .find(|class| class.name == "TableDocument")
        .expect("TableDocument stub");
    // Trailing options default to None at runtime, so the stub publishes them as optional.
    for (name, count, mandatory) in [("layout", 5, 2), ("rows", 3, 2)] {
        let method = table
            .methods
            .get(name)
            .and_then(|overloads| overloads.first())
            .expect("table method");
        assert_eq!(method.parameters.iter_entries().count(), count);
        assert_eq!(required(&method.parameters), mandatory);
    }
    assert_eq!(staging.python_source(), None);
    assert_eq!(
        packaged.module_name(),
        format!("endoreg_db.{}", staging.module_name())
    );
    Ok(())
}
