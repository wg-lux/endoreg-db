//! Native clinical laboratory rules consumed by the laboratory models.

use pyo3::prelude::*;

pub(crate) mod normal_range;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(
        normal_range::resolve_lab_normal_range,
        module
    )?)?;
    Ok(())
}
