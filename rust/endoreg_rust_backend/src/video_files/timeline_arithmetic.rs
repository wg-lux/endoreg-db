//! Exact presentation-clock arithmetic and observed adjacent-frame durations.

pub(crate) mod timeline_remapping;

use crate::errors::timeline_error;
use crate::stubs::annotation;
use num_bigint::{BigInt, Sign};
use num_rational::BigRational;
use num_traits::ToPrimitive;
use pyo3::types::{PyDict, PyFloat, PyInt};
use pyo3::{prelude::*, Borrowed, IntoPyObjectExt};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, impl_stub_type, PyStubType, TypeInfo};

const INVALID_CLOCK: &str = "Stream time base must contain positive integers.";
const INVALID_TICK: &str = "Presentation timestamp must be a non-negative integer.";
const NONFINITE_PRESENTATION_SECONDS: &str = "Presentation timestamp exceeds finite seconds.";
const DECODER_TOLERANCE_SECONDS: f64 = 1e-6;

fn exact_integer(value: &Bound<'_, PyAny>, invalid: &'static str) -> PyResult<BigInt> {
    if !value.is_exact_instance_of::<PyInt>() {
        return Err(timeline_error(invalid));
    }
    value.extract()
}

pub(crate) struct StreamClock {
    numerator: BigInt,
    denominator: BigInt,
}

impl StreamClock {
    fn parse(numerator: &Bound<'_, PyAny>, denominator: &Bound<'_, PyAny>) -> PyResult<Self> {
        let numerator = exact_integer(numerator, INVALID_CLOCK)?;
        let denominator = exact_integer(denominator, INVALID_CLOCK)?;
        if numerator.sign() != Sign::Plus || denominator.sign() != Sign::Plus {
            return Err(timeline_error(INVALID_CLOCK));
        }
        Ok(Self {
            numerator,
            denominator,
        })
    }
}

impl<'py> FromPyObject<'_, 'py> for StreamClock {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (numerator, denominator) = value.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
        Self::parse(&numerator, &denominator)
    }
}

impl_stub_type!(StreamClock = (i64, i64));

pub(crate) struct PresentationTick {
    tick: BigInt,
    clock: StreamClock,
}

impl PresentationTick {
    fn fraction_parts(self) -> (BigInt, BigInt) {
        (self.tick * self.clock.numerator, self.clock.denominator)
    }

    fn seconds(self) -> PyResult<f64> {
        let (numerator, denominator) = self.fraction_parts();
        BigRational::new_raw(numerator, denominator)
            .to_f64()
            .filter(|value| value.is_finite())
            .ok_or_else(|| timeline_error(NONFINITE_PRESENTATION_SECONDS))
    }
}

impl<'py> FromPyObject<'_, 'py> for PresentationTick {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (tick, numerator, denominator) =
            value.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
        let clock = StreamClock::parse(&numerator, &denominator)?;
        let tick = exact_integer(&tick, INVALID_TICK)?;
        if tick.sign() == Sign::Minus {
            return Err(timeline_error(INVALID_TICK));
        }
        Ok(Self { tick, clock })
    }
}

impl_stub_type!(PresentationTick = (i64, i64, i64));

/// Require a positive, integer presentation clock.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_timeline_clock_base(_clock: StreamClock) {}

/// Return the arbitrary-precision parts for the Python Fraction interface.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn presentation_tick_fraction_parts(
    py: Python<'_>,
    tick: PresentationTick,
) -> PyResult<(Bound<'_, PyInt>, Bound<'_, PyInt>)> {
    let (numerator, denominator) = py.detach(move || tick.fraction_parts());
    Ok((
        numerator.into_bound_py_any(py)?.cast_into()?,
        denominator.into_bound_py_any(py)?.cast_into()?,
    ))
}

/// Convert the exact tick ratio directly to a finite floating-point value.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn presentation_tick_seconds(py: Python<'_>, tick: PresentationTick) -> PyResult<f64> {
    py.detach(move || tick.seconds())
}

/// Check normalized decoder seconds against the stream clock.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_timeline_decoder_seconds(
    py: Python<'_>,
    actual: f64,
    tick: PresentationTick,
) -> PyResult<f64> {
    let expected = py.detach(move || tick.seconds())?;
    check_decoder_seconds(actual, expected)
}

pub(super) fn check_decoder_seconds(actual: f64, expected: f64) -> PyResult<f64> {
    if (actual - expected).abs() <= DECODER_TOLERANCE_SECONDS {
        Ok(actual)
    } else {
        Err(timeline_error(
            "Frame seconds disagree with its presentation timestamp.",
        ))
    }
}

/// Python mapping payload preserving exact integer keys and numeric value types.
pub(crate) struct FrameTimeRows(Py<PyDict>);

impl<'py> FromPyObject<'_, 'py> for FrameTimeRows {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.cast::<PyDict>()?.to_owned().unbind()))
    }
}

impl<'py> IntoPyObject<'py> for FrameTimeRows {
    type Target = PyDict;
    type Output = Bound<'py, PyDict>;
    type Error = std::convert::Infallible;

    fn into_pyobject(self, py: Python<'py>) -> Result<Self::Output, Self::Error> {
        Ok(self.0.into_bound(py))
    }
}

impl PyStubType for FrameTimeRows {
    fn type_output() -> TypeInfo {
        annotation("dict[int, float]")
    }
}

/// Compute observed adjacent-frame durations in the input mapping's order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn observed_adjacent_frame_durations(
    py: Python<'_>,
    timestamps: FrameTimeRows,
    terminal: FrameTimeRows,
) -> PyResult<FrameTimeRows> {
    let timestamps = timestamps.0.bind(py);
    let terminal = terminal.0.bind(py);
    let durations = PyDict::new(py);
    for (number, timestamp) in timestamps {
        if !number.ge(0)? {
            continue;
        }
        let next_number = number.add(1)?;
        let next = match terminal.get_item(&next_number)? {
            Some(value) => Some(value),
            None => timestamps.get_item(next_number)?,
        };
        let Some(next) = next else {
            continue;
        };
        let current_seconds = timestamp.extract::<f64>()?;
        if !current_seconds.is_finite() || !timestamp.ge(0)? {
            continue;
        }
        let next_seconds = next.extract::<f64>()?;
        if !next_seconds.is_finite() {
            continue;
        }
        if timestamp.is_exact_instance_of::<PyFloat>() && next.is_exact_instance_of::<PyFloat>() {
            if next_seconds > current_seconds {
                durations.set_item(number, next_seconds - current_seconds)?;
            }
        } else if next.gt(&timestamp)? {
            // Preserve mixed integer/float comparisons and integer result types
            // according to Python's numeric protocol.
            durations.set_item(number, next.sub(timestamp)?)?;
        }
    }
    Ok(FrameTimeRows(durations.unbind()))
}
