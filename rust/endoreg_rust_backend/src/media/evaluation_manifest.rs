use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::collections::HashSet;

use pyo3::exceptions::{PyRecursionError, PyUnicodeEncodeError, PyValueError};
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyFloat, PyInt, PyIterator, PyString, PyTuple, PyType,
};
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

/// Return the normalized label and whether the manifest can publish it directly.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn evaluation_manifest_public_label<'py>(
    value: &Bound<'py, PyString>,
) -> PyResult<(Bound<'py, PyString>, bool)> {
    let stripped = value.call_method0("strip")?.cast_into::<PyString>()?;
    let public = match stripped.to_str() {
        Ok(text) => {
            (1..=128).contains(&text.len())
                && text.bytes().all(|byte| {
                    byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b':' | b'-')
                })
        }
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(value.py()) => false,
        Err(error) => return Err(error),
    };
    Ok((stripped, public))
}

enum MetricType {
    Integer,
    Float,
}

fn nonnegative_metric<'py>(
    value: &Bound<'py, PyAny>,
    output: MetricType,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = value.py();
    if value.is_none() || value.is_instance(&py.get_type::<PyBool>())? {
        return Ok(None);
    }

    let integers = py.get_type::<PyInt>();
    let floats = py.get_type::<PyFloat>();
    let is_integer = value.is_instance(&integers)?;
    let metric = if is_integer && matches!(output, MetricType::Integer) {
        value.clone()
    } else {
        let is_numeric = is_integer || value.is_instance(&floats)?;
        if !is_numeric && !value.is_instance(&py.get_type::<PyString>())? {
            return Ok(None);
        }
        let converter = match output {
            MetricType::Integer => integers,
            MetricType::Float => floats,
        };
        match converter.call1((value,)) {
            Ok(metric) => metric,
            Err(error) if !is_numeric && error.is_instance_of::<PyValueError>(py) => {
                return Ok(None)
            }
            Err(error) => return Err(error),
        }
    };
    Ok(metric.ge(0)?.then_some(metric))
}

inventory::submit! {
    PyFunctionInfo {
        name: "evaluation_manifest_nonnegative_integer",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: Option::<i64>::type_output,
        doc: "Admit a nonnegative integer media metric with CPython coercion semantics.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn evaluation_manifest_nonnegative_integer<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    nonnegative_metric(value, MetricType::Integer)
}

inventory::submit! {
    PyFunctionInfo {
        name: "evaluation_manifest_nonnegative_float",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: Option::<f64>::type_output,
        doc: "Admit a nonnegative floating-point media metric with CPython coercion semantics.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn evaluation_manifest_nonnegative_float<'py>(
    value: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    nonnegative_metric(value, MetricType::Float)
}

enum PathPart<'py> {
    Key(Bound<'py, PyString>),
    Index(usize),
}

impl PathPart<'_> {
    fn into_object(self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        match self {
            Self::Key(key) => Ok(key.into_any().unbind()),
            Self::Index(index) => index.into_py_any(py),
        }
    }
}

type Child<'py> = (PathPart<'py>, Bound<'py, PyAny>);

enum Children<'py> {
    Mapping(Bound<'py, PyIterator>),
    Sequence {
        items: Bound<'py, PyIterator>,
        next_index: usize,
    },
}

impl<'py> Children<'py> {
    fn next_child(&mut self, format_key: &Bound<'py, PyAny>) -> PyResult<Option<Child<'py>>> {
        match self {
            Self::Mapping(items) => {
                let Some(entry) = items.next().transpose()? else {
                    return Ok(None);
                };
                let (key, child) = unpack_mapping_item(&entry)?;
                // Format at the original call boundary and retain each segment
                // independently, including keys with lone surrogates.
                let key = format_key.call1((key,))?.cast_into::<PyString>()?;
                Ok(Some((PathPart::Key(key), child)))
            }
            Self::Sequence { items, next_index } => {
                let Some(child) = items.next().transpose()? else {
                    return Ok(None);
                };
                let index = *next_index;
                *next_index += 1;
                Ok(Some((PathPart::Index(index), child)))
            }
        }
    }
}

fn unpack_mapping_item<'py>(
    entry: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
    if let Ok(pair) = entry.cast_exact::<PyTuple>() {
        if pair.len() == 2 {
            return Ok((pair.get_item(0)?, pair.get_item(1)?));
        }
    }

    let mut pair = entry.try_iter()?;
    let key = pair
        .next()
        .transpose()?
        .ok_or_else(|| PyValueError::new_err("not enough values to unpack (expected 2, got 0)"))?;
    let child = pair
        .next()
        .transpose()?
        .ok_or_else(|| PyValueError::new_err("not enough values to unpack (expected 2, got 1)"))?;
    if pair.next().transpose()?.is_some() {
        return Err(PyValueError::new_err(
            "too many values to unpack (expected 2)",
        ));
    }
    Ok((key, child))
}

struct ManifestFrame<'py> {
    owner: Bound<'py, PyAny>,
    children: Children<'py>,
    path_depth: usize,
}

