use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::collections::HashSet;

use pyo3::exceptions::PyRecursionError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyIterator, PyList};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

enum Inspection {
    NotObject,
    NonFinite,
    RequiredNotBoolean,
    Definition,
    Runtime,
}

impl Inspection {
    fn token(self) -> &'static str {
        match self {
            Self::NotObject => "not_object",
            Self::NonFinite => "non_finite",
            Self::RequiredNotBoolean => "required_not_boolean",
            Self::Definition => "definition",
            Self::Runtime => "runtime",
        }
    }
}

fn inspect_values(root: &Bound<'_, PyAny>) -> PyResult<Option<Inspection>> {
    let depth_limit: usize = root
        .py()
        .import("sys")?
        .call_method0("getrecursionlimit")?
        .extract()?;
    let mut ancestors = HashSet::from([root.as_ptr()]);
    let mut stack: Vec<(Bound<'_, PyAny>, Bound<'_, PyIterator>)> =
        vec![(root.clone(), root.try_iter()?)];
    while let Some((container, iterator)) = stack.last_mut() {
        let Some(item) = iterator.next().transpose()? else {
            ancestors.remove(&container.as_ptr());
            stack.pop();
            continue;
        };
        let value = if container.is_instance_of::<PyDict>() {
            let value = container.get_item(&item)?;
            if item.eq("required")? && !value.is_instance_of::<PyBool>() {
                return Ok(Some(Inspection::RequiredNotBoolean));
            }
            value
        } else {
            item
        };
        if let Ok(number) = value.cast::<PyFloat>() {
            if !number.value().is_finite() {
                return Ok(Some(Inspection::NonFinite));
            }
        } else if value.is_instance_of::<PyDict>() || value.is_instance_of::<PyList>() {
            // Match the recursive validator's failure class while keeping the
            // traversal on the heap for deeply nested Python inputs.
            if stack.len() >= depth_limit || !ancestors.insert(value.as_ptr()) {
                return Err(PyRecursionError::new_err(
                    "maximum recursion depth exceeded",
                ));
            }
            let iterator = value.try_iter()?;
            stack.push((value, iterator));
        }
    }
    Ok(None)
}

inventory::submit! {
    PyFunctionInfo {
        name: "inspect_classification_choice",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: || annotation("typing.Literal['not_object', 'non_finite', 'required_not_boolean', 'definition', 'runtime']"),
        doc: "Classify definition and runtime contracts or identify the first invalid classification choice.",
        ..FUNCTION_STUB
    }
}

/// Check shape before selecting the definition or runtime contract.
#[pyfunction]
pub(crate) fn inspect_classification_choice(value: &Bound<'_, PyAny>) -> PyResult<&'static str> {
    if !value.is_instance_of::<PyDict>() {
        return Ok(Inspection::NotObject.token());
    }
    if let Some(rejection) = inspect_values(value)? {
        return Ok(rejection.token());
    }
    for item in value.call_method0("values")?.try_iter()? {
        let item = item?;
        if item.is_instance_of::<PyDict>() && item.contains("value")? {
            return Ok(Inspection::Runtime.token());
        }
    }
    Ok(Inspection::Definition.token())
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_classification_choice",
        parameters: &[
            parameter("definitions", || annotation("dict[str, dict[str, object]]")),
            parameter("numerical", || annotation("bool")),
        ],
        r#return: || annotation("dict[str, dict[str, object]]"),
        doc: "Project canonical classification definitions into their patient finding payload shape.",
        ..FUNCTION_STUB
    }
}

/// Keep canonical definition order and let the runtime contract fill defaults.
#[pyfunction]
pub(crate) fn project_classification_choice<'py>(
    definitions: &Bound<'py, PyDict>,
    numerical: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let py = definitions.py();
    let payload = PyDict::new(py);
    for (name, definition) in definitions.iter() {
        let projected = PyDict::new(py);
        if numerical {
            for key in ["min", "max", "distribution", "mean", "std"] {
                let value = definition.call_method1("get", (key,))?;
                if !value.is_none() {
                    projected.set_item(key, value)?;
                }
            }
        } else {
            projected.set_item(
                "required",
                definition.call_method1("get", ("required", false))?,
            )?;
            projected.set_item("choices", definition.get_item("choices")?)?;
        }
        projected.set_item("value", definition.call_method1("get", ("default",))?)?;
        payload.set_item(name, projected)?;
    }
    Ok(payload)
}
