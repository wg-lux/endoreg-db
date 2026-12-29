//! Exact electrical sample selection for a synchronized recording.

use crate::errors::timeline_error;
use crate::stubs::annotation;
use num_bigint::{BigInt, Sign};
use num_rational::BigRational;
use num_traits::Signed;
use pyo3::exceptions::PyIndexError;
use pyo3::types::{PyIterator, PySequence};
use pyo3::{prelude::*, Borrowed};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, impl_stub_type, PyStubType, TypeInfo};
use std::cmp::Ordering;

pub(crate) struct ClockRatio(BigRational);

impl<'py> FromPyObject<'_, 'py> for ClockRatio {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (numerator, denominator): (BigInt, BigInt) = value.extract()?;
        if denominator.sign() == Sign::NoSign {
            return Err(timeline_error(
                "An electrical clock ratio requires a nonzero denominator",
            ));
        }
        Ok(Self(BigRational::new(numerator, denominator)))
    }
}

impl_stub_type!(ClockRatio = (i64, i64));

pub(crate) struct ElectricalSampleTicks<'py>(Bound<'py, PySequence>);

impl<'py> FromPyObject<'_, 'py> for ElectricalSampleTicks<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.cast::<PySequence>()?.to_owned()))
    }
}

impl_stub_type!(ElectricalSampleTicks<'_> = Vec<i64>);

impl ElectricalSampleTicks<'_> {
    fn scaled_tick(&self, index: usize, denominator: &BigInt) -> PyResult<BigInt> {
        Ok(self.0.get_item(index)?.extract::<BigInt>()? * denominator)
    }

    fn nearest(
        &self,
        target: &BigRational,
        uncertainty_margin_ticks: &BigRational,
        maximum_distance_ticks: &BigRational,
    ) -> PyResult<usize> {
        let count = self.0.len()?;
        if count == 0 {
            return Err(PyIndexError::new_err("list index out of range"));
        }
        let (numerator, denominator) = (target.numer(), target.denom());
        if self.scaled_tick(0, denominator)? > *numerator
            || self.scaled_tick(count - 1, denominator)? < *numerator
        {
            return Err(timeline_error(
                "Synchronized frame lies outside the electrical recording",
            ));
        }

        let (mut left, mut right) = (0, count);
        while left < right {
            let middle = left + (right - left) / 2;
            if self.scaled_tick(middle, denominator)? < *numerator {
                left = middle + 1;
            } else {
                right = middle;
            }
        }

        let distance = |index| -> PyResult<BigInt> {
            Ok((self.scaled_tick(index, denominator)? - numerator).abs())
        };
        let following = distance(left)?;
        let (chosen, chosen_distance) = if left == 0 {
            (left, following)
        } else {
            let previous = distance(left - 1)?;
            match previous.cmp(&following) {
                Ordering::Less => (left - 1, previous),
                Ordering::Greater => (left, following),
                Ordering::Equal => {
                    return Err(timeline_error("Electrical sample association is ambiguous"));
                }
            }
        };
        for neighbor in [
            chosen.checked_sub(1),
            (chosen + 1 < count).then_some(chosen + 1),
        ]
        .into_iter()
        .flatten()
        {
            let margin = distance(neighbor)? - &chosen_distance;
            if margin * uncertainty_margin_ticks.denom()
                <= uncertainty_margin_ticks.numer() * denominator
            {
                return Err(timeline_error(
                    "Clock uncertainty makes the electrical sample association ambiguous",
                ));
            }
        }
        if chosen_distance * maximum_distance_ticks.denom()
            > maximum_distance_ticks.numer() * denominator
        {
            return Err(timeline_error(
                "Electrical sample association exceeds the alignment error budget",
            ));
        }
        Ok(chosen)
    }
}

pub(crate) struct SynchronizedTargets<'py>(Bound<'py, PyIterator>);

impl<'py> FromPyObject<'_, 'py> for SynchronizedTargets<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.cast::<PyIterator>()?.to_owned()))
    }
}

impl PyStubType for SynchronizedTargets<'_> {
    fn type_output() -> TypeInfo {
        annotation("typing.Iterator[tuple[int, int]]")
    }
}

/// Resolve targets one at a time against measured electrical ticks.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_electrical_sample_indices(
    samples: ElectricalSampleTicks<'_>,
    targets: SynchronizedTargets<'_>,
    clock_base: ClockRatio,
    uncertainty: ClockRatio,
    error_budget: ClockRatio,
) -> PyResult<Vec<usize>> {
    if !clock_base.0.is_positive() {
        return Err(timeline_error(
            "Electrical clock time base must be positive",
        ));
    }
    let uncertainty_margin_ticks = (&uncertainty.0 / &clock_base.0) * BigInt::from(2);
    let maximum_distance_ticks = (error_budget.0 - &uncertainty.0) / clock_base.0;
    targets
        .0
        .map(|target| {
            let target = target?.extract::<ClockRatio>()?;
            samples.nearest(
                &target.0,
                &uncertainty_margin_ticks,
                &maximum_distance_ticks,
            )
        })
        .collect()
}
