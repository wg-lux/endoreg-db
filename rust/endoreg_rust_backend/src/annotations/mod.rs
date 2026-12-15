//! Segment and frame annotation status derivation; mirrors endoreg_db/services/annotations.

use pyo3::prelude::*;

pub(crate) mod active_learning;
pub(crate) mod annotation_status;
pub(crate) mod archive_index;
pub(crate) mod comparisons;
pub(crate) mod frame_buckets;
pub(crate) mod queue_selection;
pub(crate) mod segment_frame_rows;
pub(crate) mod training_manifest;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        active_learning::group_active_learning_frames,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        active_learning::validate_active_learning_selection,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        annotation_status::segment_status_with_history,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        annotation_status::derive_segment_annotation_status,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        annotation_status::derive_frame_annotation_status,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        annotation_status::normalize_frame_task_mode_token,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        annotation_status::normalize_frame_sampling_strategy_token,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        archive_index::index_annotation_export_members,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        comparisons::compare_frame_annotation_tracks,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        comparisons::compare_annotation_findings,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        comparisons::project_annotation_findings,
        module
    )?)?;

    module.add_class::<frame_buckets::SegmentFrameBucketPlan>()?;
    module.add_function(wrap_pyfunction!(
        frame_buckets::summarize_dataset_frame_buckets,
        module
    )?)?;

    module.add_class::<queue_selection::FrameQueueCandidatePools>()?;
    module.add_function(wrap_pyfunction!(
        queue_selection::rank_annotation_queue_labels,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        segment_frame_rows::segment_annotation_frame_rows,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        training_manifest::training_label_frequencies,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        training_manifest::project_training_frame_provenance,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        active_learning::review_candidate_weight,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(comparisons::annotation_tracks, module)?)?;
    module.add_function(wrap_pyfunction!(
        comparisons::annotation_predictions,
        module
    )?)?;
    module.add_class::<archive_index::AnnotationIdentityIndex>()?;
    Ok(())
}
