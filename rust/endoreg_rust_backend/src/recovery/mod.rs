//! Media recovery inventory, evidence probes, planning and run state, without unsafe code.
#![forbid(unsafe_code)]

use pyo3::prelude::*;

pub(crate) mod facts;
pub(crate) mod file_probe;
pub(crate) mod inventory;
pub(crate) mod planner;
pub(crate) mod run_state;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        file_probe::probe_media_recovery_files,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        inventory::classify_inventory_reference,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(planner::plan_media_recovery, module)?)?;
    module.add_function(wrap_pyfunction!(
        planner::media_recovery_apply_admission,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        run_state::media_recovery_run_initial_state,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        run_state::media_recovery_item_initial_state,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        run_state::transition_media_recovery_run,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        run_state::transition_media_recovery_item,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        inventory::upload_disposition_action,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(inventory::retirement_sources, module)?)?;
    module.add_function(wrap_pyfunction!(
        inventory::retirement_playback_matches,
        module
    )?)?;
    Ok(())
}
