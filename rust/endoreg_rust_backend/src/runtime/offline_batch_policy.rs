use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString, PyTuple};
use pyo3_stub_gen::{
    derive::{gen_stub_pyclass, gen_stub_pyfunction, gen_stub_pymethods},
    inventory,
    type_info::PyFunctionInfo,
};

/// Keep the deadline and heartbeat cadence for one supervised child process.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct OfflineBatchPollSchedule {
    started_at: f64,
    deadline: f64,
    next_heartbeat: f64,
    heartbeat_seconds: f64,
    poll_interval_seconds: f64,
}

#[gen_stub_pymethods]
#[pymethods]
impl OfflineBatchPollSchedule {
    #[new]
    fn new(
        started_at: f64,
        max_runtime_seconds: f64,
        heartbeat_seconds: f64,
        poll_interval_seconds: f64,
    ) -> Self {
        Self {
            started_at,
            deadline: started_at + max_runtime_seconds,
            next_heartbeat: started_at + heartbeat_seconds,
            heartbeat_seconds,
            poll_interval_seconds,
        }
    }

    /// Return the next bounded child wait, or signal that its deadline has arrived.
    fn wait_timeout(&self, now: f64) -> Option<f64> {
        if now >= self.deadline {
            return None;
        }
        Some(
            self.poll_interval_seconds
                .min((self.deadline - now).max(0.001)),
        )
    }

    /// After a timed-out wait, return the age of a due heartbeat and advance its cadence.
    fn heartbeat_elapsed(&mut self, now: f64) -> Option<f64> {
        if now >= self.next_heartbeat {
            self.next_heartbeat = now + self.heartbeat_seconds;
            Some(now - self.started_at)
        } else {
            None
        }
    }
}

/// Encode the ordered Snakemake resource assignments without narrowing integers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn offline_batch_resource_arguments(
    mem_mb: &Bound<'_, PyInt>,
    gpu: &Bound<'_, PyInt>,
    rust_workers: &Bound<'_, PyInt>,
) -> PyResult<(String, String, String)> {
    Ok((
        format!("mem_mb={}", mem_mb.str()?.to_str()?),
        format!("gpu={}", gpu.str()?.to_str()?),
        format!("rust_workers={}", rust_workers.str()?.to_str()?),
    ))
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_offline_batch_command",
        parameters: &[
            parameter("executable", || annotation("str")),
            parameter("snakefile", || annotation("str")),
            parameter("profile", || annotation("str")),
            parameter("workflow_config", || annotation("str")),
            parameter("cores", || annotation("str")),
            parameter("resource_arguments", || annotation("tuple[str, ...]")),
            parameter("batch_id", || annotation("str")),
        ],
        r#return: || annotation("tuple[str, ...]"),
        doc: "Construct the ordered Snakemake command without recoding filesystem paths.",
        ..FUNCTION_STUB
    }
}

/// Construct the ordered Snakemake command without recoding filesystem paths.
#[pyfunction]
pub(crate) fn plan_offline_batch_command<'py>(
    executable: Bound<'py, PyString>,
    snakefile: Bound<'py, PyString>,
    profile: Bound<'py, PyString>,
    workflow_config: Bound<'py, PyString>,
    cores: Bound<'py, PyString>,
    resource_arguments: &Bound<'py, PyTuple>,
    batch_id: Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = executable.py();
    let mut arguments: Vec<_> = [
        executable,
        PyString::new(py, "-m"),
        PyString::new(py, "snakemake"),
        PyString::new(py, "--snakefile"),
        snakefile,
        PyString::new(py, "--profile"),
        profile,
        PyString::new(py, "--configfile"),
        workflow_config,
        PyString::new(py, "--cores"),
        cores,
        PyString::new(py, "--resources"),
    ]
    .into_iter()
    .map(Bound::into_any)
    .collect();
    arguments.extend(resource_arguments.iter());
    arguments.push(PyString::new(py, "--config").into_any());
    arguments.push(PyString::new(py, "batch_id=").as_any().add(batch_id)?);
    PyTuple::new(py, arguments)
}

/// Check the supervisor's worker limit without narrowing configuration integers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn offline_batch_runner_exceeds_core_budget<'py>(
    rust_workers: &Bound<'py, PyInt>,
    cores: &Bound<'py, PyInt>,
) -> PyResult<bool> {
    rust_workers.gt(cores)
}

const RESOURCE_LABELS: [(&str, &str); 4] = [
    ("threads", "cores"),
    ("mem_mb", "mem_mb"),
    ("gpu", "gpu"),
    ("rust_workers", "rust_workers"),
];

const REQUIRED_FILE_IDENTITY: (&str, &str) = ("batch_file_identity", "batch_file_identity_v1");

fn describe_resource_excess<'py>(
    required: &[Bound<'py, PyInt>; 4],
    budget: &[Bound<'py, PyInt>; 4],
) -> PyResult<Vec<String>> {
    let mut details = Vec::new();
    // Configuration integers retain their Python precision and representation.
    for ((required, allowed), (required_label, budget_label)) in
        required.iter().zip(budget).zip(RESOURCE_LABELS)
    {
        if required.gt(allowed)? {
            details.push(format!(
                "{required_label}={} > {budget_label}={}",
                required.str()?.to_str()?,
                allowed.str()?.to_str()?,
            ));
        }
    }
    Ok(details)
}

/// Check enabled offline work in workflow order, followed by its declared capabilities.
///
/// Stage rows are video import, report import, video transcode, and HTTP Live Streaming materialization.
/// Resource vectors are cores or threads, memory in megabytes, graphics processors, and Rust workers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn offline_batch_workflow_policy_error<'py>(
    budget: [Bound<'py, PyInt>; 4],
    stages: [(bool, [Bound<'py, PyInt>; 4]); 4],
    declared_capabilities: Vec<(Bound<'py, PyString>, Bound<'py, PyString>)>,
) -> PyResult<Option<String>> {
    let [video_import, report_import, video_transcode, video_hls_materialization] = stages;
    let requires_file_identity = video_import.0;
    for (stage, (enabled, required)) in [
        ("video_import", video_import),
        ("report_import", report_import),
        ("video_transcode", video_transcode),
        ("video_hls_materialization", video_hls_materialization),
    ] {
        if !enabled {
            continue;
        }
        let exceeded = describe_resource_excess(&required, &budget)?;
        if !exceeded.is_empty() {
            return Ok(Some(format!(
                "Runner resource budget cannot schedule configured {stage} jobs: {}.",
                exceeded.join(", "),
            )));
        }
    }

    if requires_file_identity {
        let (required_name, required_version) = REQUIRED_FILE_IDENTITY;
        for (name, version) in declared_capabilities {
            if PyAnyMethods::eq(name.as_any(), required_name)?
                && PyAnyMethods::eq(version.as_any(), required_version)?
            {
                return Ok(None);
            }
        }
        return Ok(Some(format!(
            "Configured video imports require native capability {required_name}/{required_version}.",
        )));
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn schedule_uses_the_exact_deadline_and_heartbeat_boundaries() {
        let mut schedule = OfflineBatchPollSchedule::new(0.0, 5.0, 1.0, 0.25);
        assert_eq!(schedule.heartbeat_elapsed(0.999), None);
        assert_eq!(schedule.heartbeat_elapsed(1.0), Some(1.0));
        assert_eq!(schedule.heartbeat_elapsed(1.0), None);
        assert_eq!(schedule.wait_timeout(4.875), Some(0.125));
        assert_eq!(schedule.wait_timeout(5.0), None);
    }
}
