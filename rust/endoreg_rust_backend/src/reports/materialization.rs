use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

fn is_nonblank(text: &Bound<'_, PyAny>) -> PyResult<bool> {
    // Keep Python's whitespace and surrogate semantics at the text boundary.
    text.call_method0("strip")?.is_truthy()
}

fn stored_text<'py>(text: Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyString>>> {
    if text.is_truthy()? && is_nonblank(&text)? {
        return Ok(Some(text.cast_into::<PyString>()?));
    }
    Ok(None)
}

inventory::submit! {
    PyFunctionInfo {
        name: "select_report_materialization_text",
        parameters: &[
            parameter("report_text", || annotation("str | None")),
            parameter("read_payload_text", || annotation("typing.Callable[[], object]")),
            parameter("read_sensitive_text", || annotation("typing.Callable[[], str | None]")),
            parameter("allow_empty", || annotation("bool")),
        ],
        r#return: || annotation("typing.Optional[str]"),
        doc: "Select the original nonblank report text, reading lower-priority sources only when needed.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn select_report_materialization_text<'py>(
    report_text: &Bound<'py, PyAny>,
    read_payload_text: &Bound<'py, PyAny>,
    read_sensitive_text: &Bound<'py, PyAny>,
    allow_empty: bool,
) -> PyResult<Option<Bound<'py, PyString>>> {
    if let Some(text) = stored_text(report_text.clone())? {
        return Ok(Some(text));
    }
    if let Ok(text) = read_payload_text.call0()?.cast_into::<PyString>() {
        if is_nonblank(text.as_any())? {
            return Ok(Some(text));
        }
    }
    if let Some(text) = stored_text(read_sensitive_text.call0()?)? {
        return Ok(Some(text));
    }
    Ok(allow_empty.then(|| PyString::new(report_text.py(), "")))
}
