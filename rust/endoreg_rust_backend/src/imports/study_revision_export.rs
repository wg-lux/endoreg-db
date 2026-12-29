use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

fn pointer_child(path: &[u8], component: &[u8]) -> Vec<u8> {
    let mut child = Vec::with_capacity(path.len() + component.len() + 1);
    child.extend_from_slice(path);
    child.push(b'/');
    for &byte in component {
        match byte {
            b'~' => child.extend_from_slice(b"~0"),
            b'/' => child.extend_from_slice(b"~1"),
            _ => child.push(byte),
        }
    }
    child
}

type RevisionLeaf = (Py<PyBytes>, Py<PyAny>, &'static str);

/// Flatten ordered JSON leaves without converting Python scalar values.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn study_revision_leaves(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    path: PyBackedBytes,
) -> PyResult<Vec<RevisionLeaf>> {
    let mut pending = vec![(path.as_ref().to_owned(), value.clone())];
    let mut leaves = Vec::new();
    while let Some((path, value)) = pending.pop() {
        let (cell, kind) = if let Ok(object) = value.cast::<PyDict>() {
            if !object.is_empty() {
                let mut children = Vec::with_capacity(object.len());
                for (key, child) in object.iter() {
                    let encoded = key
                        .cast::<PyString>()?
                        .call_method1("encode", ("utf-8", "surrogatepass"))?
                        .extract::<PyBackedBytes>()?;
                    children.push((encoded, child));
                }
                children.sort_by(|left, right| left.0.as_ref().cmp(right.0.as_ref()));
                pending.extend(
                    children
                        .into_iter()
                        .rev()
                        .map(|(key, child)| (pointer_child(&path, key.as_ref()), child)),
                );
                continue;
            }
            (py.None(), "empty_object")
        } else if let Ok(list) = value.cast::<PyList>() {
            if !list.is_empty() {
                pending.extend(list.iter().enumerate().rev().map(|(index, child)| {
                    (pointer_child(&path, index.to_string().as_bytes()), child)
                }));
                continue;
            }
            (py.None(), "empty_list")
        } else {
            let kind = if value.is_none() {
                "null"
            } else if value.is_instance_of::<PyBool>() {
                "boolean"
            } else if value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>() {
                "number"
            } else if value.is_instance_of::<PyString>() {
                "string"
            } else {
                return Err(PyTypeError::new_err(
                    "Revision export values must be JSON values",
                ));
            };
            (value.unbind(), kind)
        };
        leaves.push((PyBytes::new(py, &path).unbind(), cell, kind));
    }
    Ok(leaves)
}

/// Check the Excel text length and control-code limits in UTF-16 code units.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn study_workbook_text_is_lossless(py: Python<'_>, utf16_le: PyBackedBytes) -> bool {
    py.detach(move || {
        let (units, trailing) = utf16_le.as_chunks::<2>();
        trailing.is_empty()
            && units.len() <= 32767
            && units.iter().all(|bytes| {
                let unit = u16::from_le_bytes(*bytes);
                matches!(unit, 9 | 10 | 13 | 32..)
            })
    })
}
