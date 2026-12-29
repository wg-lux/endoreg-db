//! Project half-open segment ranges onto exact generation and recording ticks.

use crate::errors::NativeError;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use num_bigint::{BigInt, Sign};
use num_traits::ToPrimitive;
use pyo3::types::{PyInt, PyList};
use pyo3::{prelude::*, Borrowed};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "project_segment_coordinates",
        parameters: &[
            parameter("segments", || annotation("typing.Sequence[tuple[int, int, int]]")),
            parameter("recording", || annotation("tuple[list[int], list[int]] | None")),
            parameter("output_ticks", || annotation("list[int]")),
        ],
        r#return: || annotation("list[tuple[tuple[int, int, int, int], tuple[int, int, int, int] | None]]"),
        doc: "Project the included frame endpoints on both timelines.",
        ..FUNCTION_STUB
    }
}

pub(crate) struct SegmentRange {
    id: BigInt,
    start: BigInt,
    end: BigInt,
}

impl<'py> FromPyObject<'_, 'py> for SegmentRange {
    type Error = PyErr;

    fn extract(value: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let (id, start, end) = value.extract()?;
        Ok(Self { id, start, end })
    }
}

impl SegmentRange {
    fn included_frames(&self, frame_count: usize) -> Result<(usize, usize), NativeError> {
        if self.start.sign() == Sign::Minus || self.end <= self.start {
            return Err(NativeError::timeline(format!(
                "Segment {} requires 0 <= start < exclusive end.",
                self.id
            )));
        }
        match (self.start.to_usize(), self.end.to_usize()) {
            (Some(start), Some(end)) if end <= frame_count => Ok((start, end - 1)),
            _ => Err(NativeError::timeline(format!(
                "Segment {} exceeds the processed timeline of {frame_count} frames.",
                self.id
            ))),
        }
    }
}

/// Read only selected entries from the already-validated timeline and ancestry.
#[derive(FromPyObject)]
#[pyo3(transparent)]
pub(crate) struct IntegerList<'py>(Bound<'py, PyList>);

type FrameEndpoints = (usize, usize, Py<PyInt>, Py<PyInt>);
type ProjectedSegment = (FrameEndpoints, Option<FrameEndpoints>);

impl IntegerList<'_> {
    fn endpoints(&self, first: usize, last: usize) -> PyResult<FrameEndpoints> {
        Ok((
            first,
            last,
            self.0.get_item(first)?.extract()?,
            self.0.get_item(last)?.extract()?,
        ))
    }
}

#[pyfunction]
#[pyo3(signature = (segments, recording, output_ticks))]
pub(crate) fn project_segment_coordinates(
    segments: Vec<SegmentRange>,
    recording: Option<(IntegerList<'_>, IntegerList<'_>)>,
    output_ticks: IntegerList<'_>,
) -> PyResult<Vec<ProjectedSegment>> {
    let frame_count = output_ticks.0.len();
    segments
        .iter()
        .map(|segment| {
            let (first, last) = segment.included_frames(frame_count)?;
            let generation = output_ticks.endpoints(first, last)?;
            let original = recording
                .as_ref()
                .map(|(ancestry, ticks)| {
                    ticks.endpoints(
                        ancestry.0.get_item(first)?.extract()?,
                        ancestry.0.get_item(last)?.extract()?,
                    )
                })
                .transpose()?;
            Ok((generation, original))
        })
        .collect()
}
