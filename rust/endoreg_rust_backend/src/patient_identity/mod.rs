//! Patient matching worker schedule verification and output parsing; mirrors endoreg_db/services/patient_identity.

use pyo3::prelude::*;
pub(crate) mod session;

pub(crate) mod matching_output;
mod matching_schedule;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        session::validate_matching_session,
        module
    )?)?;

    module.add_function(wrap_pyfunction!(
        matching_output::matching_worker_output_limit,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        matching_output::parse_matching_worker_output,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        matching_schedule::verify_matching_schedule,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        matching_output::admit_matching_worker,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        matching_output::matching_completion,
        module
    )?)?;
    Ok(())
}
