//! Admission rules for electrical measurement and activation-export inputs.

use crate::errors::validation_error;
use num_bigint::{BigInt, Sign};
use pyo3::exceptions::PyZeroDivisionError;
use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};
use std::collections::HashSet;

const MAX_WORKBOOK_MEMBER_COUNT: usize = 128;
const MAX_EXPANDED_WORKBOOK_BYTES: u128 = 64 * 1024 * 1024;

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn activation_workbook_worksheet(members: Vec<(String, u64)>) -> PyResult<String> {
    let mut names = HashSet::with_capacity(members.len().min(MAX_WORKBOOK_MEMBER_COUNT));
    if members.len() > MAX_WORKBOOK_MEMBER_COUNT
        || members.iter().any(|(name, _)| !names.insert(name))
    {
        return Err(validation_error(
            "Workbook has too many or duplicate members",
        ));
    }
    if members
        .iter()
        .map(|(_, size)| u128::from(*size))
        .sum::<u128>()
        > MAX_EXPANDED_WORKBOOK_BYTES
    {
        return Err(validation_error("Expanded workbook exceeds 64 MiB"));
    }
    for (name, _) in &members {
        if name.starts_with('/') || name.contains('\\') || name.split('/').any(|part| part == "..")
        {
            return Err(validation_error("Invalid workbook member path"));
        }
        if name.starts_with("xl/externalLinks/") {
            return Err(validation_error(
                "External workbook references are unsupported",
            ));
        }
    }
    let mut sheets = members
        .into_iter()
        .map(|(name, _)| name)
        .filter(|name| name.starts_with("xl/worksheets/") && name.ends_with(".xml"));
    match (sheets.next(), sheets.next()) {
        (Some(sheet), None) => Ok(sheet),
        _ => Err(validation_error(
            "Activation export requires exactly one worksheet",
        )),
    }
}

/// Visit cells in worksheet order so each coordinate is checked before its value.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct ActivationWorksheetRow {
    row: String,
    occupied_columns: u16,
}

#[gen_stub_pymethods]
#[pymethods]
impl ActivationWorksheetRow {
    #[new]
    fn new(expected_row: usize, declared_row: &str) -> PyResult<Self> {
        if expected_row == 0 || declared_row != expected_row.to_string() {
            return Err(validation_error(
                "Activation worksheet rows must be consecutive",
            ));
        }
        Ok(Self {
            row: declared_row.to_owned(),
            occupied_columns: 0,
        })
    }

    pub(crate) fn reserve_column(&mut self, coordinate: &str) -> PyResult<usize> {
        let Some((column @ b'A'..=b'J', row)) = coordinate.as_bytes().split_first() else {
            return Err(validation_error("Invalid activation cell coordinate"));
        };
        if row != self.row.as_bytes() {
            return Err(validation_error("Invalid activation cell coordinate"));
        }
        let index = usize::from(column - b'A');
        let mask = 1u16 << index;
        if self.occupied_columns & mask != 0 {
            return Err(validation_error("Duplicate activation cell coordinate"));
        }
        self.occupied_columns |= mask;
        Ok(index)
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn electrical_ticks_fit_storage(
    first_tick: &Bound<'_, PyInt>,
    last_tick: &Bound<'_, PyInt>,
) -> PyResult<bool> {
    Ok(first_tick.extract::<BigInt>()? >= BigInt::from(i64::MIN)
        && last_tick.extract::<BigInt>()? <= BigInt::from(i64::MAX))
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn electrical_measurement_clock_error(
    series_identity: (String, String),
    synchronized_identity: (String, String),
    series_time_base: (Bound<'_, PyInt>, Bound<'_, PyInt>),
    synchronized_time_base: (Bound<'_, PyInt>, Bound<'_, PyInt>),
) -> PyResult<Option<&'static str>> {
    if series_identity != synchronized_identity {
        return Ok(Some(
            "Electrical data belongs to a different session or clock",
        ));
    }
    let (series_num, series_den) = time_base_parts(series_time_base)?;
    let (synchronized_num, synchronized_den) = time_base_parts(synchronized_time_base)?;
    if series_num * synchronized_den != synchronized_num * series_den {
        return Ok(Some(
            "Electrical timestamp units differ from the synchronized device clock",
        ));
    }
    Ok(None)
}

fn time_base_parts(value: (Bound<'_, PyInt>, Bound<'_, PyInt>)) -> PyResult<(BigInt, BigInt)> {
    let numerator = value.0.extract::<BigInt>()?;
    let denominator = value.1.extract::<BigInt>()?;
    if denominator.sign() == Sign::NoSign {
        let display: String = value.0.as_any().str()?.extract()?;
        return Err(PyZeroDivisionError::new_err(format!(
            "Fraction({display}, 0)"
        )));
    }
    Ok((numerator, denominator))
}
