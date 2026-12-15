use crate::errors::NativeError;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};

#[derive(Debug, Eq, PartialEq)]
enum Coverage {
    Mapped(usize, usize),
    OutsideRecording,
    UnboundedInterval,
}

/// Presentation timestamps of the recording frames used by one processed generation.
#[gen_stub_pyclass]
#[pyclass(frozen)]
pub(crate) struct ActivationFrameIndex {
    recording_starts: Vec<i128>,
}

impl ActivationFrameIndex {
    fn classify(&self, start_floor: i128, end_ceiling: i128, is_point: bool) -> Coverage {
        let starts = &self.recording_starts;
        if start_floor < starts[0] {
            return Coverage::OutsideRecording;
        }
        if end_ceiling > starts[starts.len() - 1] {
            return Coverage::UnboundedInterval;
        }

        let window_start = starts[starts.partition_point(|&tick| tick <= start_floor) - 1];
        let first = starts.partition_point(|&tick| tick < window_start);
        let end = if is_point {
            first
        } else {
            starts.partition_point(|&tick| tick < end_ceiling)
        };
        Coverage::Mapped(first, end)
    }
}

#[gen_stub_pymethods]
#[pymethods]
impl ActivationFrameIndex {
    #[new]
    pub(crate) fn new(recording_starts: Vec<i128>) -> PyResult<Self> {
        if recording_starts.is_empty()
            || recording_starts[0] < 0
            || recording_starts.windows(2).any(|pair| pair[1] < pair[0])
        {
            return Err(NativeError::timeline(
                "Ancestry timestamps must be nonempty, nonnegative and nondecreasing.".into(),
            )
            .into());
        }
        Ok(Self { recording_starts })
    }

    /// Locate half-open frame coverage using exact floor/ceiling projections of the anchors.
    pub(crate) fn coverage(
        &self,
        start_floor: i128,
        end_ceiling: i128,
        is_point: bool,
    ) -> PyResult<(&'static str, Option<(usize, usize)>)> {
        if end_ceiling < start_floor {
            return Err(
                NativeError::timeline("Activation frame coverage is reversed".into()).into(),
            );
        }
        Ok(match self.classify(start_floor, end_ceiling, is_point) {
            Coverage::Mapped(first, end) => ("mapped", Some((first, end))),
            Coverage::OutsideRecording => ("outside_recording", None),
            Coverage::UnboundedInterval => ("unbounded_interval", None),
        })
    }
}
