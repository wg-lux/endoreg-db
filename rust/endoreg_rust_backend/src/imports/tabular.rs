use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

use pyo3::exceptions::{PyUnicodeEncodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyBool, PyDate, PyDateTime, PyDict, PyFloat, PyInt, PyString, PyTime, PyTuple};
use pyo3::PyTypeInfo;
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

use crate::errors::validation_error;

inventory::submit! {
    PyFunctionInfo {
        name: "project_tabular_row",
        parameters: &[
            parameter("row", || annotation("dict[str, object]")),
            parameter("keys", || annotation("list[str]")),
            parameter("headers", || annotation("list[bytes]")),
            parameter("columns", || annotation("list[tuple[bytes, str, str]]")),
        ],
        r#return: || annotation("tuple[dict[str, object], dict[str, object], dict[str, object]]"),
        doc: "Project canonical, recognized raw and unknown columns in their contract order.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "normalize_tabular_patient_gender",
        parameters: &[
            parameter("value", || annotation("object")),
        ],
        r#return: || annotation("str | None"),
        doc: "Normalize recognized tabular gender codes and preserve other text.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_preanonymized_tabular_payload",
        parameters: &[
            parameter("normalized_document", || annotation("dict[str, object]")),
            parameter("source_system", || annotation("str")),
            parameter("center_name", || annotation("str | None")),
            parameter("center_key", || annotation("str | None")),
        ],
        r#return: || annotation("dict[str, object]"),
        doc: "Project the ordered fields of a preanonymized tabular payload.",
        ..FUNCTION_STUB
    }
}

/// Return all best template indices in configuration order and the first one's
/// recognized header mask. Headers are deduplicated by the caller.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn rank_tabular_templates(
    py: Python<'_>,
    headers: Vec<PyBackedBytes>,
    templates: Vec<(Vec<PyBackedBytes>, Vec<PyBackedBytes>)>,
) -> (Vec<usize>, Vec<bool>) {
    py.detach(move || {
        let header_keys: HashSet<&[u8]> = headers.iter().map(AsRef::as_ref).collect();
        let mut best_score = 0;
        let mut best_indices = Vec::new();
        let mut best_mask = Vec::new();
        for (index, (required, sources)) in templates.iter().enumerate() {
            if required
                .iter()
                .any(|key| !header_keys.contains(key.as_ref()))
            {
                continue;
            }
            let sources: HashSet<&[u8]> = sources.iter().map(AsRef::as_ref).collect();
            let recognized: Vec<bool> = headers
                .iter()
                .map(|key| sources.contains(key.as_ref()))
                .collect();
            let score = recognized.iter().filter(|&&matched| matched).count();
            match score.cmp(&best_score) {
                Ordering::Less => continue,
                Ordering::Equal if !best_indices.is_empty() => best_indices.push(index),
                Ordering::Equal | Ordering::Greater => {
                    best_score = score;
                    best_indices.clear();
                    best_indices.push(index);
                    best_mask = recognized;
                }
            }
        }
        (best_indices, best_mask)
    })
}

/// Resolve one row index per configured source, with later duplicate keys
/// winning, and preserve the original order of unrecognized row indices.
fn plan_tabular_row_columns(
    headers: &[PyBackedBytes],
    source_columns: &[&[u8]],
) -> (Vec<Option<usize>>, Vec<usize>) {
    let source_keys: HashSet<&[u8]> = source_columns.iter().copied().collect();
    let mut lookup = HashMap::new();
    let mut unknown = Vec::new();
    for (index, key) in headers.iter().map(AsRef::as_ref).enumerate() {
        if source_keys.contains(key) {
            lookup.insert(key, index);
        } else {
            unknown.push(index);
        }
    }
    let matches = source_columns
        .iter()
        .map(|key| lookup.get(key).copied())
        .collect();
    (matches, unknown)
}

