//! Electrosurgical input validation; mirrors endoreg_db/services/electrical.

use pyo3::prelude::*;

pub(crate) mod excel_clock;
pub(crate) mod import_validation;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        excel_clock::resolve_activation_excel_timestamp,
        module
    )?)?;

    module.add_class::<import_validation::ActivationWorksheetRow>()?;
    module.add_function(wrap_pyfunction!(
        import_validation::activation_workbook_worksheet,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        import_validation::electrical_ticks_fit_storage,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        import_validation::electrical_measurement_clock_error,
        module
    )?)?;
    Ok(())
}
