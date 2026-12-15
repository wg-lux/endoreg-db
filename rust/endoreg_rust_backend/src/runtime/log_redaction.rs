use pyo3::exceptions::{PyBaseException, PyUnicodeEncodeError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PySlice, PyString, PyType};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

const TRANSFER_SENSITIVE_KEYS: &[&str] = &["meta", "raw_text", "text"];
const TRANSFER_SENSITIVE_KEY_PARTS: &[&str] = &[
    "access_token",
    "anonymized_text",
    "authorization",
    "cookie",
    "credential",
    "csrf",
    "dob",
    "editor_payload",
    "first_name",
    "last_name",
    "master_key",
    "password",
    "patient_context",
    "private_key",
    "processing_snapshot",
    "provenance",
    "raw_meta",
    "raw_media",
    "refresh_token",
    "rendered_text",
    "request_body",
    "resource_rows",
    "secret",
    "session",
    "shared_secret",
    "token",
];
const HASHED_TRANSFER_IDENTIFIERS: &[&str] = &[
    "examination_hash",
    "local_database_id",
    "local_id",
    "node_key",
    "patient_hash",
    "portable_content_hash",
    "resource_hash",
    "source_node",
    "source_node_key",
    "target_node",
    "target_node_key",
    "transfer_key",
];

inventory::submit! {
    PyFunctionInfo {
        name: "structured_log_sensitive_key",
        args: &[],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Check the configured structured log sensitive key parts.",
        signature: Some("key: str, key_parts: tuple[str, ...]"),
        module: None,
    }
}

#[pyfunction]
pub(crate) fn structured_log_sensitive_key(
    key: &Bound<'_, PyAny>,
    key_parts: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let normalized = key.call_method0("lower")?;
    for part in key_parts.iter()? {
        if normalized.contains(part?)? {
            return Ok(true);
        }
    }
    Ok(false)
}

inventory::submit! {
    PyFunctionInfo {
        name: "redact_structured_log_string",
        args: &[
            ArgInfo { name: "value", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "sensitive", r#type: || TypeInfo::builtin("bool") },
            ArgInfo {
                name: "media_filename_pattern",
                r#type: || TypeInfo::with_module("re.Pattern[str]", "re".into()),
            },
            ArgInfo { name: "max_length", r#type: || TypeInfo::builtin("int") },
            ArgInfo {
                name: "hash_identifier",
                r#type: || TypeInfo::with_module("collections.abc.Callable[[object], str]", "collections.abc".into()),
            },
        ],
        r#return: || TypeInfo::builtin("str"),
        doc: "Sanitize a structured log string in policy order, preserving Python Unicode behavior.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn redact_structured_log_string<'py>(
    value: &Bound<'py, PyAny>,
    sensitive: bool,
    media_filename_pattern: &Bound<'py, PyAny>,
    max_length: isize,
    hash_identifier: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if sensitive {
        return Ok(PyString::new_bound(py, "<redacted:sensitive>").into_any());
    }
    let has_path_separator = match value.downcast_exact::<PyString>().ok().map(|s| s.to_str()) {
        Some(Ok(text)) => text.contains(['/', '\\']),
        Some(Err(error)) if !error.is_instance_of::<PyUnicodeEncodeError>(py) => return Err(error),
        _ => value.contains("/")? || value.contains("\\")?,
    };
    let reason = if has_path_separator {
        Some("path_like")
    } else if media_filename_pattern
        .call_method1("search", (value,))?
        .is_truthy()?
    {
        Some("media_filename")
    } else {
        None
    };
    if let Some(reason) = reason {
        let digest = hash_identifier.call1((value,))?;
        return PyString::new_bound(py, "<redacted:{}:sha256={}>")
            .call_method1("format", (reason, digest));
    }
    let length = value.len()?;
    if max_length < 0 || length > max_length as usize {
        let slice = py
            .get_type_bound::<PySlice>()
            .call1((py.None(), max_length, py.None()))?;
        let prefix = value.get_item(slice)?;
        let digest = hash_identifier.call1((value,))?;
        return PyString::new_bound(py, "{}...<truncated:sha256={}>")
            .call_method1("format", (prefix, digest));
    }
    Ok(value.clone())
}

inventory::submit! {
    PyFunctionInfo {
        name: "redact_structured_log_leaf",
        args: &[],
        r#return: || TypeInfo::with_module(
            "lx_dtypes.models.contracts.json_types.JsonValue",
            "lx_dtypes.models.contracts.json_types".into(),
        ),
        doc: "Project an already admitted non-container value to a safe log value.",
        signature: Some(
            "value: object, key: str | None, path_class: type[pathlib.Path], path_reference: collections.abc.Callable[[pathlib.Path], lx_dtypes.models.contracts.json_types.JsonObject], sanitize_log_string: collections.abc.Callable[..., str]",
        ),
        module: None,
    }
}

#[pyfunction]
#[pyo3(signature=(value, key, path_class, path_reference, sanitize_log_string))]
pub(crate) fn redact_structured_log_leaf<'py>(
    value: &Bound<'py, PyAny>,
    key: &Bound<'py, PyAny>,
    path_class: &Bound<'py, PyType>,
    path_reference: &Bound<'py, PyAny>,
    sanitize_log_string: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if value.is_instance(path_class.as_any())? {
        return path_reference.call1((value,));
    }
    if value.is_instance(py.get_type_bound::<PyBytes>().as_any())? {
        let output = PyDict::new_bound(py);
        output.set_item("bytes_redacted", true)?;
        output.set_item("length", value.len()?)?;
        return Ok(output.into_any());
    }
    let sanitize = |text: &Bound<'py, PyAny>| {
        let keywords = PyDict::new_bound(py);
        keywords.set_item("key", key)?;
        sanitize_log_string.call((text,), Some(&keywords))
    };
    if value.is_instance(py.get_type_bound::<PyString>().as_any())? {
        return sanitize(value);
    }
    if value.is_instance(py.get_type_bound::<PyBaseException>().as_any())? {
        let output = PyDict::new_bound(py);
        output.set_item("type", value.getattr("__class__")?.getattr("__name__")?)?;
        output.set_item("message", sanitize(value.str()?.as_any())?)?;
        return Ok(output.into_any());
    }
    if value.is_instance(py.get_type_bound::<PyInt>().as_any())?
        || value.is_instance(py.get_type_bound::<PyFloat>().as_any())?
        || value.is_instance(py.get_type_bound::<PyBool>().as_any())?
        || value.is_none()
    {
        return Ok(value.clone());
    }
    value.str().map(Bound::into_any)
}

