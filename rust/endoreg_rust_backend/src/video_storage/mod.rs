//! Storage profile policy and timestamp probes; mirrors endoreg_db/services/video_storage.

use pyo3::prelude::*;

pub(crate) mod format_reconciliation;
pub(crate) mod frame_probe;
pub(crate) mod frame_provenance;
pub(crate) mod integrity_probe;
pub(crate) mod processed_transcode_policy;
pub(crate) mod storage_profile;
pub(crate) mod timeline_validation;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<format_reconciliation::VideoFormatProjection>()?;
    module.add_function(wrap_pyfunction!(
        format_reconciliation::project_video_format,
        module
    )?)?;

    module.add_class::<frame_probe::FrameProbeTimeline>()?;

    module.add_function(wrap_pyfunction!(
        frame_provenance::read_encoder_frame_provenance,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        frame_provenance::classify_presentation_timestamp_identity,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        integrity_probe::compare_recorded_media_digest,
        module
    )?)?;
    module.add_class::<integrity_probe::IntegrityProbeMetadata>()?;
    module.add_function(wrap_pyfunction!(
        integrity_probe::is_positive_integrity_fps,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        integrity_probe::select_integrity_probe_fps,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        integrity_probe::project_integrity_probe_metadata,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        processed_transcode_policy::summarize_processed_transcode_statuses,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processed_transcode_policy::evaluate_processed_transcode_candidate,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        storage_profile::storage_profile_policy_rows,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        timeline_validation::video_duration_violation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_validation::video_temporal_metadata_violation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_validation::video_annotation_resample_violation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_validation::source_coordinate_admission,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processed_transcode_policy::admit_transcode_generation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        processed_transcode_policy::transcode_stage,
        module
    )?)?;
    Ok(())
}
