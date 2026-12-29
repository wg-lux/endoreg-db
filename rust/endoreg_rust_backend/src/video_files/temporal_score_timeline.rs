//! Validate model score coordinates and materialize segments on the canonical timeline.

use crate::stubs::annotation;
use pyo3::types::{PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType};
use pyo3::{prelude::*, Borrowed};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, PyStubType, TypeInfo};

use super::timeline_index::validate_timeline_timestamp;

const FRAME_NUMBERS_ERROR: &str =
    "Frame-score frame numbers must be complete and strictly increasing.";
const FRAME_RANGE_ERROR: &str = "Frame-score frame numbers exceed the annotation generation.";
const TIMESTAMP_ERROR: &str =
    "Frame-score presentation timestamps must be complete, finite, and non-negative.";
const TIMESTAMP_ORDER_ERROR: &str =
    "Frame-score presentation timestamps must be strictly increasing.";
const TIMESTAMP_GENERATION_ERROR: &str =
    "Frame-score presentation timestamps differ from the annotation generation.";
const TERMINAL_ERROR: &str = "The terminal score boundary differs from the annotation generation.";
const SCORE_TIMESTAMP_TOLERANCE_SECONDS: f64 = 1e-6;
const SEGMENT_DURATION_TOLERANCE_SECONDS: f64 = 1e-9;

fn config_error(error_type: &Bound<'_, PyType>, message: &str) -> PyErr {
    PyErr::from_type(error_type.clone(), (message.to_owned(),))
}

pub(crate) struct ScoreFrameNumbers<'py>(Bound<'py, PyTuple>);

impl<'py> FromPyObject<'_, 'py> for ScoreFrameNumbers<'py> {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        Ok(Self(value.cast::<PyTuple>()?.to_owned()))
    }
}

impl PyStubType for ScoreFrameNumbers<'_> {
    fn type_output() -> TypeInfo {
        annotation("tuple[int, ...]")
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_temporal_score_frame_numbers(
    frame_numbers: ScoreFrameNumbers<'_>,
    row_count: usize,
    error_type: &Bound<'_, PyType>,
) -> PyResult<()> {
    if frame_numbers.0.len() != row_count {
        return Err(config_error(error_type, FRAME_NUMBERS_ERROR));
    }
    let mut previous: Option<Bound<'_, PyAny>> = None;
    for number in frame_numbers.0.iter() {
        if !number.is_exact_instance_of::<PyInt>()
            || number.lt(0)?
            || matches!(&previous, Some(prior) if prior.ge(&number)?)
        {
            return Err(config_error(error_type, FRAME_NUMBERS_ERROR));
        }
        previous = Some(number);
    }
    Ok(())
}

fn timestamps_agree(observed: f64, canonical: f64) -> bool {
    observed == canonical
        || (observed.is_finite()
            && canonical.is_finite()
            && (observed - canonical).abs() <= SCORE_TIMESTAMP_TOLERANCE_SECONDS)
}

type ObservedCoordinates<'py> = (Option<Bound<'py, PyAny>>, Option<Bound<'py, PyAny>>);

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn resolve_temporal_score_timestamps<'py>(
    frame_numbers: ScoreFrameNumbers<'py>,
    boundaries: Vec<f64>,
    observations: ObservedCoordinates<'py>,
    error_types: (Bound<'py, PyType>, Bound<'py, PyType>),
) -> PyResult<(Vec<f64>, (usize, f64))> {
    let (error_type, timeline_error_type) = error_types;
    let (observed_timestamps, observed_terminal) = observations;
    let py = frame_numbers.0.py();
    let out_of_range = || config_error(&error_type, FRAME_RANGE_ERROR);
    let last = frame_numbers
        .0
        .len()
        .checked_sub(1)
        .ok_or_else(out_of_range)?;
    let terminal_frame = frame_numbers
        .0
        .get_item(last)?
        .extract::<usize>()
        .ok()
        .and_then(|last| last.checked_add(1))
        .filter(|terminal| *terminal < boundaries.len())
        .ok_or_else(out_of_range)?;
    let canonical = frame_numbers
        .0
        .iter()
        .map(|number| {
            let index = number.extract::<usize>().map_err(|_| out_of_range())?;
            boundaries.get(index).copied().ok_or_else(out_of_range)
        })
        .collect::<PyResult<Vec<_>>>()?;
    let observed = observed_timestamps
        .map(|values| {
            let float = py.get_type::<PyFloat>();
            values
                .try_iter()?
                .map(|item| {
                    let value = item?;
                    if value.is_exact_instance_of::<PyFloat>() {
                        value.extract::<f64>()
                    } else {
                        float.call1((value,))?.extract::<f64>()
                    }
                })
                .collect::<PyResult<Vec<_>>>()
        })
        .transpose()?;
    let timestamps = observed.as_deref().unwrap_or(&canonical);
    if timestamps.len() != canonical.len() {
        return Err(config_error(&error_type, TIMESTAMP_ERROR));
    }
    for &timestamp in timestamps {
        if let Err(cause) = validate_timeline_timestamp(timestamp, "Timestamp") {
            let timeline_error = PyErr::from_type(
                timeline_error_type.clone(),
                (cause.value(py).str()?.unbind(),),
            );
            timeline_error.set_cause(py, Some(cause));
            let failure = config_error(&error_type, TIMESTAMP_ERROR);
            failure.set_cause(py, Some(timeline_error));
            return Err(failure);
        }
    }
    if timestamps.windows(2).any(|pair| pair[1] <= pair[0]) {
        return Err(config_error(&error_type, TIMESTAMP_ORDER_ERROR));
    }
    if !timestamps
        .iter()
        .zip(&canonical)
        .all(|(&observed, &canonical)| timestamps_agree(observed, canonical))
    {
        return Err(config_error(&error_type, TIMESTAMP_GENERATION_ERROR));
    }
    let terminal_timestamp = boundaries[terminal_frame];
    if let Some(observed) = observed_terminal {
        let (frame, timestamp) = observed.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>()?;
        if frame.ne(terminal_frame)? || !timestamps_agree(timestamp.extract()?, terminal_timestamp)
        {
            return Err(config_error(&error_type, TERMINAL_ERROR));
        }
    }
    Ok((canonical, (terminal_frame, terminal_timestamp)))
}

