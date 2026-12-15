use crate::errors::NativeError;
use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};

/// Incremental validation and cadence evidence for decoded frame timestamps.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct FrameProbeTimeline {
    #[pyo3(get)]
    frame_count: usize,
    first_seconds: f64,
    last_seconds: f64,
    last_tick: Option<Py<PyInt>>,
    minimum_cadence: f64,
    maximum_cadence: f64,
}

#[gen_stub_pymethods]
#[pymethods]
impl FrameProbeTimeline {
    #[new]
    fn new() -> Self {
        Self {
            frame_count: 0,
            first_seconds: 0.0,
            last_seconds: 0.0,
            last_tick: None,
            minimum_cadence: f64::INFINITY,
            maximum_cadence: 0.0,
        }
    }

    fn observe(&mut self, py: Python<'_>, tick: Bound<'_, PyInt>, seconds: f64) -> PyResult<()> {
        if !seconds.is_finite() || seconds < 0.0 || PyAnyMethods::lt(tick.as_any(), 0)? {
            return Err(NativeError::timeline(format!(
                "Frame {} has an invalid presentation timestamp",
                self.frame_count
            ))
            .into());
        }

        if let Some(last_tick) = &self.last_tick {
            if seconds <= self.last_seconds || PyAnyMethods::le(tick.as_any(), last_tick.bind(py))?
            {
                return Err(NativeError::timeline(
                    "Frame presentation timestamps must be strictly increasing".into(),
                )
                .into());
            }
            let cadence = seconds - self.last_seconds;
            self.minimum_cadence = self.minimum_cadence.min(cadence);
            self.maximum_cadence = self.maximum_cadence.max(cadence);
        } else {
            self.first_seconds = seconds;
        }

        self.last_tick = Some(tick.unbind());
        self.last_seconds = seconds;
        self.frame_count += 1;
        Ok(())
    }

    fn summary(&self) -> Option<(f64, f64, f64, f64)> {
        (self.frame_count >= 2).then_some((
            self.first_seconds,
            self.last_seconds,
            self.minimum_cadence,
            self.maximum_cadence,
        ))
    }
}
