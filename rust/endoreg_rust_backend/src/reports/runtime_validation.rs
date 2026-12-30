use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyString};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, TypeInfo};

fn report_result_type() -> TypeInfo {
    annotation("lx_dtypes.models.contracts.patient_examination_report.ReportJsonObject")
}

/// Trim the published terminology identity and require both components.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_report_runtime_terminology<'py>(
    module_name: &Bound<'py, PyString>,
    version: &Bound<'py, PyString>,
) -> PyResult<Option<(Bound<'py, PyString>, Bound<'py, PyString>)>> {
    let module_name = module_name.call_method0("strip")?.cast_into::<PyString>()?;
    let version = version.call_method0("strip")?.cast_into::<PyString>()?;
    Ok((!module_name.is_empty()? && !version.is_empty()?).then_some((module_name, version)))
}

inventory::submit! {
    PyFunctionInfo {
        name: "report_runtime_terminology_matches",
        parameters: &[
            parameter("module_name", || annotation("str")),
            parameter("version", || annotation("str")),
            parameter("persisted_module", || annotation("str | None")),
            parameter("persisted_version", || annotation("str | None")),
        ],
        r#return: || annotation("bool"),
        doc: "Compare the published identity with the unmodified ledger values.",
        ..FUNCTION_STUB
    }
}

/// Compare the published identity with the unmodified ledger values.
#[pyfunction]
#[pyo3(signature = (module_name, version, persisted_module, persisted_version))]
pub(crate) fn report_runtime_terminology_matches(
    module_name: &Bound<'_, PyString>,
    version: &Bound<'_, PyString>,
    persisted_module: Option<&Bound<'_, PyString>>,
    persisted_version: Option<&Bound<'_, PyString>>,
) -> PyResult<bool> {
    match (persisted_module, persisted_version) {
        (Some(persisted_module), Some(persisted_version)) => {
            Ok(!persisted_module.as_any().ne(module_name.as_any())?
                && !persisted_version.as_any().ne(version.as_any())?)
        }
        _ => Ok(false),
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "report_runtime_validation_result_is_admitted",
        parameters: &[
            parameter("result", report_result_type),
        ],
        r#return: || annotation("bool"),
        doc: "Admit only the explicit Boolean true from the published report validator.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn report_runtime_validation_result_is_admitted(
    result: &Bound<'_, PyDict>,
) -> PyResult<bool> {
    let admitted = PyBool::new(result.py(), true);
    Ok(result
        .get_item("ok")?
        .is_some_and(|value| value.is(admitted.as_any())))
}

inventory::submit! {
    PyFunctionInfo {
        name: "report_runtime_validation_issue",
        parameters: &[
            parameter("code", || annotation(concat!(
                    "typing.Literal[\"missing_knowledge_base_identity\", ",
                    "\"invalid_persisted_report_ledger\", \"knowledge_base_identity_mismatch\", ",
                    "\"report_template_validation_unavailable\"]",
                ))),
        ],
        r#return: report_result_type,
        doc: "Construct the localized host failure payload for report runtime validation.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn report_runtime_validation_issue<'py>(
    py: Python<'py>,
    code: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let message = match code {
        "missing_knowledge_base_identity" => {
            "Ein finaler Bericht benötigt eine festgelegte Terminologie (Modul und Version)."
        }
        "invalid_persisted_report_ledger" => "Der gespeicherte Berichtsdatensatz ist ungültig.",
        "knowledge_base_identity_mismatch" => {
            "Gespeicherter Berichtsdatensatz und Untersuchung verwenden unterschiedliche Terminologien."
        }
        "report_template_validation_unavailable" => {
            "Die versionierte Berichtsvorlage konnte nicht geprüft werden."
        }
        _ => return Err(PyValueError::new_err("Unknown report runtime validation issue")),
    };
    let issue = PyDict::new(py);
    issue.set_item("code", code)?;
    issue.set_item("message", message)?;
    let result = PyDict::new(py);
    result.set_item("ok", false)?;
    result.set_item("issues", vec![issue])?;
    Ok(result)
}