const TRUE_TOKENS: &[(&str, bool)] = &[
    ("1", true),
    ("true", true),
    ("yes", true),
    ("y", true),
    ("ja", true),
];
const FALSE_TOKENS: &[(&str, bool)] = &[
    ("0", false),
    ("false", false),
    ("no", false),
    ("n", false),
    ("nein", false),
];
const GENDER_ALIASES: &[(&str, &str)] = &[
    ("m", "male"),
    ("male", "male"),
    ("männlich", "male"),
    ("maennlich", "male"),
    ("w", "female"),
    ("f", "female"),
    ("female", "female"),
    ("weiblich", "female"),
    ("d", "other"),
    ("divers", "other"),
    ("other", "other"),
    ("u", "unknown"),
    ("unbekannt", "unknown"),
    ("unknown", "unknown"),
];

const DATETIME_FORMATS: &[&str] = &[
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%Y-%m-%d",
    "%d.%m.%Y",
];

enum ColumnType {
    Text,
    DateTime,
    Integer,
    Boolean,
    Unrecognized,
}

impl ColumnType {
    fn parse(value: &Bound<'_, PyAny>) -> PyResult<Self> {
        for (token, column_type) in [
            ("str", Self::Text),
            ("datetime", Self::DateTime),
            ("int", Self::Integer),
            ("bool", Self::Boolean),
        ] {
            if value.eq(token)? {
                return Ok(column_type);
            }
        }
        Ok(Self::Unrecognized)
    }
}

fn is_instance<T: PyTypeInfo>(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    value.is_instance(value.py().get_type::<T>().as_any())
}