fn manifest_children<'py>(
    node: &Bound<'py, PyAny>,
    container_types: (&Bound<'py, PyType>, &Bound<'py, PyType>),
) -> PyResult<Option<Children<'py>>> {
    let (mapping_type, sequence_type) = container_types;
    if node.is_instance(mapping_type)? {
        return Ok(Some(Children::Mapping(
            node.call_method0("items")?.try_iter()?,
        )));
    }
    let py = node.py();
    if node.is_instance(sequence_type)?
        && !node.is_instance(&py.get_type::<PyString>())?
        && !node.is_instance(&py.get_type::<PyBytes>())?
        && !node.is_instance(&py.get_type::<PyByteArray>())?
    {
        return Ok(Some(Children::Sequence {
            items: node.try_iter()?,
            next_index: 0,
        }));
    }
    Ok(None)
}

inventory::submit! {
    PyFunctionInfo {
        name: "evaluation_manifest_unsafe_path",
        parameters: &[
            parameter("value", || annotation("object")),
            parameter("mapping_type", || annotation("type[object]")),
            parameter("sequence_type", || annotation("type[object]")),
            parameter("path_search", || annotation("typing.Callable[[str], object]")),
            parameter("name_search", || annotation("typing.Callable[[str], object]")),
            parameter("max_depth", || annotation("int")),
        ],
        r#return: || annotation("list[str | int] | None"),
        doc: "Find the first unsafe string while preserving manifest provider order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn evaluation_manifest_unsafe_path<'py>(
    value: &Bound<'py, PyAny>,
    mapping_type: &Bound<'py, PyType>,
    sequence_type: &Bound<'py, PyType>,
    path_search: &Bound<'py, PyAny>,
    name_search: &Bound<'py, PyAny>,
    max_depth: usize,
) -> PyResult<Option<Vec<Py<PyAny>>>> {
    let py = value.py();
    let format_key = py.import("builtins")?.getattr("format")?;
    let string_type = py.get_type::<PyString>();
    let mut ancestors = HashSet::new();
    let mut stack: Vec<ManifestFrame<'py>> = Vec::new();
    let mut path = Vec::new();
    let mut next = Some(value.clone());
    while let Some(node) = next.take() {
        if stack.len() >= max_depth || ancestors.contains(&node.as_ptr()) {
            return Err(PyRecursionError::new_err(
                "maximum recursion depth exceeded",
            ));
        }
        if let Some(children) = manifest_children(&node, (mapping_type, sequence_type))? {
            ancestors.insert(node.as_ptr());
            stack.push(ManifestFrame {
                owner: node,
                children,
                path_depth: path.len(),
            });
        } else if node.is_instance(&string_type)?
            && (path_search.call1((&node,))?.is_truthy()?
                || !name_search.call1((&node,))?.is_none())
        {
            return path
                .into_iter()
                .map(|part: PathPart<'_>| part.into_object(py))
                .collect::<PyResult<_>>()
                .map(Some);
        }
        while let Some(frame) = stack.last_mut() {
            path.truncate(frame.path_depth);
            if let Some((part, child)) = frame.children.next_child(&format_key)? {
                path.push(part);
                next = Some(child);
                break;
            }
            ancestors.remove(&frame.owner.as_ptr());
            stack.pop();
        }
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pyo3::exceptions::PyOverflowError;

    #[test]
    fn public_labels_require_only_bounded_ascii() {
        Python::initialize();
        Python::attach(|py| {
            for (raw, stripped, expected) in [
                (
                    "\u{1c}\u{2003}scope-A_5.1:local\t",
                    "scope-A_5.1:local",
                    true,
                ),
                (" ", "", false),
                ("gerät", "gerät", false),
                ("scope/name", "scope/name", false),
                ("scope\nname", "scope\nname", false),
            ] {
                let (label, public) =
                    evaluation_manifest_public_label(&PyString::new(py, raw)).unwrap();
                assert_eq!(label.to_str().unwrap(), stripped);
                assert_eq!(public, expected);
            }
            for (length, expected) in [(128, true), (129, false)] {
                let value = PyString::new(py, &"a".repeat(length));
                assert_eq!(
                    evaluation_manifest_public_label(&value).unwrap().1,
                    expected
                );
            }
        });
    }

    #[test]
    fn metrics_keep_python_precision_and_conversion_errors() {
        Python::initialize();
        Python::attach(|py| {
            let large = PyString::new(py, "١٢_٣٤٥٦٧٨٩٠١٢٣٤٥٦٧٨٩٠١٢٣٤٥٦٧٨٩٠");
            let normalized = evaluation_manifest_nonnegative_integer(large.as_any())
                .unwrap()
                .unwrap();
            assert_eq!(
                normalized.str().unwrap().to_str().unwrap(),
                "123456789012345678901234567890"
            );

            let negative_fraction = PyFloat::new(py, -0.5);
            assert_eq!(
                evaluation_manifest_nonnegative_integer(negative_fraction.as_any())
                    .unwrap()
                    .unwrap()
                    .extract::<i64>()
                    .unwrap(),
                0
            );
            assert!(
                evaluation_manifest_nonnegative_float(negative_fraction.as_any())
                    .unwrap()
                    .is_none()
            );
            assert!(
                evaluation_manifest_nonnegative_integer(PyBool::new(py, true).as_any())
                    .unwrap()
                    .is_none()
            );
            assert!(
                evaluation_manifest_nonnegative_float(PyString::new(py, "bad").as_any())
                    .unwrap()
                    .is_none()
            );
            assert!(evaluation_manifest_nonnegative_integer(
                PyFloat::new(py, f64::INFINITY).as_any()
            )
            .unwrap_err()
            .is_instance_of::<PyOverflowError>(py));
        });
    }
}
