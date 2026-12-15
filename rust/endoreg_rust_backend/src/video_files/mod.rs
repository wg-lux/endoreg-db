//! Frame records, frame ancestry and timeline index; mirrors endoreg_db/services/video_files.

use pyo3::prelude::*;

pub(crate) mod activation_alignment;
pub(crate) mod encoder_policy;
pub(crate) mod ffmpeg_commands;
pub(crate) mod frame_ancestry;
pub(crate) mod frames;
pub(crate) mod roi_filters;
pub(crate) mod segment_coordinates;
pub(crate) mod temporal_options;
pub(crate) mod temporal_score_timeline;
pub(crate) mod timeline_arithmetic;
pub(crate) mod timeline_index;
pub(crate) mod transcode_policy;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<activation_alignment::ActivationFrameIndex>()?;

    module.add_function(wrap_pyfunction!(
        encoder_policy::normalize_transcode_quality_mode,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        encoder_policy::ffmpeg_encoder_config,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        encoder_policy::ffmpeg_encoder_arguments,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_timestamp_repair_input_args,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_timestamp_repair_output_args,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_transcode_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_filter_transcode_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffprobe_stream_info_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_frame_image_encoder_args,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_extract_frames_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_extract_frame_range_command,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        ffmpeg_commands::ffmpeg_extract_selected_frames_command,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        frame_ancestry::compose_frame_ancestry,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        frames::parse_extracted_frame_numbers,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(frames::build_frame_records, module)?)?;
    module.add_function(wrap_pyfunction!(
        frames::build_expected_frame_records,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        roi_filters::build_region_mask_filters,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        segment_coordinates::project_segment_coordinates,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        temporal_options::normalize_legacy_temporal_options,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        temporal_options::coerce_temporal_option_float,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        temporal_score_timeline::validate_temporal_score_frame_numbers,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        temporal_score_timeline::resolve_temporal_score_timestamps,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        temporal_score_timeline::merge_temporal_score_segments,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::presentation_sequence_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::validate_canonical_tick_equivalence,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::nearest_processed_boundary,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::validated_processed_duration_tolerance,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::validate_processed_relative_drift,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::remap_processed_segment,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::validate_timeline_clock_base,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::presentation_tick_fraction_parts,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::presentation_tick_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::validate_timeline_decoder_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::observed_adjacent_frame_durations,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        timeline_index::validate_scalar_timeline_mapping,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::scalar_timeline_end_timestamp,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::scalar_frame_number_to_seconds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::scalar_seconds_to_frame_number,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_scalar_timeline_frame_number,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_scalar_display_frame_number,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_scalar_persisted_timestamp,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_scalar_timestamp,
        module
    )?)?;
    module.add_class::<timeline_index::TimelineIndex>()?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_timeline_timestamp,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_timeline_frame_bounds,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        transcode_policy::ffmpeg_stderr_indicates_timestamp_fault,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transcode_policy::ffmpeg_transcode_retry_plan,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transcode_policy::ffmpeg_timestamp_repair_passes,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::canonical_evidence_indices,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_recovery_operator,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::timestamp_recovery_plan,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_index::validate_recovery_bounds,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::check_annotation_correction,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::legacy_annotation_boundary,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::admit_processed_segments,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        temporal_options::temporal_reservation_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        temporal_options::temporal_rebuild_blocker,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transcode_policy::blackening_retry_cap,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        timeline_arithmetic::timeline_remapping::legacy_frame_coordinates,
        module
    )?)?;
    Ok(())
}
