//! Canonical medical-ledger receipt inputs and write admission rules.

use pyo3::exceptions::PyKeyError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};

fn field<'py>(row: &Bound<'py, PyDict>, name: &'static str) -> PyResult<Bound<'py, PyAny>> {
    row.get_item(name)?.ok_or_else(|| PyKeyError::new_err(name))
}

inventory::submit! {
    PyFunctionInfo {
        name: "canonical_medical_ledger_request_json",
        args: &[ArgInfo {
            name: "candidate",
            r#type: || TypeInfo::with_module(
                "dict[str, lx_dtypes.models.contracts.json_types.JsonValue]",
                "lx_dtypes.models.contracts.json_types".into(),
            ),
        }],
        r#return: PyBytes::type_output,
        doc: "Omit historical defaults from a private ledger dump and encode its canonical receipt bytes.",
        signature: None,
        module: None,
    }
}

/// Omit historical defaults from a private ledger dump and encode its canonical receipt bytes.
#[pyfunction]
pub(crate) fn canonical_medical_ledger_request_json<'py>(
    candidate: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyBytes>> {
    if field(candidate, "case_id")?.is_none() {
        candidate.del_item("case_id")?;
    }
    let medications = field(candidate, "medications")?.downcast_into::<PyList>()?;
    for medication in medications.iter() {
        let medication = medication.downcast_into::<PyDict>()?;
        for name in ["start_at", "end_at"] {
            if field(&medication, name)?.is_none() {
                medication.del_item(name)?;
            }
        }
        for name in [
            "pzn",
            "substances",
            "dosage_form",
            "dosage_form_code",
            "unit_code",
            "notes",
            "bound_note",
        ] {
            let value = field(&medication, name)?;
            if value.is_none() || value.downcast::<PyList>().is_ok_and(|list| list.is_empty()) {
                medication.del_item(name)?;
            }
        }
        let dosing = field(&medication, "dosing")?.downcast_into::<PyDict>()?;
        if dosing.values().iter().all(|value| value.is_none()) {
            medication.del_item("dosing")?;
        }
    }

    let schedules = field(candidate, "medication_schedules")?.downcast_into::<PyList>()?;
    for schedule in schedules.iter() {
        let schedule = schedule.downcast_into::<PyDict>()?;
        if !field(&schedule, "blocks")?.is_truthy()? {
            schedule.del_item("blocks")?;
        }
    }

    // Persisted receipt hashes include the exact Python float and Unicode encoding.
    let py = candidate.py();
    let options = PyDict::new_bound(py);
    options.set_item("sort_keys", true)?;
    options.set_item("separators", (",", ":"))?;
    options.set_item("ensure_ascii", false)?;
    options.set_item("allow_nan", false)?;
    Ok(py
        .import_bound("json")?
        .call_method("dumps", (candidate,), Some(&options))?
        .call_method1("encode", ("utf-8",))?
        .downcast_into()?)
}

/// Trim an idempotency key and require one to 255 Unicode characters.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_medical_ledger_idempotency_key<'py>(
    key: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let normalized = key.call_method0("strip")?.downcast_into::<PyString>()?;
    Ok((1..=255)
        .contains(&normalized.as_any().len()?)
        .then_some(normalized))
}

/// Recognize a retriable database lock failure without changing the Django exception.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn medical_ledger_lock_error_is_retryable(
    message: &Bound<'_, PyString>,
) -> PyResult<bool> {
    let normalized = message.call_method0("lower")?;
    for marker in [
        "database is locked",
        "database table is locked",
        "deadlock detected",
        "could not serialize access",
    ] {
        if normalized.contains(marker)? {
            return Ok(true);
        }
    }
    Ok(false)
}
