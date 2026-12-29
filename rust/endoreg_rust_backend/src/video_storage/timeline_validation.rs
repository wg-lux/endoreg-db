//! Deterministic timeline policy for canonical normalization and annotation resampling.

use crate::errors::timeline_error;
use num_bigint::{BigInt, Sign};
use num_rational::BigRational;
use num_traits::{FromPrimitive, Signed, ToPrimitive};
use pyo3::exceptions::{PyOverflowError, PyValueError, PyZeroDivisionError};
use pyo3::types::{PyFloat, PyInt};
use pyo3::{prelude::*, Borrowed, IntoPyObjectExt};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, impl_stub_type};

pub(crate) struct FrameRate(BigInt, BigInt);

impl<'py> FromPyObject<'_, 'py> for FrameRate {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (numerator, denominator) = value.extract()?;
        Ok(Self::from_parts(numerator, denominator))
    }
}

impl_stub_type!(FrameRate = (i64, i64));

impl FrameRate {
    pub(crate) fn from_parts(numerator: BigInt, denominator: BigInt) -> Self {
        Self(numerator, denominator)
    }

    pub(crate) fn frames_per_second(&self) -> PyResult<f64> {
        if self.1.sign() == Sign::NoSign {
            return Err(PyZeroDivisionError::new_err("division by zero"));
        }
        BigRational::new_raw(self.0.clone(), self.1.clone())
            .to_f64()
            .filter(|value| value.is_finite())
            .ok_or_else(|| {
                PyOverflowError::new_err("integer division result too large for a float")
            })
    }
}

pub(crate) struct TimelineMetadata {
    frame_rate: FrameRate,
    nominal_rate: Option<FrameRate>,
    measured_rate: Option<FrameRate>,
    frame_count: BigInt,
    duration_seconds: f64,
    variable_frame_rate: bool,
    has_time_base: bool,
}

impl<'py> FromPyObject<'_, 'py> for TimelineMetadata {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (
            (frame_rate, nominal_rate, measured_rate),
            frame_count,
            duration_seconds,
            variable_frame_rate,
            has_time_base,
        ) = value.extract()?;
        Ok(Self {
            frame_rate,
            nominal_rate,
            measured_rate,
            frame_count,
            duration_seconds,
            variable_frame_rate,
            has_time_base,
        })
    }
}

impl_stub_type!(TimelineMetadata = ((FrameRate, Option<FrameRate>, Option<FrameRate>), i64, f64, bool, bool));

fn is_close(left: f64, right: f64, relative: f64, absolute: f64) -> bool {
    if left == right {
        return true;
    }
    if left.is_infinite() || right.is_infinite() {
        return false;
    }
    let difference = (right - left).abs();
    difference <= (relative * right).abs()
        || difference <= (relative * left).abs()
        || difference <= absolute
}

fn formatted(py: Python<'_>, value: f64, format: &str) -> PyResult<String> {
    PyFloat::new(py, value)
        .call_method1("__format__", (format,))?
        .extract()
}

fn formatted_integer(py: Python<'_>, value: &BigInt) -> PyResult<String> {
    value.into_bound_py_any(py)?.str()?.extract()
}

pub(crate) fn duration_drift(
    source_rate: f64,
    source_seconds: f64,
    output_seconds: f64,
    maximum_drift: f64,
) -> PyResult<(f64, f64)> {
    if source_rate == 0.0 {
        return Err(PyZeroDivisionError::new_err("float division by zero"));
    }
    let frame_duration = 1.0 / source_rate;
    let allowed = if frame_duration > maximum_drift {
        frame_duration
    } else {
        maximum_drift
    };
    Ok(((source_seconds - output_seconds).abs(), allowed))
}

fn duration_violation(
    py: Python<'_>,
    source_rate: &FrameRate,
    source_seconds: f64,
    output_seconds: f64,
    maximum_drift: f64,
) -> PyResult<Option<String>> {
    let (drift, allowed) = duration_drift(
        source_rate.frames_per_second()?,
        source_seconds,
        output_seconds,
        maximum_drift,
    )?;
    if drift > allowed {
        return Ok(Some(format!(
            "Output duration drifted by {}s (allowed {}s)",
            formatted(py, drift, ".6f")?,
            formatted(py, allowed, ".6f")?,
        )));
    }
    Ok(None)
}

/// Return the legacy duration violation with exact caller-visible formatting.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn video_duration_violation(
    py: Python<'_>,
    source_rate: FrameRate,
    source_seconds: f64,
    output_seconds: f64,
    maximum_drift: f64,
) -> PyResult<Option<String>> {
    duration_violation(
        py,
        &source_rate,
        source_seconds,
        output_seconds,
        maximum_drift,
    )
}

