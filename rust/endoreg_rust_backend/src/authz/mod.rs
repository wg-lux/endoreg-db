//! Native authorization policy used by the Django permission adapters.

use pyo3::prelude::*;

pub(crate) mod policy;

/// Add this domain's functions and classes to the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(policy::authz_role_satisfies, module)?)?;
    module.add_function(wrap_pyfunction!(policy::authz_select_needed_role, module)?)?;
    Ok(())
}
