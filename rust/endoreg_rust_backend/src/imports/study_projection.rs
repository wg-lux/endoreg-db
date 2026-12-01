use crate::errors::validation_error;
use std::collections::{HashMap, HashSet};

use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::PyBytes;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};

enum FieldSource {
    Constant(PyBackedBytes),
    Columns {
        positions: Vec<usize>,
        separator: PyBackedBytes,
    },
}

/// Header-bound source fields and source identities for one table import.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct StudyRowProjection {
    width: usize,
    fields: Vec<FieldSource>,
    missing_field: Option<usize>,
    row: Vec<PyBackedStr>,
    source_identities: HashSet<Vec<u8>>,
}

#[gen_stub_pymethods]
#[pymethods]
impl StudyRowProjection {
    #[new]
    fn new(
        header: Vec<PyBackedStr>,
        columns: Vec<(Vec<PyBackedBytes>, PyBackedBytes, Option<PyBackedBytes>)>,
    ) -> Self {
        let positions: HashMap<_, _> = header
            .iter()
            .enumerate()
            .map(|(index, name)| (name.as_bytes(), index))
            .collect();
        let mut fields = Vec::with_capacity(columns.len());
        let mut missing_field = None;
        for (index, (source_names, separator, constant)) in columns.into_iter().enumerate() {
            let resolved = source_names
                .iter()
                .map(|name| positions.get(name.as_ref()).copied())
                .collect::<Option<Vec<_>>>();
            let Some(positions) = resolved else {
                missing_field = Some(index);
                break;
            };
            fields.push(match constant {
                Some(value) => FieldSource::Constant(value),
                None => FieldSource::Columns {
                    positions,
                    separator,
                },
            });
        }
        Self {
            width: header.len(),
            fields,
            missing_field,
            row: Vec::new(),
            source_identities: HashSet::new(),
        }
    }

    fn first_missing_field(&self) -> Option<usize> {
        self.missing_field
    }

    fn begin_row(&mut self, values: Vec<PyBackedStr>) -> PyResult<()> {
        if self.missing_field.is_some() || values.len() != self.width {
            return Err(validation_error(
                "Row does not match the configured table header",
            ));
        }
        self.row = values;
        Ok(())
    }

    fn project_field(&self, py: Python<'_>, index: usize) -> PyResult<Py<PyBytes>> {
        let source = self
            .fields
            .get(index)
            .ok_or_else(|| validation_error("Field is outside the table projection"))?;
        match source {
            FieldSource::Constant(value) => Ok(PyBytes::new_bound(py, value).unbind()),
            FieldSource::Columns {
                positions,
                separator,
            } => {
                if self.row.len() != self.width {
                    return Err(validation_error("A table row is required for projection"));
                }
                let value = py.allow_threads(|| {
                    let mut value = Vec::new();
                    for (component, &position) in positions.iter().enumerate() {
                        if component > 0 {
                            value.extend_from_slice(separator);
                        }
                        value.extend_from_slice(self.row[position].as_bytes());
                    }
                    value
                });
                Ok(PyBytes::new_bound(py, &value).unbind())
            }
        }
    }

    fn record_source_identity(&mut self, value: PyBackedBytes) -> bool {
        self.source_identities.insert(value.as_ref().to_owned())
    }
}