inventory::submit! {
    PyFunctionInfo {
        name: "structured_log_collection_items",
        args: &[],
        r#return: || TypeInfo::with_module("collections.abc.Iterable[object]", "collections.abc".into()),
        doc: "Prepare the original bounded collection slice before recursive rendering.",
        signature: Some("value: list[object] | tuple[object, ...] | set[object] | frozenset[object]"),
        module: None,
    }
}

#[pyfunction]
pub(crate) fn structured_log_collection_items<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    let list_type = py.get_type_bound::<PyList>();
    let items = if value.is_instance(list_type.as_any())? {
        value.clone()
    } else {
        list_type.call1((value,))?
    };
    // Slicing retains Python list-subclass overrides and defers iteration to the caller.
    let slice = py
        .get_type_bound::<PySlice>()
        .call1((py.None(), 100, py.None()))?;
    items.get_item(slice)
}

inventory::submit! {
    PyFunctionInfo {
        name: "structured_log_default_message",
        args: &[],
        r#return: || TypeInfo::builtin("str"),
        doc: "Select the default event message, preferring a reason to a status.",
        signature: Some(
            "event: str, payload: collections.abc.Mapping[str, lx_dtypes.models.contracts.json_types.JsonValue]",
        ),
        module: None,
    }
}

#[pyfunction]
pub(crate) fn structured_log_default_message<'py>(
    event: &Bound<'py, PyAny>,
    payload: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    for (field, template) in [("reason", "{} reason={}"), ("status", "{} status={}")] {
        let detail = payload.call_method1("get", (field,))?;
        if detail.is_instance(event.py().get_type_bound::<PyString>().as_any())?
            && detail.is_truthy()?
        {
            return PyString::new_bound(event.py(), template)
                .call_method1("format", (event, detail));
        }
    }
    Ok(event.clone())
}

fn normalize_transfer_key_bytes(lowered: &[u8]) -> String {
    let mut normalized = String::new();
    let mut needs_separator = false;
    for &byte in lowered {
        if byte.is_ascii_lowercase() || byte.is_ascii_digit() {
            if needs_separator {
                normalized.push('_');
                needs_separator = false;
            }
            normalized.push(char::from(byte));
        } else {
            needs_separator = !normalized.is_empty();
        }
    }
    normalized
}

fn normalized_transfer_key(key: &Bound<'_, PyAny>) -> PyResult<String> {
    let lowered = key
        .str()?
        .call_method0("strip")?
        .call_method0("lower")?
        .downcast_into::<PyString>()?;
    match lowered.to_str() {
        Ok(text) => Ok(normalize_transfer_key_bytes(text.as_bytes())),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(key.py()) => {
            let bytes = lowered
                .call_method1("encode", ("utf-8", "surrogatepass"))?
                .downcast_into::<PyBytes>()?;
            Ok(normalize_transfer_key_bytes(bytes.as_bytes()))
        }
        Err(error) => Err(error),
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "transfer_log_sensitive_key",
        args: &[ArgInfo { name: "key", r#type: || TypeInfo::builtin("object") }],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Detect keys whose transfer values must be suppressed before conversion.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn transfer_log_sensitive_key(key: &Bound<'_, PyAny>) -> PyResult<bool> {
    let normalized = normalized_transfer_key(key)?;
    Ok(TRANSFER_SENSITIVE_KEYS.contains(&normalized.as_str())
        || TRANSFER_SENSITIVE_KEY_PARTS
            .iter()
            .any(|part| normalized.contains(part)))
}

inventory::submit! {
    PyFunctionInfo {
        name: "transfer_log_hashes_key",
        args: &[ArgInfo { name: "key", r#type: || TypeInfo::builtin("object") }],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Detect transfer identifier keys whose scalar representation must be hashed.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn transfer_log_hashes_key(key: &Bound<'_, PyAny>) -> PyResult<bool> {
    let normalized = normalized_transfer_key(key)?;
    Ok(HASHED_TRANSFER_IDENTIFIERS.contains(&normalized.as_str()))
}
