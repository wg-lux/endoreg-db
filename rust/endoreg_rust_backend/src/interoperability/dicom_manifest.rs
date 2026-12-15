use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};

/// Return the first import replay conflict in the established validation order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn dicom_replay_conflict<'py>(
    py: Python<'py>,
    same_examination: bool,
    stored_digest: &Bound<'py, PyString>,
    requested_digest: &Bound<'py, PyString>,
    stored_status: &Bound<'py, PyString>,
    imported_status: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    if !same_examination {
        return Ok(Some(PyString::new_bound(
            py,
            "export_id belongs to another patient examination",
        )));
    }
    if stored_digest.as_any().ne(requested_digest.as_any())? {
        return Ok(Some(PyString::new_bound(
            py,
            "export_id was reused with different manifest content",
        )));
    }
    if stored_status.as_any().ne(imported_status.as_any())? {
        let status = stored_status.call_method1("__format__", ("",))?;
        let message = PyString::new_bound(py, "existing export is in non-imported status ");
        return Ok(Some(message.as_any().add(status)?.downcast_into()?));
    }
    Ok(None)
}

const MANIFEST_RECORD_STUB: fn() -> TypeInfo =
    || TypeInfo::builtin("tuple[int, str, dict[str, object], str]");

inventory::submit! {
    PyFunctionInfo {
        name: "dicom_manifest_needs_backfill",
        args: &[
            ArgInfo { name: "current", r#type: MANIFEST_RECORD_STUB },
            ArgInfo { name: "canonical", r#type: MANIFEST_RECORD_STUB },
        ],
        r#return: <bool as PyStubType>::type_output,
        doc: "Compare version, source, validated JSON and digest in order.",
        signature: None,
        module: None,
    }
}

/// Compare version, source, validated JSON and digest in order.
#[pyfunction]
pub(crate) fn dicom_manifest_needs_backfill<'py>(
    current: (
        Bound<'py, PyInt>,
        Bound<'py, PyString>,
        Bound<'py, PyDict>,
        Bound<'py, PyString>,
    ),
    canonical: (
        Bound<'py, PyInt>,
        Bound<'py, PyString>,
        Bound<'py, PyDict>,
        Bound<'py, PyString>,
    ),
) -> PyResult<bool> {
    Ok(current.0.as_any().ne(canonical.0.as_any())?
        || current.1.as_any().ne(canonical.1.as_any())?
        || current.2.as_any().ne(canonical.2.as_any())?
        || current.3.as_any().ne(canonical.3.as_any())?)
}
