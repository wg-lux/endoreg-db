//! Media validation, identifier erasure, cleanup and export integrity decisions; mirrors endoreg_db/services/media.

use pyo3::prelude::*;
pub(crate) mod evidence;

pub(crate) mod csv_export;
pub(crate) mod decisions;
pub(crate) mod evaluation_manifest;
pub(crate) mod export_file_names;
pub(crate) mod frame_intervals;
pub(crate) mod identity_boundary;
pub(crate) mod phi_regions;
pub(crate) mod privacy_metrics;
pub(crate) mod privacy_search;

/// Add this domain's functions and classes to the extension module.
#[expect(
    clippy::unsafe_removed_from_name,
    reason = "PyO3 renames the binding whose public name contains `unsafe`"
)]
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(evidence::media_lease_policy, module)?)?;
    module.add_function(wrap_pyfunction!(evidence::validate_media_flags, module)?)?;

    module.add_function(wrap_pyfunction!(evidence::validate_media_advance, module)?)?;
    module.add_function(wrap_pyfunction!(
        evidence::validate_video_export_evidence,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(evidence::validate_frame_batch, module)?)?;

    module.add_function(wrap_pyfunction!(csv_export::neutralize_csv_cells, module)?)?;
    module.add_function(wrap_pyfunction!(csv_export::encode_csv_row, module)?)?;

    module.add_function(wrap_pyfunction!(
        decisions::direct_identifier_fields,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        decisions::direct_identifier_clear_values,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        decisions::media_validation_available,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        decisions::video_hub_export_blocker,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        decisions::hub_export_integrity_blocker,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(decisions::hub_export_integrity, module)?)?;
    module.add_function(wrap_pyfunction!(
        decisions::raw_video_cleanup_blockers,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        evaluation_manifest::evaluation_manifest_public_label,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        evaluation_manifest::evaluation_manifest_nonnegative_integer,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        evaluation_manifest::evaluation_manifest_nonnegative_float,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        evaluation_manifest::evaluation_manifest_unsafe_path,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        export_file_names::export_file_stem_contains_patient_name,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        export_file_names::sanitize_export_video_file_stem,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        frame_intervals::merge_frame_intervals,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        frame_intervals::build_blackening_filter_expression,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        frame_intervals::selected_frame_runs,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        frame_intervals::selected_frame_select_expression,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        identity_boundary::identity_field_is_blocked,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_boundary::identity_fields_are_blocked,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_boundary::identity_payload_is_blocked,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_boundary::contains_identity_markup,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_boundary::matched_residual_identifier_fields,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        identity_boundary::validate_hub_transfer_resource_fields,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        phi_regions::count_phi_region_matches,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        privacy_metrics::group_privacy_release_rows,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::audit_privacy_release_projections,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::integrate_wasserstein_intervals,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::privacy_wasserstein_samples,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::privacy_categorical_distribution,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::privacy_total_variation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::privacy_jensen_shannon,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_metrics::privacy_constraint_satisfied,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        privacy_search::prepare_k_pseudonymity_rows,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        privacy_search::search_k_pseudonymous_release,
        module
    )?)?;
    Ok(())
}
