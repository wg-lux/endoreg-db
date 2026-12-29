//! Canonical timestamp equivalence and processed-generation boundary remapping.

use super::{PresentationTick, StreamClock, INVALID_TICK};
use crate::errors::{timeline_error, NativeError};
use crate::stubs::annotation;
use crate::video_storage::timeline_validation::duration_drift;
use num_bigint::{BigInt, Sign};
use num_traits::Signed;
use pyo3::exceptions::PyValueError;
use pyo3::types::{PyFloat, PyInt, PySequence};
use pyo3::{prelude::*, Borrowed, IntoPyObjectExt};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, impl_stub_type, PyStubType, TypeInfo};

const COUNT_CHANGED: &str = "Processed remapping requires exact decoded frame counts";
const BOUNDARY_TIE_TOLERANCE_SECONDS: f64 = 1e-12;

pub(crate) struct ClockedTicks {
    ticks: Vec<BigInt>,
    clock: StreamClock,
}

impl<'py> FromPyObject<'_, 'py> for ClockedTicks {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (ticks, clock): (Vec<BigInt>, StreamClock) = value.extract()?;
        Ok(Self { ticks, clock })
    }
}

impl_stub_type!(ClockedTicks = (Vec<i64>, StreamClock));

/// Convert the entire captured sequence on its original rational clock.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn presentation_sequence_seconds(
    py: Python<'_>,
    sequence: ClockedTicks,
) -> PyResult<Vec<f64>> {
    py.detach(move || {
        sequence
            .ticks
            .into_iter()
            .map(|tick| {
                if tick.sign() == Sign::Minus {
                    return Err(timeline_error(INVALID_TICK));
                }
                PresentationTick {
                    tick,
                    clock: StreamClock {
                        numerator: sequence.clock.numerator.clone(),
                        denominator: sequence.clock.denominator.clone(),
                    },
                }
                .seconds()
            })
            .collect()
    })
}

/// Check full canonical sequences allowing no more than half an output tick.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_canonical_tick_equivalence(
    py: Python<'_>,
    before: ClockedTicks,
    after: ClockedTicks,
) -> PyResult<()> {
    py.detach(move || {
        if before.ticks.len() != after.ticks.len() {
            return Err(timeline_error("Canonical decoded frame count changed"));
        }
        let source_scale = before.clock.numerator * after.clock.denominator;
        let output_scale = after.clock.numerator * before.clock.denominator;
        for (index, (before_tick, after_tick)) in
            before.ticks.into_iter().zip(after.ticks).enumerate()
        {
            if (before_tick * &source_scale - after_tick * &output_scale).abs() * 2u8 > output_scale
            {
                return Err(timeline_error(format!(
                    "Canonical presentation timestamp changed at frame {index}"
                )));
            }
        }
        Ok(())
    })
}

pub(crate) struct FrameBoundaries<'py>(Bound<'py, PySequence>);

impl<'py> FromPyObject<'_, 'py> for FrameBoundaries<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.cast::<PySequence>()?.to_owned()))
    }
}

impl PyStubType for FrameBoundaries<'_> {
    fn type_output() -> TypeInfo {
        annotation("list[float]")
    }
}

pub(crate) struct BoundarySearch<'py>(FrameBoundaries<'py>, Bound<'py, PyAny>);

impl<'py> FromPyObject<'_, 'py> for BoundarySearch<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (boundaries, target) = value.extract()?;
        Ok(Self(boundaries, target))
    }
}

impl_stub_type!(BoundarySearch<'_> = (FrameBoundaries<'_>, f64));

fn boundary_distance<'py>(
    boundaries: &Bound<'py, PySequence>,
    index: usize,
    target: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    boundaries.get_item(index)?.sub(target)?.abs()
}

fn nearest_boundary<'py>(
    boundaries: &Bound<'py, PySequence>,
    target: &Bound<'py, PyAny>,
) -> PyResult<usize> {
    let count = boundaries.len()?;
    if count == 0 {
        return Err(PyValueError::new_err("min() iterable argument is empty"));
    }
    let (mut first, mut last) = (0, count);
    while first < last {
        let middle = first + (last - first) / 2;
        if boundaries.get_item(middle)?.lt(target)? {
            first = middle + 1;
        } else {
            last = middle;
        }
    }

    let start = first.saturating_sub(1);
    let stop = count.min(first + 1);
    let distances = (start..stop)
        .map(|index| boundary_distance(boundaries, index, target))
        .collect::<PyResult<Vec<_>>>()?;
    let best = match distances.as_slice() {
        [left, right] if right.lt(left)? => right.extract::<f64>()?,
        [left, ..] => left.extract::<f64>()?,
        [] => {
            return Err(NativeError::invariant(
                "Nonempty boundary search produced no candidate distances".to_owned(),
            )
            .into())
        }
    };
    for (index, distance) in distances.into_iter().enumerate() {
        let distance = distance.extract::<f64>()?;
        if distance == best || (distance - best).abs() <= BOUNDARY_TIE_TOLERANCE_SECONDS {
            return Ok(start + index);
        }
    }
    Err(PyValueError::new_err("min() iterable argument is empty"))
}

