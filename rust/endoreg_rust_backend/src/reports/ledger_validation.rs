use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "prepare_report_ledger_payload",
        parameters: &[
            parameter("candidate", || annotation("dict[str, lx_dtypes.models.contracts.json_types.JsonValue]")),
        ],
        r#return: || annotation("None"),
        doc: "Normalize terminology identity on the private report ledger candidate.",
        ..FUNCTION_STUB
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
        let detail = PyString::new(py, message).call_method1("format", (actual, expected))?;
        let error = py.get_type::<PyValueError>().call1((detail,))?;
        return Err(PyErr::from_value(error));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_report_ledger_examination",
        parameters: &[
            parameter("actual", || annotation("str")),
            parameter("expected", || annotation("str")),
        ],
        r#return: || annotation("None"),
        doc: "Require the report ledger's examination to match the host examination.",
        ..FUNCTION_STUB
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
        parameters: &[
            parameter("patient", || annotation("str")),
            parameter("host_patient", || annotation("str")),
            parameter("host_examination", || annotation("str")),
            parameter("finding_examinations", || annotation("collections.abc.Iterable[str]")),
            parameter("indication_examinations", || annotation("collections.abc.Iterable[str]")),
        ],
        r#return: || annotation("None"),
        doc: "Require the report patient and ordered findings and indications to match the host.",
        ..FUNCTION_STUB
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
        for examination in examinations.try_iter()? {
            require_identity(&examination?, host_examination, message)?;
        }
    }
    Ok(())
}