/// Return the first metadata violation and whether it specifically requires decoded proof.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn video_temporal_metadata_violation(
    py: Python<'_>,
    source: TimelineMetadata,
    output: TimelineMetadata,
    relative_rate_tolerance: f64,
    maximum_duration_drift: f64,
) -> PyResult<Option<(bool, String)>> {
    if (source.variable_frame_rate || output.variable_frame_rate)
        && !(source.has_time_base && output.has_time_base)
    {
        return Ok(Some((
            false,
            "Variable-frame-rate video requires source and output time-base metadata".into(),
        )));
    }
    let original_nominal = source.nominal_rate.as_ref().unwrap_or(&source.frame_rate);
    let candidate_nominal = output.nominal_rate.as_ref().unwrap_or(&output.frame_rate);
    let original = original_nominal.frames_per_second()?;
    let candidate = candidate_nominal.frames_per_second()?;
    if !is_close(original, candidate, relative_rate_tolerance, 0.001) {
        return Ok(Some((
            false,
            format!(
                "Output nominal FPS drifted from {} to {}",
                formatted(py, original, "g")?,
                formatted(py, candidate, "g")?,
            ),
        )));
    }
    if source.frame_count != output.frame_count {
        return Ok(Some((
            false,
            format!(
                "Output frame count drifted from {} to {}",
                formatted_integer(py, &source.frame_count)?,
                formatted_integer(py, &output.frame_count)?,
            ),
        )));
    }

    if let Some(reason) = duration_violation(
        py,
        &source.frame_rate,
        source.duration_seconds,
        output.duration_seconds,
        maximum_duration_drift,
    )? {
        return Ok(Some((false, reason)));
    }
    let original_average = source.measured_rate.as_ref().unwrap_or(&source.frame_rate);
    let candidate_average = output.measured_rate.as_ref().unwrap_or(&output.frame_rate);
    let original = original_average.frames_per_second()?;
    let candidate = candidate_average.frames_per_second()?;
    if !is_close(original, candidate, relative_rate_tolerance, 0.001) {
        return Ok(Some((
            true,
            format!(
                "Output measured average FPS drifted from {} to {}",
                formatted(py, original, "g")?,
                formatted(py, candidate, "g")?,
            ),
        )));
    }
    Ok(None)
}

type FrameSize<'py> = (Bound<'py, PyInt>, Bound<'py, PyInt>);

/// Check resampling eligibility and the resulting timeline before storage publication.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn video_annotation_resample_violation(
    py: Python<'_>,
    source: TimelineMetadata,
    output: TimelineMetadata,
    dimensions: (FrameSize<'_>, FrameSize<'_>),
    max_fps: f64,
    profile: (f64, f64),
) -> PyResult<Option<String>> {
    if !max_fps.is_finite() || max_fps <= 0.0 {
        return Err(timeline_error("max_fps must be finite and positive"));
    }
    let (profile_max, maximum_duration_drift) = profile;
    if !is_close(max_fps, profile_max, 0.0, 0.001) {
        return Ok(Some(format!(
            "Annotation FPS target does not match the typed storage profile: {}!={}",
            formatted(py, max_fps, "g")?,
            formatted(py, profile_max, "g")?,
        )));
    }
    let source_rate = source.frame_rate.frames_per_second()?;
    if source_rate <= max_fps {
        return Ok(Some(
            "Annotation FPS resampling is only valid above the target FPS".into(),
        ));
    }
    let ((source_width, source_height), (output_width, output_height)) = dimensions;
    if !source_width.as_any().eq(&output_width)? || !source_height.as_any().eq(&output_height)? {
        return Ok(Some(
            "Annotation FPS resampling must preserve source dimensions".into(),
        ));
    }
    if output.variable_frame_rate {
        return Ok(Some(
            "Annotation FPS resampling must publish a constant-frame-rate output".into(),
        ));
    }
    let output_rate = output.frame_rate.frames_per_second()?;
    if output_rate > max_fps || !is_close(output_rate, max_fps, 0.001, 0.01) {
        return Ok(Some(format!(
            "Resampled output FPS {} does not match {}",
            formatted(py, output_rate, "g")?,
            formatted(py, max_fps, "g")?,
        )));
    }

    let (drift, allowed) = duration_drift(
        source_rate,
        source.duration_seconds,
        output.duration_seconds,
        maximum_duration_drift,
    )?;
    if drift > allowed {
        return Ok(Some(
            "FPS resampling changed the video duration beyond tolerance".into(),
        ));
    }
    let expected = (output.duration_seconds * max_fps).round_ties_even();
    let expected = BigInt::from_f64(expected).ok_or_else(|| {
        if expected.is_nan() {
            PyValueError::new_err("cannot convert float NaN to integer")
        } else {
            PyOverflowError::new_err("cannot convert float infinity to integer")
        }
    })?;
    if (&output.frame_count - &expected).abs() > BigInt::from(1) {
        return Ok(Some(format!(
            "FPS resampling produced an inconsistent frame count: {} versus expected {}",
            formatted_integer(py, &output.frame_count)?,
            formatted_integer(py, &expected)?,
        )));
    }
    Ok(None)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn source_coordinate_admission(
    unpublished_raw: bool,
    prior: (bool, bool, bool),
    frozen: bool,
    decoded: usize,
    rows: Vec<(i64, bool, bool)>,
) -> (bool, bool) {
    let (missing, estimated, compatible) = prior;
    let repair = unpublished_raw && (missing || (estimated && compatible)) && !frozen;
    let extend = repair
        && !rows.is_empty()
        && rows.len() < decoded
        && rows
            .iter()
            .enumerate()
            .all(|(i, &(n, seconds, tick))| n == i as i64 && !seconds && !tick);
    (repair, extend)
}
