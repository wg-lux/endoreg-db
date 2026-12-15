//! Hub transfer state and storage placement; mirrors endoreg_db/services/hub.

use pyo3::prelude::*;

pub(crate) mod electrical_sample_alignment;
pub(crate) mod storage_placement;
pub(crate) mod storage_reconciliation;
pub(crate) mod storage_rotation;
pub(crate) mod transfer_state;
pub(crate) mod watcher_handoff;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        electrical_sample_alignment::select_electrical_sample_indices,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        storage_placement::storage_balance_capacity,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_placement::storage_balance_prefix_count,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_placement::storage_telemetry_policy_usable,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_placement::select_storage_placement_index,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        storage_reconciliation::classify_storage_observation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_reconciliation::finish_storage_absence,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_reconciliation::classify_storage_node_health,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        storage_rotation::plan_storage_rotation_transition,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::storage_rotation_allows_receipt,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::storage_balance_work_allows_retry,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::storage_rotation_allows_retry,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::validate_storage_rotation_receipt_request,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        transfer_state::reduce_hub_transfer_event,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::hub_failure_is_retryable,
        module
    )?)?;

    module.add_class::<watcher_handoff::WatcherSettleState>()?;
    module.add_function(wrap_pyfunction!(
        watcher_handoff::watcher_snapshots_match,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        watcher_handoff::watcher_in_progress_name,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::outbound_resource_error,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::outbound_destination_error,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::inbound_processed_video,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::envelope_mismatches,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::rotation_lease_subject_required,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_rotation::rotation_evidence_matches,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        transfer_state::exact_envelope_replay,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_placement::balance_node_order,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        storage_placement::balance_work_order,
        module
    )?)?;
    Ok(())
}
