use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::types::{PyInt, PyString};
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

fn decimal_token(py: Python<'_>, text: &str) -> PyResult<bool> {
    if text.is_ascii() {
        return Ok(!text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit()));
    }
    PyString::new(py, text).call_method0("isdecimal")?.extract()
}

fn range_error<'py>(
    py: Python<'py>,
    template: &str,
    args: impl pyo3::call::PyCallArgs<'py>,
) -> PyResult<PyErr> {
    let message = PyString::new(py, template).call_method1("format", args)?;
    Ok(validation_error((message.unbind(),)))
}

/// Parse and clamp one inclusive byte range using Python's exact integer semantics.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_http_byte_range<'py>(
    py: Python<'py>,
    range_header: &Bound<'py, PyString>,
    file_size: &Bound<'py, PyInt>,
) -> PyResult<(Py<PyInt>, Py<PyInt>)> {
    let stripped = range_header
        .call_method0("strip")?
        .cast_into::<PyString>()?;
    let invalid = || range_error(py, "Invalid Range header: {}", (range_header,));
    let text = match stripped.to_str() {
        Ok(text) => text,
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(py) => {
            return Err(invalid()?);
        }
        Err(error) => return Err(error),
    };
    let Some((start_text, end_text)) = text
        .strip_prefix("bytes=")
        .and_then(|range| range.split_once('-'))
    else {
        return Err(invalid()?);
    };
    if !decimal_token(py, start_text)? || (!end_text.is_empty() && !decimal_token(py, end_text)?) {
        return Err(invalid()?);
    }

    let py_int = py.get_type::<PyInt>();
    let start = py_int.call1((start_text,))?.cast_into::<PyInt>()?;
    let mut end = if end_text.is_empty() {
        file_size.sub(1)?.cast_into::<PyInt>()?
    } else {
        py_int.call1((end_text,))?.cast_into::<PyInt>()?
    };
    if start.ge(file_size)? {
        return Err(range_error(
            py,
            "Range start {} is outside file size {}",
            (&start, file_size),
        )?);
    }
    if end.lt(&start)? {
        return Err(range_error(
            py,
            "Range end {} precedes start {}",
            (&end, &start),
        )?);
    }
    if end.ge(file_size)? {
        end = file_size.sub(1)?.cast_into::<PyInt>()?;
    }
    Ok((start.unbind(), end.unbind()))
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_http_byte_response",
        parameters: &[
            parameter("range_header", || annotation("str | None")),
            parameter("file_size", || annotation("int")),
        ],
        r#return: || annotation("tuple[int, int, int, int, str | None]"),
        doc: "Plan one byte response without allocating or reading its body.",
        ..FUNCTION_STUB
    }
}

type ByteResponsePlan = (u16, Py<PyInt>, Py<PyInt>, Py<PyInt>, Option<String>);

/// Plan one byte response without allocating or reading its body.
#[pyfunction(signature = (range_header, file_size))]
pub(crate) fn plan_http_byte_response<'py>(
    py: Python<'py>,
    range_header: Option<&Bound<'py, PyString>>,
    file_size: &Bound<'py, PyInt>,
) -> PyResult<ByteResponsePlan> {
    if let Some(header) = range_header {
        let (start, end) = parse_http_byte_range(py, header, file_size)?;
        let length = end
            .bind(py)
            .sub(start.bind(py))?
            .add(1)?
            .cast_into::<PyInt>()?;
        let content_range = PyString::new(py, "bytes {}-{}/{}")
            .call_method1("format", (start.bind(py), end.bind(py), file_size))?
            .extract()?;
        return Ok((206, start, end, length.unbind(), Some(content_range)));
    }

    let start = 0.into_bound_py_any(py)?.cast_into::<PyInt>()?;
    let end = file_size.sub(1)?.cast_into::<PyInt>()?;
    Ok((
        200,
        start.unbind(),
        end.unbind(),
        file_size.clone().unbind(),
        None,
    ))
}