fn normalize_scalar(value: Bound<'_, PyAny>) -> PyResult<Bound<'_, PyAny>> {
    if is_instance::<PyString>(&value)? {
        let stripped = value.call_method0("strip")?;
        if stripped.is_truthy()? {
            return Ok(stripped);
        }
        return Ok(value.py().None().into_bound(value.py()));
    }
    Ok(value)
}

fn lookup_alias<T: Copy>(key: &Bound<'_, PyAny>, aliases: &[(&str, T)]) -> PyResult<Option<T>> {
    if let Ok(text) = key.cast_exact::<PyString>() {
        return match text.to_str() {
            Ok(token) => Ok(aliases
                .iter()
                .find(|(alias, _)| *alias == token)
                .map(|(_, value)| *value)),
            Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(key.py()) => Ok(None),
            Err(error) => Err(error),
        };
    }
    // String subclasses may supply their own case-folding result. Preserve the
    // existing lookup's Python hash, equality and unhashable-input semantics.
    let lookup = PyDict::new(key.py());
    for (index, (alias, _)) in aliases.iter().enumerate() {
        lookup.set_item(alias, index)?;
    }
    match lookup.get_item(key)? {
        Some(index) => Ok(aliases
            .get(index.extract::<usize>()?)
            .map(|(_, value)| *value)),
        None => Ok(None),
    }
}

fn parse_datetime(value: Bound<'_, PyAny>) -> PyResult<Bound<'_, PyAny>> {
    let py = value.py();
    let datetime = py.get_type::<PyDateTime>();
    if value.is_instance(datetime.as_any())? {
        return Ok(value);
    }
    if is_instance::<PyDate>(&value)? {
        return datetime.call_method1("combine", (value, py.get_type::<PyTime>().getattr("min")?));
    }
    if is_instance::<PyString>(&value)? {
        let candidate = value.call_method1("replace", ("T", " "))?;
        for format in DATETIME_FORMATS {
            match datetime.call_method1("strptime", (&candidate, *format)) {
                Err(error) if error.is_instance_of::<PyValueError>(py) => continue,
                result => return result,
            }
        }
    }
    Ok(py.None().into_bound(py))
}

fn parse_integer(value: Bound<'_, PyAny>) -> PyResult<Bound<'_, PyAny>> {
    let py = value.py();
    let integer = py.get_type::<PyInt>();
    if is_instance::<PyBool>(&value)? {
        return integer.call1((value,));
    }
    if value.is_instance(integer.as_any())? {
        return Ok(value);
    }
    if is_instance::<PyFloat>(&value)? {
        return integer.call1((value,));
    }
    if is_instance::<PyString>(&value)? {
        match integer.call1((value,)) {
            Err(error) if error.is_instance_of::<PyValueError>(py) => {}
            result => return result,
        }
    }
    Ok(py.None().into_bound(py))
}

fn parse_boolean(value: Bound<'_, PyAny>) -> PyResult<Bound<'_, PyAny>> {
    let py = value.py();
    if is_instance::<PyBool>(&value)? {
        return Ok(value);
    }
    if is_instance::<PyInt>(&value)? || is_instance::<PyFloat>(&value)? {
        return Ok(PyBool::new(py, value.is_truthy()?).to_owned().into_any());
    }
    if is_instance::<PyString>(&value)? {
        let token = value.call_method0("casefold")?;
        let flag = match lookup_alias(&token, TRUE_TOKENS)? {
            Some(flag) => Some(flag),
            None => lookup_alias(&token, FALSE_TOKENS)?,
        };
        if let Some(flag) = flag {
            return Ok(PyBool::new(py, flag).to_owned().into_any());
        }
    }
    Ok(py.None().into_bound(py))
}

fn coerce_value<'py>(
    value: Bound<'py, PyAny>,
    declared_type: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let column_type = ColumnType::parse(declared_type)?;
    if matches!(column_type, ColumnType::Unrecognized) {
        return Ok(value);
    }
    let value = normalize_scalar(value)?;
    if value.is_none() {
        return Ok(value);
    }
    match column_type {
        ColumnType::Text => value.str().map(Bound::into_any),
        ColumnType::DateTime => parse_datetime(value),
        ColumnType::Integer => parse_integer(value),
        ColumnType::Boolean => parse_boolean(value),
        ColumnType::Unrecognized => Ok(value),
    }
}

type ColumnSpec<'py> = (PyBackedBytes, Bound<'py, PyAny>, Bound<'py, PyAny>);
type ProjectedRow<'py> = (Bound<'py, PyDict>, Bound<'py, PyDict>, Bound<'py, PyDict>);

/// Project canonical, recognized raw and unknown columns in their contract order.
#[pyfunction]
pub(crate) fn project_tabular_row<'py>(
    row: &Bound<'py, PyAny>,
    keys: Vec<Bound<'py, PyAny>>,
    headers: Vec<PyBackedBytes>,
    columns: Vec<ColumnSpec<'py>>,
) -> PyResult<ProjectedRow<'py>> {
    let py = row.py();
    if keys.len() != headers.len() {
        return Err(validation_error(
            "Tabular row keys and headers must have the same length",
        ));
    }
    let sources: Vec<&[u8]> = columns
        .iter()
        .map(|(source, _, _)| source.as_ref())
        .collect();
    let (matches, unknown_indices) = py.detach(|| plan_tabular_row_columns(&headers, &sources));
    let canonical = PyDict::new(py);
    let raw = PyDict::new(py);
    for ((_, target, declared_type), index) in columns.into_iter().zip(matches) {
        if let Some(index) = index {
            let key = &keys[index];
            let value = row.call_method1("get", (key,))?;
            raw.set_item(key, &value)?;
            canonical.set_item(target, coerce_value(value, &declared_type)?)?;
        }
    }
    let unknown = PyDict::new(py);
    for index in unknown_indices {
        let key = &keys[index];
        unknown.set_item(key, row.get_item(key)?)?;
    }
    Ok((canonical, raw, unknown))
}

/// Normalize recognized tabular gender codes and preserve other text.
#[pyfunction]
pub(crate) fn normalize_tabular_patient_gender(
    value: Bound<'_, PyAny>,
) -> PyResult<Option<Bound<'_, PyString>>> {
    let value = normalize_scalar(value)?;
    if value.is_none() {
        return Ok(None);
    }
    let text = value.str()?;
    let token = text.call_method0("casefold")?;
    Ok(Some(match lookup_alias(&token, GENDER_ALIASES)? {
        Some(gender) => PyString::new(value.py(), gender),
        None => text,
    }))
}

const PAYLOAD_TIMESTAMPS: &[&str] = &[
    "dokumentzeit",
    "date_erstellzeit",
    "zugangszeit",
    "diagnosezeit",
    "beginnzeit",
    "apply_date",
    "prepare_date",
    "creation_date",
];
const PAYLOAD_TEXTS: &[&str] = &["pmd_anam", "str_text", "befund", "kurbefund", "beurteilung"];

