use crate::errors::validation_error;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

const HISTORY_CONTRACT_MODULE: &str = "lx_dtypes.models.contracts.patient_examination_report";

fn finding_groups_type() -> TypeInfo {
    TypeInfo::with_module(
        "dict[int, list[lx_dtypes.models.contracts.patient_examination_report.PatientFindingHistoryData]]",
        HISTORY_CONTRACT_MODULE.into(),
    )
}

inventory::submit! {
    PyFunctionInfo {
        name: "group_report_history_findings",
        args: &[ArgInfo {
            name: "findings",
            r#type: || {
                let mut info = TypeInfo::with_module(
                    "collections.abc.Iterable[tuple[int, lx_dtypes.models.contracts.patient_examination_report.PatientFindingHistoryData]]",
                    HISTORY_CONTRACT_MODULE.into(),
                );
                info.import.insert("collections.abc".into());
                info
            },
        }],
        r#return: finding_groups_type,
        doc: "Group serialized findings in examination and finding order.",
        signature: None,
        module: None,
    }
}

/// Group serialized findings in examination and finding order.
#[pyfunction]
pub(crate) fn group_report_history_findings<'py>(
    findings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = findings.py();
    let grouped = PyDict::new_bound(py);
    for item in findings.iter()? {
        let (examination, finding) = item?.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
        if let Some(existing) = grouped.get_item(&examination)? {
            existing.downcast::<PyList>()?.append(finding)?;
        } else {
            grouped.set_item(examination, PyList::new_bound(py, [finding]))?;
        }
    }
    Ok(grouped)
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_report_history",
        args: &[
            ArgInfo { name: "patient", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "examination", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "limit", r#type: || TypeInfo::builtin("int") },
            ArgInfo {
                name: "prior_examinations",
                r#type: || TypeInfo::with_module(
                    "collections.abc.Iterable[tuple[int, int | None, str | None, str | None, str | None, str | None]]",
                    "collections.abc".into(),
                ),
            },
            ArgInfo { name: "findings_by_examination", r#type: finding_groups_type },
        ],
        r#return: || TypeInfo::with_module(
            "lx_dtypes.models.contracts.patient_examination_report.PatientExaminationHistoryContextData",
            HISTORY_CONTRACT_MODULE.into(),
        ),
        doc: "Project ordered examination facts and findings to the report history contract.",
        signature: None,
        module: None,
    }
}

type PriorExamination<'py> = (
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
);

/// Project ordered examination facts and findings to the report history contract.
#[pyfunction]
pub(crate) fn project_report_history<'py>(
    patient: &Bound<'py, PyAny>,
    examination: &Bound<'py, PyAny>,
    limit: &Bound<'py, PyAny>,
    prior_examinations: &Bound<'py, PyAny>,
    findings_by_examination: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = patient.py();
    let previous_examinations = PyList::empty_bound(py);
    for item in prior_examinations.iter()? {
        let (id, examination_id, name, name_de, date_start, date_end) =
            item?.extract::<PriorExamination<'_>>()?;
        let previous = PyDict::new_bound(py);
        previous.set_item("patient_examination_id", &id)?;
        previous.set_item("examination_id", examination_id)?;
        previous.set_item("examination_name", name)?;
        previous.set_item("examination_name_de", name_de)?;
        previous.set_item("date_start", date_start)?;
        previous.set_item("date_end", date_end)?;
        let findings = findings_by_examination
            .get_item(&id)?
            .unwrap_or_else(|| PyList::empty_bound(py).into_any());
        previous.set_item("findings", findings)?;
        previous_examinations.append(previous)?;
    }

    let history = PyDict::new_bound(py);
    history.set_item("patient_id", patient)?;
    history.set_item("patient_examination_id", examination)?;
    history.set_item("history_depth", limit)?;
    history.set_item("previous_examinations", previous_examinations)?;
    Ok(history)
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_report_history_limit",
        args: &[ArgInfo { name: "limit", r#type: || TypeInfo::builtin("int") }],
        r#return: TypeInfo::none,
        doc: "Require an exact integer history depth from one through fifty.",
        signature: None,
        module: None,
    }
}

/// Require an exact integer history depth from one through fifty.
#[pyfunction]
pub(crate) fn validate_report_history_limit(limit: &Bound<'_, PyAny>) -> PyResult<()> {
    if limit.is_exact_instance_of::<PyInt>()
        && limit
            .extract::<usize>()
            .is_ok_and(|value| (1..=50).contains(&value))
    {
        return Ok(());
    }
    Err(validation_error(
        "history limit must be an integer between 1 and 50.",
    ))
}
