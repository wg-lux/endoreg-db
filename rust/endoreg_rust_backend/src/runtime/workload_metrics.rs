use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyDict, PyInt, PyString};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

static TASK_FAMILIES: PyOnceLock<Py<PyDict>> = PyOnceLock::new();

const TASK_FAMILY_NAMES: &[(&str, &str)] = &[
    ("endoreg_db.video_upload_import", "video_upload_import"),
    ("endoreg_db.video_reimport", "video_reimport"),
    (
        "endoreg_db.video_fps_normalization",
        "video_fps_normalization",
    ),
    (
        "endoreg_db.video_anonymization_correction",
        "video_anonymization_correction",
    ),
    (
        "endoreg_db.video_post_validation_rebuild",
        "video_post_validation_rebuild",
    ),
    (
        "endoreg_db.tasks.video_hls_materialization",
        "video_hls_materialization",
    ),
    (
        "endoreg_db.segment_annotation_expansion",
        "segment_annotation_expansion",
    ),
    (
        "endoreg_db.video_temporal_inference",
        "video_temporal_inference",
    ),
    ("endoreg_db.model_training", "model_training"),
    ("endoreg_db.report_llm_reimport", "report_llm_reimport"),
    ("endoreg_db.report_llm_import", "report_llm_import"),
    ("endoreg_db.process_upload_job", "pipeline_ingest"),
    ("endoreg_db.retry_due_upload_jobs", "upload_job_retry"),
    (
        "endoreg_db.retry_due_model_training_runs",
        "model_training_retry",
    ),
    (
        "endoreg_db.refresh_audit_ledger_integrity_status",
        "audit_ledger_integrity",
    ),
    (
        "endoreg_db.frame_annotation_export",
        "frame_annotation_export",
    ),
];

inventory::submit! {
    PyFunctionInfo {
        name: "workload_task_family",
        parameters: &[
            parameter("task_name", || annotation("object")),
        ],
        r#return: || annotation("str"),
        doc: "Return the bounded family of a recognized workload task name.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn workload_task_family(task_name: &Bound<'_, PyAny>) -> PyResult<String> {
    let py = task_name.py();
    if !task_name.is_instance(py.get_type::<PyString>().as_any())? {
        return Ok("unknown".to_owned());
    }
    let families = TASK_FAMILIES.get_or_try_init(py, || {
        let families = PyDict::new(py);
        for &(task, family) in TASK_FAMILY_NAMES {
            families.set_item(task, family)?;
        }
        Ok::<_, PyErr>(families.unbind())
    })?;
    match families.bind(py).get_item(task_name)? {
        Some(family) => family.extract(),
        None => Ok("unknown".to_owned()),
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "workload_retry_bucket",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: || annotation("str"),
        doc: "Classify a retry count into the existing bounded metric buckets.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn workload_retry_bucket(value: &Bound<'_, PyAny>) -> PyResult<&'static str> {
    let py = value.py();
    if !value.is_instance(py.get_type::<PyInt>().as_any())?
        || value.is_instance(py.get_type::<PyBool>().as_any())?
        || value.lt(0)?
    {
        return Ok("unknown");
    }
    Ok(if value.eq(0)? {
        "0"
    } else if value.eq(1)? {
        "1"
    } else if value.le(3)? {
        "2_to_3"
    } else {
        "4_or_more"
    })
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_workload_clock(started_at: f64) -> Option<f64> {
    started_at.is_finite().then_some(started_at)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn workload_duration_seconds(started_at: f64, finished_at: f64) -> Option<f64> {
    let duration = finished_at - started_at;
    (duration.is_finite() && duration >= 0.0).then_some(duration)
}
