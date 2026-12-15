use crate::errors::validation_error;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;

const PAGING_PARAMETERS: [&str; 3] = ["_count", "_offset", "_format"];

enum QueryIssue {
    Invalid,
    NotSupported,
}

impl QueryIssue {
    fn error(self, diagnostics: impl Into<String>) -> PyErr {
        let code = match self {
            Self::Invalid => "invalid",
            Self::NotSupported => "not-supported",
        };
        validation_error((code, diagnostics.into()))
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_single_query_value<'py>(
    values: Vec<Bound<'py, PyString>>,
    name: &str,
) -> PyResult<Option<Bound<'py, PyString>>> {
    match values.as_slice() {
        [] => Ok(None),
        [value] => {
            // Use Python str semantics for Unicode whitespace at the boundary.
            let stripped = value.call_method0("strip")?.downcast_into::<PyString>()?;
            if !stripped.is_truthy()? {
                return Err(
                    QueryIssue::Invalid.error(format!("Parameter {name} must not be empty."))
                );
            }
            Ok(Some(stripped))
        }
        _ => Err(QueryIssue::Invalid.error(format!("Parameter {name} may be given once."))),
    }
}

fn query_integer<'py>(
    py: Python<'py>,
    values: Vec<Bound<'py, PyString>>,
    name: &str,
    default: usize,
) -> PyResult<Bound<'py, PyInt>> {
    let value = match fhir_single_query_value(values, name)? {
        Some(value) => py
            .get_type_bound::<PyInt>()
            .call1((value,))
            .map_err(|error| {
                if error.is_instance_of::<PyValueError>(py) {
                    QueryIssue::Invalid.error(format!("{name} must be an integer."))
                } else {
                    error
                }
            })?,
        None => default.into_py(py).into_bound(py),
    };
    // Python's decimal grammar, digit limit and arbitrary precision are part of this API.
    Ok(value.downcast_into::<PyInt>()?)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_query_page<'py>(
    py: Python<'py>,
    count_values: Vec<Bound<'py, PyString>>,
    offset_values: Vec<Bound<'py, PyString>>,
    format_values: Vec<Bound<'py, PyString>>,
    default_count: usize,
    maximum_count: usize,
) -> PyResult<(usize, Bound<'py, PyInt>)> {
    let count = query_integer(py, count_values, "_count", default_count)?;
    // Parse both inputs before checking their ranges, preserving error precedence.
    let offset = query_integer(py, offset_values, "_offset", 0)?;
    if count.lt(1)? || count.gt(maximum_count)? {
        return Err(
            QueryIssue::Invalid.error(format!("_count must be between 1 and {maximum_count}."))
        );
    }
    if offset.lt(0)? {
        return Err(QueryIssue::Invalid.error("_offset must not be negative."));
    }
    for format in format_values {
        if !(format.as_any().eq("json")?
            || format.as_any().eq("application/fhir+json")?
            || format.as_any().eq("application/json")?)
        {
            return Err(QueryIssue::NotSupported.error("Only the FHIR JSON format is supported."));
        }
    }
    Ok((count.extract()?, offset))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_reject_unknown_query_parameters(
    mut names: Vec<String>,
    allowed: Vec<String>,
) -> PyResult<()> {
    names.retain(|name| !PAGING_PARAMETERS.contains(&name.as_str()) && !allowed.contains(name));
    if names.is_empty() {
        return Ok(());
    }
    names.sort_unstable();
    names.dedup();
    Err(QueryIssue::NotSupported.error(format!(
        "Unsupported search parameter(s): {}.",
        names.join(", ")
    )))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn fhir_patient_filter<'py>(
    patient_values: Vec<Bound<'py, PyString>>,
    subject_values: Vec<Bound<'py, PyString>>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let patient = fhir_single_query_value(patient_values, "patient")?;
    let subject = fhir_single_query_value(subject_values, "subject")?;
    if let (Some(patient), Some(subject)) = (&patient, &subject) {
        if !patient.as_any().eq(subject.as_any())? {
            return Err(QueryIssue::Invalid.error("patient and subject must agree."));
        }
    }
    let Some(value) = patient.or(subject) else {
        return Ok(None);
    };
    let resource_id = value
        .call_method1("removeprefix", ("Patient/",))?
        .downcast_into::<PyString>()?;
    if resource_id.contains("/")? {
        return Err(QueryIssue::Invalid.error("patient must reference a Patient."));
    }
    Ok(Some(resource_id))
}
