use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyString, PyTuple};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

const FORMULA_PREFIXES: [char; 7] = ['=', '+', '-', '@', '\t', '\r', '\n'];
static PY_FORMULA_PREFIXES: PyOnceLock<Py<PyTuple>> = PyOnceLock::new();

fn needs_formula_escape(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    let py = value.py();
    if let Ok(string) = value.cast_exact::<PyString>() {
        match string.to_str() {
            Ok(text) => return Ok(text.starts_with(FORMULA_PREFIXES.as_slice())),
            Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(py) => (),
            Err(error) => return Err(error),
        }
    } else if !value.is_instance(py.get_type::<PyString>().as_any())? {
        return Ok(false);
    }

    // Preserve str subclass dispatch and Python strings containing surrogates.
    let prefixes = PY_FORMULA_PREFIXES
        .get_or_try_init(py, || PyTuple::new(py, FORMULA_PREFIXES).map(Bound::unbind))?
        .bind(py);
    value.call_method1("startswith", (prefixes,))?.is_truthy()
}

inventory::submit! {
    PyFunctionInfo {
        name: "neutralize_csv_cells",
        parameters: &[
            parameter("row", || annotation("collections.abc.Iterable[object]")),
        ],
        r#return: || annotation("list[object]"),
        doc: "Neutralize spreadsheet formula prefixes while consuming a row in order.",
        ..FUNCTION_STUB
    }
}

/// Neutralize spreadsheet formula prefixes while consuming a row in order.
#[pyfunction]
pub(crate) fn neutralize_csv_cells<'py>(
    row: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut escaped = Vec::new();
    // A manual loop avoids requesting a Python iterator's length hint.
    for value in row.try_iter()? {
        let value = value?;
        let cell = if needs_formula_escape(&value)? {
            PyString::new(value.py(), "'").as_any().add(value)?
        } else {
            value
        };
        escaped.push(cell);
    }
    Ok(escaped)
}

/// Encode one row in the default Excel dialect used for annotation exports.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn encode_csv_row(py: Python<'_>, fields: Vec<PyBackedBytes>) -> Py<PyBytes> {
    let encoded = py.detach(move || {
        let mut row = Vec::new();
        for (index, field) in fields.iter().enumerate() {
            if index > 0 {
                row.push(b',');
            }
            let needs_quotes = (field.is_empty() && fields.len() == 1)
                || field
                    .iter()
                    .any(|byte| matches!(byte, b',' | b'"' | b'\r' | b'\n'));
            if needs_quotes {
                row.push(b'"');
                for &byte in field.iter() {
                    row.push(byte);
                    if byte == b'"' {
                        row.push(byte);
                    }
                }
                row.push(b'"');
            } else {
                row.extend_from_slice(field);
            }
        }
        row.extend_from_slice(b"\r\n");
        row
    });
    PyBytes::new(py, &encoded).unbind()
}