/// Resolve only the two neighboring processed boundaries without copying the timeline.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn nearest_processed_boundary(search: BoundarySearch<'_>) -> PyResult<usize> {
    let BoundarySearch(FrameBoundaries(boundaries), target) = search;
    nearest_boundary(&boundaries, &target)
}

/// Validate frame count and duration before checking per-frame drift.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validated_processed_duration_tolerance(
    before: (usize, f64),
    after: (usize, f64),
    source_frame_rate: f64,
    maximum_duration_drift: f64,
) -> PyResult<f64> {
    if before.0 != after.0 {
        return Err(timeline_error(COUNT_CHANGED));
    }
    let (drift, tolerance) =
        duration_drift(source_frame_rate, before.1, after.1, maximum_duration_drift)?;
    if drift > tolerance {
        return Err(timeline_error(
            "Processed duration changed beyond the storage profile",
        ));
    }
    Ok(tolerance)
}

/// Bound relative drift by each frame's source intervals and the profile tolerance.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_processed_relative_drift(
    py: Python<'_>,
    before: Vec<f64>,
    after: Vec<f64>,
    duration_tolerance: f64,
    output_tick: f64,
) -> PyResult<()> {
    py.detach(move || {
        if before.len() != after.len() {
            return Err(timeline_error(COUNT_CHANGED));
        }
        for (index, interval) in before.windows(2).enumerate() {
            let following_interval = interval[1] - interval[0];
            let previous_interval = interval[0] - before[index.saturating_sub(1)];
            let local_interval = if previous_interval > following_interval {
                previous_interval
            } else {
                following_interval
            };
            let tolerance = if duration_tolerance < local_interval {
                duration_tolerance
            } else {
                local_interval
            };
            let drift = ((after[index] - after[0]) - (before[index] - before[0])).abs();
            if drift > tolerance + output_tick / 2.0 {
                return Err(timeline_error(format!(
                    "Processed timestamp drift exceeds one local frame at {index}"
                )));
            }
        }
        Ok(())
    })
}

pub(crate) enum SegmentRemappingOutcome {
    Boundaries(usize, usize),
    Rejected(String),
}

impl<'py> IntoPyObject<'py> for SegmentRemappingOutcome {
    type Target = PyAny;
    type Output = Bound<'py, PyAny>;
    type Error = PyErr;

    fn into_pyobject(self, py: Python<'py>) -> Result<Self::Output, Self::Error> {
        match self {
            Self::Boundaries(start, end) => (start, end).into_bound_py_any(py),
            Self::Rejected(message) => message.into_bound_py_any(py),
        }
    }
}

impl_stub_type!(SegmentRemappingOutcome = (usize, usize) | String);

