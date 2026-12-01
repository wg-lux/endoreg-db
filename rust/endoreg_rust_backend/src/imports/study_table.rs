use crate::errors::validation_error;
use std::collections::{BTreeSet, HashSet};

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBool, PyDate, PyDateTime, PyFloat, PyInt, PyIterator, PyList, PyString};
use pyo3_stub_gen::{
    derive::{gen_stub_pyclass, gen_stub_pymethods},
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    PyStubType, TypeInfo,
};

fn checked_cell_text<'py>(
    text: &Bound<'py, PyString>,
    max_cell_chars: usize,
) -> PyResult<Bound<'py, PyAny>> {
    let trimmed = text.call_method0("strip")?;
    if trimmed.len()? > max_cell_chars || trimmed.contains("\0")? {
        return Err(PyValueError::new_err(
            "Cell exceeds limits or contains a null character",
        ));
    }
    Ok(trimmed)
}

/// Normalize a decoded cell using the persisted study table text representation.
#[pyfunction]
pub(crate) fn normalize_study_table_cell<'py>(
    value: &Bound<'py, PyAny>,
    max_cell_chars: usize,
) -> PyResult<Bound<'py, PyAny>> {
    // CSV supplies exact strings. Keep normalization on Python Unicode so the
    // whitespace rules and code-point counts also cover unpaired surrogates.
    if let Ok(text) = value.downcast_exact::<PyString>() {
        return checked_cell_text(text, max_cell_chars);
    }
    let py = value.py();
    if value.is_none() {
        return Ok(PyString::new_bound(py, "").into_any());
    }
    let is_instance = |kind: Bound<'py, pyo3::types::PyType>| value.is_instance(kind.as_any());
    if is_instance(py.get_type_bound::<PyDateTime>())? {
        let time = value.call_method0("time")?.call_method0("isoformat")?;
        return if time.eq("00:00:00")? {
            value.call_method0("date")?.call_method0("isoformat")
        } else {
            value.call_method0("isoformat")
        };
    }
    if is_instance(py.get_type_bound::<PyDate>())? {
        return value.call_method0("isoformat");
    }
    if is_instance(py.get_type_bound::<PyBool>())? {
        let text = if value.is_truthy()? { "true" } else { "false" };
        return Ok(PyString::new_bound(py, text).into_any());
    }
    if is_instance(py.get_type_bound::<PyFloat>())? {
        if !value.extract::<f64>()?.is_finite() {
            return Err(PyValueError::new_err("Non-finite numeric cell"));
        }
        if value.call_method0("is_integer")?.is_truthy()? {
            // CPython's conversion retains large integer values and maps -0.0 to 0.
            let integer = py.get_type_bound::<PyInt>().call1((value,))?;
            return checked_cell_text(&integer.str()?, max_cell_chars);
        }
    }
    if is_instance(py.get_type_bound::<PyString>())?
        || is_instance(py.get_type_bound::<PyInt>())?
        || is_instance(py.get_type_bound::<PyFloat>())?
    {
        return checked_cell_text(&value.str()?, max_cell_chars);
    }
    Err(PyValueError::new_err("Unsupported spreadsheet cell type"))
}

/// Normalize one decoded row in order, stopping at its first invalid cell.
#[pyfunction]
pub(crate) fn normalize_study_table_row<'py>(
    values: &Bound<'py, PyIterator>,
    max_cell_chars: usize,
) -> PyResult<Bound<'py, PyList>> {
    let row = PyList::empty_bound(values.py());
    for cell in values.clone() {
        row.append(normalize_study_table_cell(&cell?, max_cell_chars)?)?;
    }
    Ok(row)
}

const CELL_LIMIT_ARG: ArgInfo = ArgInfo {
    name: "max_cell_chars",
    r#type: usize::type_input,
};

