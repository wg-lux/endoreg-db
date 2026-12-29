use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "startup_reconciliation_allowed",
        parameters: &[
            parameter("executable_name", || annotation("str")),
            parameter("command", || annotation("str | None")),
            parameter("pytest_active", || annotation("bool")),
        ],
        r#return: || annotation("bool"),
        doc: "Select only server entrypoints for startup reconciliation.",
        ..FUNCTION_STUB
    }
}

/// Select only server entrypoints for startup reconciliation.
#[pyfunction(signature = (executable_name, command, pytest_active))]
pub(crate) fn startup_reconciliation_allowed(
    executable_name: &Bound<'_, PyString>,
    command: Option<&Bound<'_, PyString>>,
    pytest_active: bool,
) -> PyResult<bool> {
    if pytest_active
        || executable_name.contains("pytest")?
        || executable_name.as_any().eq("py.test")?
    {
        return Ok(false);
    }

    if let Some(command) = command {
        for runtime_command in ["runserver", "run_gunicorn", "gunicorn", "uvicorn", "daphne"] {
            if command.as_any().eq(runtime_command)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