/// Resolve a segment's boundaries on the replacement timeline.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn remap_processed_segment(
    py: Python<'_>,
    before: FrameBoundaries<'_>,
    after: FrameBoundaries<'_>,
    frame: (Bound<'_, PyInt>, Bound<'_, PyInt>),
    timing: (f64, f64, Option<f64>),
) -> PyResult<SegmentRemappingOutcome> {
    let (before, after) = (before.0, after.0);
    let (segment_id, end_frame) = frame;
    let end_frame = end_frame.extract::<BigInt>()?;
    let before_count = before.len()?;
    if end_frame >= BigInt::from(before_count) {
        return Ok(SegmentRemappingOutcome::Rejected(
            "Segment exceeds decoded frame count".to_owned(),
        ));
    }
    let (start_seconds, end_seconds, origin) = timing;
    let origin = match origin {
        Some(origin) => origin,
        None => before.get_item(0)?.extract()?,
    };
    let after_origin = after.get_item(0)?.extract::<f64>()?;
    let start_target = PyFloat::new(py, start_seconds - origin + after_origin);
    let start = nearest_boundary(&after, start_target.as_any())?;
    let last_before_frame = BigInt::from(before_count) - 1u8;
    let end = if end_frame == last_before_frame {
        after.len()? - 1
    } else {
        let end_target = PyFloat::new(py, end_seconds - origin + after_origin);
        nearest_boundary(&after, end_target.as_any())?
    };
    if end <= start {
        return Ok(SegmentRemappingOutcome::Rejected(format!(
            "Nearest processed PTS collapses segment {segment_id}"
        )));
    }
    Ok(SegmentRemappingOutcome::Boundaries(start, end))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn check_annotation_correction(before: f64, after: f64) -> PyResult<()> {
    let error = (after - before).abs();
    if !error.is_finite() || (error > 2.0 && error - 2.0 > 1e-9) {
        return Err(timeline_error("Annotation correction exceeds two seconds"));
    }
    Ok(())
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn legacy_annotation_boundary(search: BoundarySearch<'_>) -> PyResult<usize> {
    let BoundarySearch(FrameBoundaries(rows), target) = search;
    let n = rows.len()?;
    if n == 0
        || !target.extract::<f64>()?.is_finite()
        || rows.get_item(0)?.gt(&target)?
        || rows.get_item(n - 1)?.lt(&target)?
    {
        return Err(timeline_error(
            "Annotation lies outside the legacy timeline",
        ));
    }
    let i = nearest_boundary(&rows, &target)?;
    let distance = boundary_distance(&rows, i, &target)?.extract::<f64>()?;
    for j in i.saturating_sub(1)..=(i + 1).min(n - 1) {
        if i != j
            && (distance - boundary_distance(&rows, j, &target)?.extract::<f64>()?).abs()
                <= BOUNDARY_TIE_TOLERANCE_SECONDS
        {
            return Err(timeline_error("Annotation boundary mapping is ambiguous"));
        }
    }
    Ok(i)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn admit_processed_segments(
    current: Vec<(i64, i64, i64, bool)>,
    mappings: Vec<(i64, i64, i64, i64, i64)>,
) -> PyResult<Vec<(i64, i64)>> {
    let by_id: std::collections::HashMap<_, _> = mappings
        .into_iter()
        .map(|(id, a, b, c, d)| (id, (a, b, c, d)))
        .collect();
    if by_id.len() != current.len() || current.iter().any(|row| !by_id.contains_key(&row.0)) {
        return Err(timeline_error(
            "Segments changed during processed generation preparation",
        ));
    }
    current
        .into_iter()
        .map(|(id, start, end, outside)| {
            let &(a, b, c, d) = by_id.get(&id).ok_or_else(|| {
                timeline_error("Segments changed during processed generation preparation")
            })?;
            if (start, end) != (a, b) {
                return Err(timeline_error(
                    "Segment boundaries changed during processed generation preparation",
                ));
            }
            if outside && (c < a || d > b) {
                return Err(timeline_error(
                    "Processed mapping would extend outside-frame blackening coverage",
                ));
            }
            Ok((c, d))
        })
        .collect()
}

/// Resolve legacy frame coordinates without inferring an origin from the nominal rate.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn legacy_frame_coordinates(
    rows: crate::video_files::timeline_index::RecoveryRows<'_>,
    decoded: Vec<i64>,
    after: Vec<f64>,
    clock: (Option<i64>, Option<i64>),
) -> PyResult<(Vec<f64>, bool)> {
    let incomplete =
        || timeline_error("Annotation remapping requires complete unchanged frame ordinals");
    if decoded.len() + 1 != after.len() || decoded.is_empty() {
        return Err(incomplete());
    }
    let mut before = Vec::with_capacity(after.len());
    let mut changed = false;
    let mut rows = rows.0;
    for (index, (expected, new)) in decoded.into_iter().zip(after).enumerate() {
        let (number, tick, old): (i64, Option<i64>, Option<f64>) =
            rows.next().ok_or_else(incomplete)??.extract()?;
        if number != index as i64 {
            return Err(incomplete());
        }
        let mut seconds = old;
        if let Some(value) = tick.filter(|value| *value != expected) {
            let (Some(num), Some(den)) = clock else {
                return Err(timeline_error(
                    "Existing integer timestamps require their original time base",
                ));
            };
            if num <= 0 || den <= 0 {
                return Err(timeline_error(super::INVALID_CLOCK));
            }
            let projected = PresentationTick {
                tick: value.into(),
                clock: StreamClock {
                    numerator: num.into(),
                    denominator: den.into(),
                },
            }
            .seconds()?;
            check_annotation_correction(projected, new)?;
            seconds.get_or_insert(projected);
            changed = true;
        }
        let previous = seconds.unwrap_or(new);
        check_annotation_correction(previous, new)?;
        changed |= previous != new;
        before.push(previous);
    }
    if rows.next().transpose()?.is_some() {
        return Err(incomplete());
    }
    Ok((before, changed))
}