enum FieldSelection {
    NonNull,
    Truthy,
}

fn select_field<'py>(
    row: &Bound<'py, PyDict>,
    fields: &[&str],
    selection: FieldSelection,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    for field in fields {
        if let Some(value) = row.get_item(*field)? {
            let selected = match selection {
                FieldSelection::NonNull => !value.is_none(),
                FieldSelection::Truthy => value.is_truthy()?,
            };
            if selected {
                return Ok(Some(value));
            }
        }
    }
    Ok(None)
}

/// Project the ordered fields of a preanonymized tabular payload.
#[pyfunction]
pub(crate) fn project_preanonymized_tabular_payload<'py>(
    normalized_document: &Bound<'py, PyAny>,
    source_system: Bound<'py, PyAny>,
    center_name: Bound<'py, PyAny>,
    center_key: Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = normalized_document.py();
    let none = py.None().into_bound(py);
    let canonical = normalized_document.call_method1("get", ("canonical_row",))?;
    let row = if canonical.is_truthy()? {
        py.get_type::<PyDict>()
            .call1((canonical,))?
            .cast_into::<PyDict>()?
    } else {
        PyDict::new(py)
    };
    let row_value = |key| {
        row.get_item(key)
            .map(|value| value.unwrap_or_else(|| none.clone()))
    };

    let timestamp = select_field(&row, PAYLOAD_TIMESTAMPS, FieldSelection::NonNull)?;
    let text = select_field(&row, PAYLOAD_TEXTS, FieldSelection::Truthy)?;
    let external_id = match select_field(&row, &["patient_nr"], FieldSelection::Truthy)? {
        Some(value) => value,
        None => row_value("source_patient_id")?,
    };

    // Keep field evaluation and final omission separate. Python objects may have
    // custom truthiness, equality or formatting, and the payload keeps them intact.
    let mut fields = Vec::with_capacity(14);
    fields.extend([
        ("external_id", external_id.clone()),
        ("casenumber", row_value("fall_nr")?),
        ("anonymized_text", text.unwrap_or_else(|| none.clone())),
        (
            "patient_gender",
            normalize_tabular_patient_gender(row_value("geschlecht")?)?
                .map_or_else(|| none.clone(), Bound::into_any),
        ),
        ("source_system", source_system.clone()),
        (
            "source_document_type",
            normalized_document.call_method1("get", ("document_type",))?,
        ),
        (
            "original_document_id",
            match select_field(
                &row,
                &["dokumentnummer", "main_order_id"],
                FieldSelection::Truthy,
            )? {
                Some(value) => value,
                None => row_value("medication_row_id")?,
            },
        ),
        ("original_document_version", row_value("dokumentversion")?),
    ]);
    let raw = normalized_document.call_method1("get", ("raw_columns",))?;
    let raw = if raw.is_truthy()? {
        raw
    } else {
        PyDict::new(py).into_any()
    };
    fields.push(("raw_columns", raw));
    if external_id.is_truthy()? {
        fields.push(("external_id_origin", source_system));
    }
    if center_name.is_truthy()? {
        fields.push(("center_name", center_name));
    }
    if center_key.is_truthy()? {
        fields.push(("center_key", center_key));
    }
    if let Some(timestamp) = timestamp {
        if is_instance::<PyDateTime>(&timestamp)? {
            let date = timestamp.call_method0("date")?.call_method0("isoformat")?;
            let replacement = PyDict::new(py);
            replacement.set_item("microsecond", 0)?;
            let time = timestamp
                .call_method0("time")?
                .call_method("replace", (), Some(&replacement))?
                .call_method0("isoformat")?;
            fields.extend([("examination_date", date), ("examination_time", time)]);
        }
    }

    let omitted = PyTuple::new(
        py,
        [
            none,
            PyString::new(py, "").into_any(),
            PyDict::new(py).into_any(),
        ],
    )?;
    let payload = PyDict::new(py);
    for (field, value) in fields {
        if !omitted.contains(&value)? {
            payload.set_item(field, value)?;
        }
    }
    Ok(payload)
}
