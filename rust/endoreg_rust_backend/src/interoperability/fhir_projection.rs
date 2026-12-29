use crate::errors::NativeError;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::PyInt;
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

fn collapse_code_separators(lowered: &[u8]) -> Result<String, NativeError> {
    let mut code = String::with_capacity(lowered.len());
    let mut in_separator = false;
    for &byte in lowered {
        if byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'.' | b'-') {
            code.push(char::from(byte));
            in_separator = false;
        } else if !in_separator {
            code.push('-');
            in_separator = true;
        }
    }
    let trimmed = code.trim_matches('-');
    if trimmed.is_empty() {
        return Err(NativeError::validation(
            "terminology name cannot be converted to a FHIR code".into(),
        ));
    }
    Ok(trimmed.to_owned())
}

/// Collapse unsupported characters after Python Unicode whitespace and case normalization.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_fhir_code(py: Python<'_>, lowered: PyBackedBytes) -> PyResult<String> {
    py.detach(move || collapse_code_separators(&lowered))
        .map_err(Into::into)
}

/// Preserve the historical signed slice bound for an already computed digest.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_id_digest_suffix(digest: &str, prefix_length: usize) -> String {
    const SUFFIX_BUDGET: usize = 63;
    let limit = if prefix_length <= SUFFIX_BUDGET {
        SUFFIX_BUDGET - prefix_length
    } else {
        digest
            .chars()
            .count()
            .saturating_sub(prefix_length - SUFFIX_BUDGET)
    };
    digest.chars().take(limit).collect()
}

type PageOffsets<'py> = (Option<Bound<'py, PyInt>>, Option<Bound<'py, PyInt>>);

/// Return next and previous offsets using the caller's unbounded Python integers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_page_navigation<'py>(
    offset: &Bound<'py, PyInt>,
    count: &Bound<'py, PyInt>,
    total: &Bound<'py, PyInt>,
) -> PyResult<PageOffsets<'py>> {
    let end = offset.as_any().add(count.as_any())?;
    let next = if end.lt(total.as_any())? {
        Some(end.cast_into::<PyInt>()?)
    } else {
        None
    };
    let previous = if offset.gt(0)? {
        let start = offset.as_any().sub(count.as_any())?;
        let start = if start.lt(0)? {
            let zero: Py<PyAny> = 0.into_py_any(offset.py())?;
            zero.into_bound(offset.py())
        } else {
            start
        };
        Some(start.cast_into::<PyInt>()?)
    } else {
        None
    };
    Ok((next, previous))
}
