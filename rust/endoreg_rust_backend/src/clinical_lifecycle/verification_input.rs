use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyString};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "normalize_sensitive_meta_verification_flag",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: || annotation("bool | None"),
        doc: "Recognize Boolean values and the established verification flag strings.",
        ..FUNCTION_STUB
    }
}

/// Recognize Boolean values and the established verification flag strings.
#[pyfunction]
pub(crate) fn normalize_sensitive_meta_verification_flag(
    value: &Bound<'_, PyAny>,
) -> PyResult<Option<bool>> {
    if let Ok(flag) = value.cast::<PyBool>() {
        return Ok(Some(flag.is_true()));
    }
    let Ok(text) = value.cast::<PyString>() else {
        return Ok(None);
    };
    let token = text
        .call_method0("strip")?
        .call_method0("lower")?
        .cast_into::<PyString>()?;
    match token.to_str() {
        Ok("true" | "1" | "yes") => Ok(Some(true)),
        Ok("false" | "0" | "no") => Ok(Some(false)),
        Ok(_) => Ok(None),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(value.py()) => Ok(None),
        Err(error) => Err(error),
    }
}

/// False is an explicit update, so check presence rather than the flag value.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn has_sensitive_meta_verification_update(flags: (Option<bool>, Option<bool>)) -> bool {
    flags.0.is_some() || flags.1.is_some()
}