inventory::submit! {
    PyFunctionInfo {
        name: "normalize_study_table_cell",
        args: &[
            ArgInfo { name: "value", r#type: || TypeInfo::builtin("object") },
            CELL_LIMIT_ARG,
        ],
        r#return: String::type_output,
        doc: "Normalize a decoded cell using the persisted study table text representation.",
        signature: None,
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "normalize_study_table_row",
        args: &[
            ArgInfo {
                name: "values",
                r#type: || TypeInfo::with_module("typing.Iterator[object]", "typing".into()),
            },
            CELL_LIMIT_ARG,
        ],
        r#return: Vec::<String>::type_output,
        doc: "Normalize one decoded row in order, stopping at its first invalid cell.",
        signature: None,
        module: None,
    }
}

struct InspectedColumn {
    index: usize,
    values: BTreeSet<String>,
    truncated: bool,
}

struct TableInspection {
    columns: Vec<InspectedColumn>,
    value_limits: (usize, usize),
    samples: Vec<Vec<String>>,
    sample_limits: Option<(usize, usize)>,
    row_count: usize,
}

impl TableInspection {
    fn observe(&mut self, values: &[PyBackedStr]) {
        self.row_count += 1;
        if let Some((max_samples, max_chars)) = self.sample_limits {
            for (kept, value) in self.samples.iter_mut().zip(values) {
                if !value.is_empty() && kept.len() < max_samples && within_chars(value, max_chars) {
                    kept.push(value.to_string());
                }
            }
        }
        let (max_values, max_chars) = self.value_limits;
        for column in &mut self.columns {
            let value: &str = &values[column.index];
            if value.is_empty() || column.values.contains(value) {
                continue;
            }
            if column.values.len() >= max_values || !within_chars(value, max_chars) {
                column.truncated = true;
            } else {
                column.values.insert(value.to_owned());
            }
        }
    }
}

fn within_chars(value: &str, maximum: usize) -> bool {
    // UTF-8 encodes each Python code point in one to four bytes.
    value.len() <= maximum || value.chars().nth(maximum).is_none()
}

#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct StudyTableScanner {
    last_allowed_row: usize,
    max_columns: usize,
    header_width: Option<usize>,
    inspection: Option<TableInspection>,
}

#[gen_stub_pymethods]
#[pymethods]
impl StudyTableScanner {
    #[new]
    fn new(last_allowed_row: usize, max_columns: usize) -> Self {
        Self {
            last_allowed_row,
            max_columns,
            header_width: None,
            inspection: None,
        }
    }

    fn accept_row(
        &mut self,
        py: Python<'_>,
        number: usize,
        values: Vec<PyBackedStr>,
    ) -> (bool, Option<(&'static str, &'static str)>) {
        py.allow_threads(move || {
            if number > self.last_allowed_row || values.len() > self.max_columns {
                return (false, Some(("table", "table_limit_exceeded")));
            }
            let Some(width) = self.header_width else {
                let mut seen = HashSet::<&str>::with_capacity(values.len());
                if values.is_empty()
                    || values
                        .iter()
                        .any(|name| name.is_empty() || !seen.insert(name))
                {
                    return (false, Some(("header", "empty_or_duplicate_header")));
                }
                self.header_width = Some(values.len());
                return (true, None);
            };
            if values.iter().all(|value| value.is_empty()) {
                return (false, None);
            }
            if values.len() != width {
                return (false, Some(("table", "row_width_mismatch")));
            }
            if let Some(inspection) = &mut self.inspection {
                inspection.observe(&values);
            }
            (true, None)
        })
    }

    fn begin_inspection(
        &mut self,
        value_columns: Vec<usize>,
        limits: ((usize, usize), Option<(usize, usize)>),
    ) -> PyResult<()> {
        let (value_limits, sample_limits) = limits;
        let width = self
            .header_width
            .ok_or_else(|| validation_error("A study table header is required"))?;
        if value_columns.iter().any(|&index| index >= width) {
            return Err(validation_error("Value column is outside the table header"));
        }
        self.inspection = Some(TableInspection {
            columns: value_columns
                .into_iter()
                .map(|index| InspectedColumn {
                    index,
                    values: BTreeSet::new(),
                    truncated: false,
                })
                .collect(),
            value_limits,
            samples: if sample_limits.is_some() {
                vec![Vec::new(); width]
            } else {
                Vec::new()
            },
            sample_limits,
            row_count: 0,
        });
        Ok(())
    }

    fn finish_inspection(
        &mut self,
    ) -> PyResult<(usize, Vec<(Vec<String>, bool)>, Vec<Vec<String>>)> {
        let inspection = self
            .inspection
            .take()
            .ok_or_else(|| validation_error("Study table inspection was not started"))?;
        Ok((
            inspection.row_count,
            inspection
                .columns
                .into_iter()
                .map(|column| (column.values.into_iter().collect(), column.truncated))
                .collect(),
            inspection.samples,
        ))
    }
}
