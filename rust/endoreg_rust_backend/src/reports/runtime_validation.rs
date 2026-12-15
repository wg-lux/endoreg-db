use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

fn report_result_type() -> TypeInfo {
    TypeInfo::with_module(
        "lx_dtypes.models.contracts.patient_examination_report.ReportJsonObject",
        "lx_dtypes.models.contracts.patient_examination_report".into(),
    )
}

/// Trim the published terminology identity and require both components.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_report_runtime_terminology<'py>(
    module_name: &Bound<'py, PyString>,
    version: &Bound<'py, PyString>,
) -> PyResult<Option<(Bound<'py, PyString>, Bound<'py, PyString>)>> {
    let module_name = module_name
        .call_method0("strip")?
        .downcast_into::<PyString>()?;
    let version = version.call_method0("strip")?.downcast_into::<PyString>()?;
    Ok((!module_name.is_empty()? && !version.is_empty()?).then_some((module_name, version)))
}

inventory::submit! {
    PyFunctionInfo {
        name: "report_runtime_terminology_matches",
        args: &[],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Compare the published identity with the unmodified ledger values.",
        signature: Some(
            "module_name: str, version: str, persisted_module: str | None, persisted_version: str | None"
        ),
        module: None,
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
        args: &[ArgInfo { name: "result", r#type: report_result_type }],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Admit only the explicit Boolean true from the published report validator.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn report_runtime_validation_result_is_admitted(
    result: &Bound<'_, PyDict>,
) -> PyResult<bool> {
    let admitted = PyBool::new_bound(result.py(), true);
    Ok(result
        .get_item("ok")?
        .is_some_and(|value| value.is(admitted.as_any())))
}

inventory::submit! {
    PyFunctionInfo {
        name: "report_runtime_validation_issue",
        args: &[ArgInfo {
            name: "code",
            r#type: || TypeInfo::with_module(
                concat!(
                    "typing.Literal[\"missing_knowledge_base_identity\", ",
                    "\"invalid_persisted_report_ledger\", \"knowledge_base_identity_mismatch\", ",
                    "\"report_template_validation_unavailable\"]",
                ),
                "typing".into(),
            ),
        }],
        r#return: report_result_type,
        doc: "Construct the localized host failure payload for report runtime validation.",
        signature: None,
        module: None,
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
    let issue = PyDict::new_bound(py);
    issue.set_item("code", code)?;
    issue.set_item("message", message)?;
    let result = PyDict::new_bound(py);
    result.set_item("ok", false)?;
    result.set_item("issues", vec![issue])?;
    Ok(result)
}
