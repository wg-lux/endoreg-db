use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo, TypeInfo};

fn is_nonblank(text: &Bound<'_, PyAny>) -> PyResult<bool> {
    // Keep Python's whitespace and surrogate semantics at the text boundary.
    text.call_method0("strip")?.is_truthy()
}

fn stored_text<'py>(text: Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyString>>> {
    if text.is_truthy()? && is_nonblank(&text)? {
        return Ok(Some(text.downcast_into::<PyString>()?));
    }
    Ok(None)
}

inventory::submit! {
    PyFunctionInfo {
        name: "select_report_materialization_text",
        args: &[],
        r#return: || TypeInfo::with_module("typing.Optional[str]", "typing".into()),
        doc: "Select the original nonblank report text, reading lower-priority sources only when needed.",
        signature: Some("report_text: str | None, read_payload_text: typing.Callable[[], object], read_sensitive_text: typing.Callable[[], str | None], allow_empty: bool"),
        module: None,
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
    if let Ok(text) = read_payload_text.call0()?.downcast_into::<PyString>() {
        if is_nonblank(text.as_any())? {
            return Ok(Some(text));
        }
    }
    if let Some(text) = stored_text(read_sensitive_text.call0()?)? {
        return Ok(Some(text));
    }
    Ok(allow_empty.then(|| PyString::new_bound(report_text.py(), "")))
}
