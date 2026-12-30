use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::{PyBaseException, PyUnicodeEncodeError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PySlice, PyString, PyType};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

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
        parameters: &[
            parameter("key", || annotation("str")),
            parameter("key_parts", || annotation("tuple[str, ...]")),
        ],
        r#return: || annotation("bool"),
        doc: "Check the configured structured log sensitive key parts.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn structured_log_sensitive_key(
    key: &Bound<'_, PyAny>,
    key_parts: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let normalized = key.call_method0("lower")?;
    for part in key_parts.try_iter()? {
        if normalized.contains(part?)? {
            return Ok(true);
        }
    }
    Ok(false)
}

inventory::submit! {
    PyFunctionInfo {
        name: "redact_structured_log_string",
        parameters: &[
            parameter("value", || annotation("str")),
            parameter("sensitive", || annotation("bool")),
            parameter("media_filename_pattern", || annotation("re.Pattern[str]")),
            parameter("max_length", || annotation("int")),
            parameter("hash_identifier", || annotation("collections.abc.Callable[[object], str]")),
        ],
        r#return: || annotation("str"),
        doc: "Sanitize a structured log string in policy order, preserving Python Unicode behavior.",
        ..FUNCTION_STUB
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
        return Ok(PyString::new(py, "<redacted:sensitive>").into_any());
    }
    let has_path_separator = match value.cast_exact::<PyString>().ok().map(|s| s.to_str()) {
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
        return PyString::new(py, "<redacted:{}:sha256={}>")
            .call_method1("format", (reason, digest));
    }
    let length = value.len()?;
    if max_length < 0 || length > max_length as usize {
        let slice = py
            .get_type::<PySlice>()
            .call1((py.None(), max_length, py.None()))?;
        let prefix = value.get_item(slice)?;
        let digest = hash_identifier.call1((value,))?;
        return PyString::new(py, "{}...<truncated:sha256={}>")
            .call_method1("format", (prefix, digest));
    }
    Ok(value.clone())
}

inventory::submit! {
    PyFunctionInfo {
        name: "redact_structured_log_leaf",
        parameters: &[
            parameter("value", || annotation("object")),
            parameter("key", || annotation("str | None")),
            parameter("path_class", || annotation("type[pathlib.Path]")),
            parameter("path_reference", || annotation("collections.abc.Callable[[pathlib.Path], lx_dtypes.models.contracts.json_types.JsonObject]")),
            parameter("sanitize_log_string", || annotation("collections.abc.Callable[..., str]")),
        ],
        r#return: || annotation("lx_dtypes.models.contracts.json_types.JsonValue"),
        doc: "Project an already admitted non-container value to a safe log value.",
        ..FUNCTION_STUB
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
    if value.is_instance(py.get_type::<PyBytes>().as_any())? {
        let output = PyDict::new(py);
        output.set_item("bytes_redacted", true)?;
        output.set_item("length", value.len()?)?;
        return Ok(output.into_any());
    }
    let sanitize = |text: &Bound<'py, PyAny>| {
        let keywords = PyDict::new(py);
        keywords.set_item("key", key)?;
        sanitize_log_string.call((text,), Some(&keywords))
    };
    if value.is_instance(py.get_type::<PyString>().as_any())? {
        return sanitize(value);
    }
    if value.is_instance(py.get_type::<PyBaseException>().as_any())? {
        let output = PyDict::new(py);
        output.set_item("type", value.getattr("__class__")?.getattr("__name__")?)?;
        output.set_item("message", sanitize(value.str()?.as_any())?)?;
        return Ok(output.into_any());
    }
    if value.is_instance(py.get_type::<PyInt>().as_any())?
        || value.is_instance(py.get_type::<PyFloat>().as_any())?
        || value.is_instance(py.get_type::<PyBool>().as_any())?
        || value.is_none()
    {
        return Ok(value.clone());
    }
    value.str().map(Bound::into_any)
}

inventory::submit! {
    PyFunctionInfo {
        name: "structured_log_collection_items",
        parameters: &[
            parameter("value", || annotation("list[object] | tuple[object, ...] | set[object] | frozenset[object]")),
        ],
        r#return: || annotation("collections.abc.Iterable[object]"),
        doc: "Prepare the original bounded collection slice before recursive rendering.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn structured_log_collection_items<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    let list_type = py.get_type::<PyList>();
    let items = if value.is_instance(list_type.as_any())? {
        value.clone()
    } else {
        list_type.call1((value,))?
    };
    // Slicing retains Python list-subclass overrides and defers iteration to the caller.
    let slice = py
        .get_type::<PySlice>()
        .call1((py.None(), 100, py.None()))?;
    items.get_item(slice)
}

inventory::submit! {
    PyFunctionInfo {
        name: "structured_log_default_message",
        parameters: &[
            parameter("event", || annotation("str")),
            parameter("payload", || annotation("collections.abc.Mapping[str, lx_dtypes.models.contracts.json_types.JsonValue]")),
        ],
        r#return: || annotation("str"),
        doc: "Select the default event message, preferring a reason to a status.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn structured_log_default_message<'py>(
    event: &Bound<'py, PyAny>,
    payload: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    for (field, template) in [("reason", "{} reason={}"), ("status", "{} status={}")] {
        let detail = payload.call_method1("get", (field,))?;
        if detail.is_instance(event.py().get_type::<PyString>().as_any())? && detail.is_truthy()? {
            return PyString::new(event.py(), template).call_method1("format", (event, detail));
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
        .cast_into::<PyString>()?;
    match lowered.to_str() {
        Ok(text) => Ok(normalize_transfer_key_bytes(text.as_bytes())),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(key.py()) => {
            let bytes = lowered
                .call_method1("encode", ("utf-8", "surrogatepass"))?
                .cast_into::<PyBytes>()?;
            Ok(normalize_transfer_key_bytes(bytes.as_bytes()))
        }
        Err(error) => Err(error),
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "transfer_log_sensitive_key",
        parameters: &[
            parameter("key", || annotation("object")),
        ],
        r#return: || annotation("bool"),
        doc: "Detect keys whose transfer values must be suppressed before conversion.",
        ..FUNCTION_STUB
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
        parameters: &[
            parameter("key", || annotation("object")),
        ],
        r#return: || annotation("bool"),
        doc: "Detect transfer identifier keys whose scalar representation must be hashed.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn transfer_log_hashes_key(key: &Bound<'_, PyAny>) -> PyResult<bool> {
    let normalized = normalized_transfer_key(key)?;
    Ok(HASHED_TRANSFER_IDENTIFIERS.contains(&normalized.as_str()))
}
