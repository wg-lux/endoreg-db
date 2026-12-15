use crate::errors::validation_error;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

inventory::submit! {
    PyFunctionInfo {
        name: "prepare_report_ledger_payload",
        args: &[ArgInfo {
            name: "candidate",
            r#type: || TypeInfo::with_module(
                "dict[str, lx_dtypes.models.contracts.json_types.JsonValue]",
                "lx_dtypes.models.contracts.json_types".into(),
            ),
        }],
        r#return: || TypeInfo::builtin("None"),
        doc: "Normalize terminology identity on the private report ledger candidate.",
        signature: None,
        module: None,
    }
}

/// Normalize terminology identity on the private report ledger candidate.
#[pyfunction]
pub(crate) fn prepare_report_ledger_payload(candidate: &Bound<'_, PyDict>) -> PyResult<()> {
    if candidate.is_empty() {
        return Err(validation_error("dtypes_record must not be empty"));
    }
    let module = candidate.get_item("knowledge_base_module")?;
    let version = candidate.get_item("knowledge_base_version")?;
    for (field, value) in [
        ("knowledge_base_module", module),
        ("knowledge_base_version", version),
    ] {
        match value {
            Some(value) if value.is_truthy()? => candidate.set_item(field, value)?,
            _ => candidate.set_item(field, candidate.py().None())?,
        }
    }
    Ok(())
}

fn require_identity(
    actual: &Bound<'_, PyAny>,
    expected: &Bound<'_, PyAny>,
    message: &str,
) -> PyResult<()> {
    if actual.ne(expected)? {
        let py = actual.py();
        let detail = PyString::new_bound(py, message).call_method1("format", (actual, expected))?;
        let error = py.get_type_bound::<PyValueError>().call1((detail,))?;
        return Err(PyErr::from_value_bound(error));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_report_ledger_examination",
        args: &[
            ArgInfo { name: "actual", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "expected", r#type: || TypeInfo::builtin("str") },
        ],
        r#return: || TypeInfo::builtin("None"),
        doc: "Require the report ledger's examination to match the host examination.",
        signature: None,
        module: None,
    }
}

/// Require the report ledger's examination to match the host examination.
#[pyfunction]
pub(crate) fn validate_report_ledger_examination(
    actual: &Bound<'_, PyAny>,
    expected: &Bound<'_, PyAny>,
) -> PyResult<()> {
    require_identity(
        actual,
        expected,
        "dtypes_record examination does not match PatientExamination: '{}' != '{}'",
    )
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_report_ledger_members",
        args: &[
            ArgInfo { name: "patient", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "host_patient", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "host_examination", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "finding_examinations", r#type: || TypeInfo::with_module("collections.abc.Iterable[str]", "collections.abc".into()) },
            ArgInfo { name: "indication_examinations", r#type: || TypeInfo::with_module("collections.abc.Iterable[str]", "collections.abc".into()) },
        ],
        r#return: || TypeInfo::builtin("None"),
        doc: "Require the report patient and ordered findings and indications to match the host.",
        signature: None,
        module: None,
    }
}

/// Require the report patient and ordered findings and indications to match the host.
#[pyfunction]
pub(crate) fn validate_report_ledger_members(
    patient: &Bound<'_, PyAny>,
    host_patient: &Bound<'_, PyAny>,
    host_examination: &Bound<'_, PyAny>,
    finding_examinations: &Bound<'_, PyAny>,
    indication_examinations: &Bound<'_, PyAny>,
) -> PyResult<()> {
    require_identity(
        patient,
        host_patient,
        "dtypes_record patient does not match PatientExamination: '{}' != '{}'",
    )?;
    for (examinations, message) in [
        (
            finding_examinations,
            "dtypes_record patient finding belongs to another PatientExamination: '{}' != '{}'",
        ),
        (
            indication_examinations,
            "dtypes_record patient indication belongs to another PatientExamination: '{}' != '{}'",
        ),
    ] {
        for examination in examinations.iter()? {
            require_identity(&examination?, host_examination, message)?;
        }
    }
    Ok(())
}
