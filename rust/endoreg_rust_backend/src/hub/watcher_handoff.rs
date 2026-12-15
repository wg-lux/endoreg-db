use num_bigint::{BigInt, Sign};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::PyInt;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods};

#[derive(PartialEq, Eq)]
struct FileSnapshot {
    device: BigInt,
    inode: BigInt,
    size: BigInt,
    modified_ns: BigInt,
}

impl FileSnapshot {
    fn from_python(
        (device, inode, size, modified_ns): (
            Bound<'_, PyInt>,
            Bound<'_, PyInt>,
            Bound<'_, PyInt>,
            Bound<'_, PyInt>,
        ),
    ) -> PyResult<Self> {
        Ok(Self {
            device: device.extract()?,
            inode: inode.extract()?,
            size: size.extract()?,
            modified_ns: modified_ns.extract()?,
        })
    }
}

/// The duration and observations of a single source readiness wait.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct WatcherSettleState {
    stable_after: f64,
    poll_interval: f64,
    deadline: f64,
    stable_since: Option<f64>,
    previous_snapshot: Option<FileSnapshot>,
}

#[gen_stub_pymethods]
#[pymethods]
impl WatcherSettleState {
    #[new]
    fn new(stable_after: f64, poll_interval: f64, timeout: f64, started_at: f64) -> Self {
        Self {
            stable_after,
            poll_interval,
            deadline: started_at + timeout.max(stable_after + poll_interval),
            stable_since: None,
            previous_snapshot: None,
        }
    }

    /// Return the changed previous size, readiness, and a delay when another poll is due.
    fn observe<'py>(
        &mut self,
        py: Python<'py>,
        snapshot: (
            Bound<'py, PyInt>,
            Bound<'py, PyInt>,
            Bound<'py, PyInt>,
            Bound<'py, PyInt>,
        ),
        now: f64,
    ) -> PyResult<(Option<Bound<'py, PyInt>>, bool, Option<f64>)> {
        let snapshot = FileSnapshot::from_python(snapshot)?;
        let nonempty = snapshot.size.sign() == Sign::Plus;
        let changed = self.previous_snapshot.as_ref() != Some(&snapshot);
        let previous_size = if changed {
            self.stable_since = nonempty.then_some(now);
            self.previous_snapshot
                .replace(snapshot)
                .map(|previous| previous.size.into_py(py).into_bound(py).downcast_into())
                .transpose()?
        } else {
            None
        };
        let ready = nonempty
            && if changed {
                self.stable_after <= 0.0
            } else {
                now - *self.stable_since.get_or_insert(now) >= self.stable_after
            };
        let delay = if ready || now >= self.deadline {
            None
        } else {
            let remaining = self.deadline - now;
            let remaining = if remaining < 0.01 { 0.01 } else { remaining };
            Some(if remaining < self.poll_interval {
                remaining
            } else {
                self.poll_interval
            })
        };
        Ok((previous_size, ready, delay))
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn watcher_snapshots_match(
    expected: (
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
    ),
    current: (
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
        Bound<'_, PyInt>,
    ),
) -> PyResult<bool> {
    Ok(FileSnapshot::from_python(expected)? == FileSnapshot::from_python(current)?)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn watcher_in_progress_name(
    lowercase_basename: PyBackedBytes,
    suffixes: Vec<PyBackedBytes>,
    markers: Vec<PyBackedBytes>,
) -> bool {
    suffixes
        .iter()
        .any(|suffix| lowercase_basename.ends_with(suffix))
        || markers.iter().any(|marker| {
            marker.is_empty()
                || lowercase_basename
                    .windows(marker.len())
                    .any(|window| window == marker.as_ref())
        })
}