pub(crate) struct TemporalSegmentSequences(Py<PyDict>);

impl<'py> IntoPyObject<'py> for TemporalSegmentSequences {
    type Target = PyDict;
    type Output = Bound<'py, PyDict>;
    type Error = std::convert::Infallible;

    fn into_pyobject(self, py: Python<'py>) -> Result<Self::Output, Self::Error> {
        Ok(self.0.into_bound(py))
    }
}

impl PyStubType for TemporalSegmentSequences {
    fn type_output() -> TypeInfo {
        annotation("dict[str, list[tuple[int, int]]]")
    }
}

type ScoreCoordinates<'py> = (ScoreFrameNumbers<'py>, Vec<f64>, (Bound<'py, PyAny>, f64));
type IndexedLabelSegments<'py> = (Bound<'py, PyString>, Vec<(usize, usize)>);

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn merge_temporal_score_segments<'py>(
    segments: &Bound<'py, PyAny>,
    coordinates: ScoreCoordinates<'py>,
    duration_limits: (f64, f64),
    error_type: &Bound<'py, PyType>,
) -> PyResult<TemporalSegmentSequences> {
    let py = segments.py();
    let (frame_numbers, timestamps, (terminal_frame, terminal_timestamp)) = coordinates;
    let (minimum_duration, maximum_gap) = duration_limits;
    let label_indices = PyDict::new(py);
    let mut grouped: Vec<IndexedLabelSegments<'_>> = Vec::new();
    let integer = py.get_type::<PyInt>();
    for segment in segments.try_iter()? {
        let segment = segment?;
        let label = segment.getattr("label")?.str()?;
        let start = integer.call1((segment.getattr("start_frame")?,))?;
        let end = integer.call1((segment.getattr("end_frame")?,))?;
        let start_index = start.extract::<usize>().ok();
        let end_index = end.extract::<usize>().ok();
        let (start_index, end_index) = match (start_index, end_index) {
            (Some(start), Some(end)) if start <= end && end < timestamps.len() => (start, end),
            _ => {
                let message = PyString::new(
                    py,
                    "lx-ai-core returned a temporal segment outside the scored presentation timeline: {} [{}, {}].",
                )
                .call_method1("format", (&label, &start, &end))?;
                return Err(PyErr::from_type(error_type.clone(), (message.unbind(),)));
            }
        };
        let index = if let Some(index) = label_indices.get_item(&label)? {
            index.extract::<usize>()?
        } else {
            let index = grouped.len();
            label_indices.set_item(&label, index)?;
            grouped.push((label, Vec::new()));
            index
        };
        grouped[index].1.push((start_index, end_index));
    }

    let sequences = PyDict::new(py);
    for (label, mut ranges) in grouped {
        ranges.sort_unstable();
        let mut merged: Vec<(usize, usize)> = Vec::new();
        for (start, end) in ranges {
            if let Some((_, previous_end)) = merged.last_mut() {
                let previous_boundary = timestamps
                    .get(*previous_end + 1)
                    .copied()
                    .unwrap_or(terminal_timestamp);
                let gap = timestamps[start] - previous_boundary;
                if gap <= maximum_gap + SEGMENT_DURATION_TOLERANCE_SECONDS {
                    *previous_end = (*previous_end).max(end);
                    continue;
                }
            }
            merged.push((start, end));
        }
        let materialized = PyList::empty(py);
        for (start, end) in merged {
            let exclusive_end = end + 1;
            let end_timestamp = timestamps
                .get(exclusive_end)
                .copied()
                .unwrap_or(terminal_timestamp);
            let duration = end_timestamp - timestamps[start];
            if duration + SEGMENT_DURATION_TOLERANCE_SECONDS < minimum_duration {
                continue;
            }
            let end_frame = if exclusive_end < timestamps.len() {
                frame_numbers.0.get_item(exclusive_end)?
            } else {
                terminal_frame.clone()
            };
            materialized.append((frame_numbers.0.get_item(start)?, end_frame))?;
        }
        if !materialized.is_empty() {
            sequences.set_item(label, materialized)?;
        }
    }
    Ok(TemporalSegmentSequences(sequences.unbind()))
}
