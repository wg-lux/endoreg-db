use crate::errors::validation_error;
use crate::runtime::python_text::python_splitlines;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyString};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

inventory::submit! {
    PyFunctionInfo {
        name: "verify_matching_schedule",
        args: &[
            ArgInfo { name: "schedule", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "pins", r#type: || TypeInfo::builtin("dict[str, str]") },
            ArgInfo { name: "arguments", r#type: || TypeInfo::builtin("str") },
        ],
        r#return: || TypeInfo::builtin("None"),
        doc: "Verify the enrolled worker tape inventory and exact compiler arguments.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn verify_matching_schedule(
    schedule: &str,
    pins: &Bound<'_, PyDict>,
    arguments: &str,
) -> PyResult<()> {
    let mut lines = python_splitlines(schedule);
    let (Some(count), Some(inventory), Some(command)) = (lines.nth(1), lines.next(), lines.nth(2))
    else {
        return Err(validation_error("Invalid backend schedule"));
    };
    // Preserve Python's Unicode decimal and integer conversion rules.
    let py = pins.py();
    let count = PyString::new_bound(py, count);
    if !count.call_method0("isdigit")?.is_truthy()? {
        return Err(validation_error("Invalid backend schedule"));
    }
    let declared = py.get_type_bound::<PyInt>().call1((count,))?;
    let tapes = inventory
        .split(|c: char| c.is_whitespace() || c == '\u{1f}')
        .filter(|tape| !tape.is_empty());
    let actual = tapes.clone().count();
    if actual == 0 || !declared.eq(actual)? {
        return Err(validation_error("Invalid backend tape inventory"));
    }
    let mut path = String::from("Programs/Bytecode/");
    let prefix = path.len();
    for tape in tapes {
        let name = tape.split_once(':').map_or(tape, |(name, _)| name);
        path.truncate(prefix);
        path.push_str(name);
        path.push_str(".bc");
        if name.contains(['/', '\\']) || !pins.contains(path.as_str())? {
            return Err(validation_error("Unpinned backend bytecode"));
        }
    }
    if command.strip_prefix("compile.py -M -X patient_matching_resolver ") != Some(arguments) {
        return Err(validation_error(
            "Backend schedule does not match approved dimensions",
        ));
    }
    Ok(())
}
