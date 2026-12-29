use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::collections::HashSet;

use pyo3::exceptions::{PyRecursionError, PyUnicodeEncodeError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyIterator, PyList, PySet, PyString, PyTuple, PyType};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

use crate::errors::validation_error;

const IDENTITY_FIELD_MARKERS: &[&str] = &[
    "patienthash",
    "examinationhash",
    "casehash",
    "examinerhash",
    "identityfingerprint",
    "patientpseudonym",
    "casepseudonym",
];
const FIELD_SUFFIXES: &[&str] = &["", "s", "es", "display"];

fn is_separator(byte: u8) -> bool {
    matches!(byte, b'_' | b'-' | b' ')
}

fn blocked_normalized_field(field: &[u8]) -> bool {
    field == b"hash"
        || FIELD_SUFFIXES.iter().any(|suffix| {
            field.strip_suffix(suffix.as_bytes()).is_some_and(|stem| {
                IDENTITY_FIELD_MARKERS
                    .iter()
                    .any(|marker| stem.ends_with(marker.as_bytes()))
            })
        })
}

// Python's isinstance check also accepts objects exposing a str __class__.
inventory::submit! {
    PyFunctionInfo {
        name: "identity_field_is_blocked",
        parameters: &[
            parameter("field", || annotation("str")),
        ],
        r#return: bool::type_output,
        doc: "Classify a field name using the source-node identity disclosure policy.",
        ..FUNCTION_STUB
    }
}

/// Classify a field name using the source-node identity disclosure policy.
#[pyfunction]
pub(crate) fn identity_field_is_blocked(field: &Bound<'_, PyAny>) -> PyResult<bool> {
    if field.is_exact_instance_of::<PyString>() {
        match field.cast::<PyString>()?.to_str() {
            Ok(value) if value.is_ascii() => {
                let normalized: Vec<u8> = value
                    .bytes()
                    .filter(|&byte| !is_separator(byte))
                    .map(|byte| byte.to_ascii_lowercase())
                    .collect();
                return Ok(blocked_normalized_field(&normalized));
            }
            Ok(_) => (),
            Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(field.py()) => (),
            Err(error) => return Err(error),
        }
    }

    // Use the running CPython Unicode tables and preserve str subclass methods.
    let normalized = field
        .call_method1("replace", ("_", ""))?
        .call_method1("replace", ("-", ""))?
        .call_method1("replace", (" ", ""))?
        .call_method0("casefold")?;
    if normalized.is_exact_instance_of::<PyString>() {
        let encoded = normalized.call_method1("encode", ("utf-8", "surrogatepass"))?;
        return Ok(blocked_normalized_field(
            encoded.cast::<PyBytes>()?.as_bytes(),
        ));
    }

    // An overridden casefold can return an object with its own comparison methods.
    if normalized.eq("hash")? {
        return Ok(true);
    }
    for suffix in FIELD_SUFFIXES {
        for marker in IDENTITY_FIELD_MARKERS {
            if normalized
                .call_method1("endswith", (format!("{marker}{suffix}"),))?
                .is_truthy()?
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

fn is_blocked_identity_string(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    let string_type = value.py().get_type::<PyString>();
    Ok(value.is_instance(string_type.as_any())? && identity_field_is_blocked(value)?)
}

inventory::submit! {
    PyFunctionInfo {
        name: "identity_fields_are_blocked",
        parameters: &[
            parameter("fields", || annotation("typing.Iterable[object]")),
        ],
        r#return: || annotation("bool"),
        doc: "Check an iterable of field names in its original order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn identity_fields_are_blocked(fields: &Bound<'_, PyAny>) -> PyResult<bool> {
    for field in fields.try_iter()? {
        if is_blocked_identity_string(&field?)? {
            return Ok(true);
        }
    }
    Ok(false)
}

enum PayloadStep<'py> {
    Blocked,
    Leaf,
    Children(Bound<'py, PyIterator>),
}

fn inspect_payload_value<'py>(
    value: &Bound<'py, PyAny>,
    mapping_type: &Bound<'_, PyType>,
) -> PyResult<PayloadStep<'py>> {
    if value.is_exact_instance_of::<PyDict>() || value.is_instance(mapping_type.as_any())? {
        if identity_fields_are_blocked(value)? {
            return Ok(PayloadStep::Blocked);
        }
        // Check every key before calling values(), including for custom mappings.
        return Ok(PayloadStep::Children(
            value.call_method0("values")?.try_iter()?,
        ));
    }

    let py = value.py();
    if value.is_instance(py.get_type::<PyString>().as_any())? {
        return Ok(if is_blocked_identity_string(value)? {
            PayloadStep::Blocked
        } else {
            PayloadStep::Leaf
        });
    }
    if value.is_instance(py.get_type::<PyList>().as_any())?
        || value.is_instance(py.get_type::<PyTuple>().as_any())?
    {
        return Ok(PayloadStep::Children(value.try_iter()?));
    }
    Ok(PayloadStep::Leaf)
}

inventory::submit! {
    PyFunctionInfo {
        name: "identity_payload_is_blocked",
        parameters: &[
            parameter("payload", || annotation("object")),
            parameter("mapping_type", || annotation("type[object]")),
            parameter("max_depth", || annotation("int")),
        ],
        r#return: bool::type_output,
        doc: "Check a payload with a bounded stack and preserve provider iteration order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn identity_payload_is_blocked<'py>(
    payload: &Bound<'py, PyAny>,
    mapping_type: &Bound<'py, PyType>,
    max_depth: usize,
) -> PyResult<bool> {
    // Keep owners alive because an arbitrary values() iterator need not keep
    // the mapping alive. Remove addresses on unwind so aliases are allowed.
    let mut ancestors = HashSet::new();
    let mut stack: Vec<(Bound<'py, PyAny>, Bound<'py, PyIterator>)> = Vec::new();
    let mut next = Some(payload.clone());
    while let Some(value) = next.take() {
        if stack.len() >= max_depth || ancestors.contains(&value.as_ptr()) {
            return Err(PyRecursionError::new_err(
                "maximum recursion depth exceeded",
            ));
        }
        match inspect_payload_value(&value, mapping_type)? {
            PayloadStep::Blocked => return Ok(true),
            PayloadStep::Leaf => (),
            PayloadStep::Children(children) => {
                ancestors.insert(value.as_ptr());
                stack.push((value, children));
            }
        }
        while let Some((container, children)) = stack.last_mut() {
            if let Some(child) = children.next().transpose()? {
                next = Some(child);
                break;
            }
            ancestors.remove(&container.as_ptr());
            stack.pop();
        }
    }
    Ok(false)
}

enum TransferFieldRule {
    AllowOnly(&'static [&'static str]),
    Deny(&'static [&'static str]),
}

fn validate_transfer_row_fields(
    row: &Bound<'_, PyAny>,
    rule: TransferFieldRule,
    prefix: &str,
) -> PyResult<()> {
    let py = row.py();
    // Keep Python set, sort, and join semantics for dict and string subclasses
    // and keys containing unpaired Unicode surrogates.
    let keys = py.get_type::<PySet>().call1((row,))?;
    let forbidden = match rule {
        TransferFieldRule::AllowOnly(fields) => {
            keys.call_method1("difference", (PySet::new(py, fields)?,))?
        }
        TransferFieldRule::Deny(fields) => {
            keys.call_method1("intersection", (PySet::new(py, fields)?,))?
        }
    };
    if forbidden.is_truthy()? {
        let ordered = py
            .import("builtins")?
            .getattr("sorted")?
            .call1((forbidden,))?;
        let names = PyString::new(py, ", ").call_method1("join", (ordered,))?;
        let message = PyString::new(py, prefix).call_method1("__add__", (names,))?;
        return Err(validation_error(message.unbind()));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_hub_transfer_resource_fields",
        parameters: &[
            parameter("resource_rows", || annotation("typing.Mapping[str, object]")),
        ],
        r#return: <()>::type_output,
        doc: "Validate the privacy field rules for decoded hub transfer resource rows.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn validate_hub_transfer_resource_fields(
    resource_rows: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let py = resource_rows.py();
    let dict_type = py.get_type::<PyDict>();
    let sensitive_meta = resource_rows.call_method1("get", ("sensitive_meta",))?;
    if sensitive_meta.is_instance(dict_type.as_any())? {
        validate_transfer_row_fields(
            &sensitive_meta,
            TransferFieldRule::AllowOnly(&["patient_uuid", "examination_uuid"]),
            "Direct identity fields are prohibited in hub transfers: ",
        )?;
    }
    let raw_pdf = resource_rows.call_method1("get", ("raw_pdf_file",))?;
    if raw_pdf.is_instance(dict_type.as_any())? && raw_pdf.contains("text")? {
        return Err(validation_error(
            "Raw report text is prohibited in hub transfers; only validated anonymized_text is accepted.",
        ));
    }
    let video = resource_rows.call_method1("get", ("video_file",))?;
    if video.is_instance(dict_type.as_any())? {
        validate_transfer_row_fields(
            &video,
            TransferFieldRule::Deny(&["original_file_name", "meta"]),
            "Unsafe video metadata fields are prohibited in hub transfers: ",
        )?;
    }
    let reports = resource_rows.call_method1("get", ("reports",))?;
    if reports.is_none() {
        return Ok(());
    }
    if !reports.is_instance(py.get_type::<PyList>().as_any())? {
        return Err(validation_error(
            "resource_rows.reports must be a JSON list",
        ));
    }
    let mut report_rows = Vec::new();
    for (index, row) in reports.try_iter()?.enumerate() {
        let row = row?;
        if !row.is_instance(dict_type.as_any())? {
            return Err(validation_error(format!(
                "resource_rows.reports[{index}] must be a JSON object"
            )));
        }
        report_rows.push(row);
    }
    for row in report_rows {
        validate_transfer_row_fields(
            &row,
            TransferFieldRule::Deny(&[
                "title",
                "editor_payload",
                "patient_context_snapshot",
                "history_context_snapshot",
                "rendered_text",
                "created_by",
                "updated_by",
                "finalized_by",
            ]),
            "Unsafe structured report fields are prohibited in hub transfers: ",
        )?;
    }
    Ok(())
}

fn starts_with_ascii_casefolded(data: &[u8], token: &[u8]) -> bool {
    data.get(..token.len())
        .is_some_and(|prefix| prefix.eq_ignore_ascii_case(token))
}

fn after_subject<'a>(data: &'a [u8], subject: &[u8]) -> Option<&'a [u8]> {
    if !starts_with_ascii_casefolded(data, subject) {
        return None;
    }
    let tail = &data[subject.len()..];
    if tail.first().is_some_and(|&byte| is_separator(byte)) {
        Some(&tail[1..])
    } else {
        Some(tail)
    }
}

fn contains_blocked_markup(content: &[u8]) -> bool {
    let identity_suffix = |tail: &[u8]| {
        starts_with_ascii_casefolded(tail, b"hash")
            || starts_with_ascii_casefolded(tail, b"pseudonym")
    };
    content.iter().enumerate().any(|(index, byte)| {
        let tail = &content[index..];
        match byte.to_ascii_lowercase() {
            b'p' => after_subject(tail, b"patient").is_some_and(identity_suffix),
            b'e' => after_subject(tail, b"examination")
                .or_else(|| after_subject(tail, b"examiner"))
                .is_some_and(identity_suffix),
            b'c' => after_subject(tail, b"case").is_some_and(identity_suffix),
            b'i' => after_subject(tail, b"identity")
                .is_some_and(|rest| starts_with_ascii_casefolded(rest, b"fingerprint")),
            _ => false,
        }
    })
}

/// Scan already buffered markup using ASCII case-insensitive identity tokens.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn contains_identity_markup(py: Python<'_>, content: &Bound<'_, PyBytes>) -> bool {
    let content = content.as_bytes();
    py.detach(|| contains_blocked_markup(content))
}

fn normalized_words<'py>(value: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    let words = value.call_method0("casefold")?.call_method0("split")?;
    Ok(PyString::new(value.py(), " ")
        .call_method1("join", (words,))?
        .cast_into::<PyString>()?)
}

fn is_word_character(text: &Bound<'_, PyString>, index: usize) -> PyResult<bool> {
    let character = text.get_item(index)?;
    Ok(character.eq("_")? || character.call_method0("isalnum")?.is_truthy()?)
}

fn contains_normalized_identifier(
    corpus: &Bound<'_, PyString>,
    corpus_length: usize,
    needle: &Bound<'_, PyString>,
) -> PyResult<bool> {
    let needle_length = needle.len()?;
    if needle_length == 0 {
        return Ok(false);
    }
    let has_word_boundaries = needle
        .call_method1("replace", (" ", ""))?
        .call_method0("isalnum")?
        .is_truthy()?;
    if !has_word_boundaries {
        return corpus.contains(needle);
    }

    // Let CPython search Unicode code points, including surrogate strings.
    // Advance one code point after each rejected hit to retain overlaps.
    let mut offset = 0;
    loop {
        let found = corpus
            .call_method1("find", (needle, offset))?
            .extract::<isize>()?;
        let Ok(start) = usize::try_from(found) else {
            return Ok(false);
        };
        let end = start + needle_length;
        if (start == 0 || !is_word_character(corpus, start - 1)?)
            && (end == corpus_length || !is_word_character(corpus, end)?)
        {
            return Ok(true);
        }
        offset = start + 1;
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "matched_residual_identifier_fields",
        parameters: &[
            parameter("corpus", || annotation("str")),
            parameter("identifier_fields", || annotation("list[tuple[str, list[str]]]")),
        ],
        r#return: || annotation("set[str]"),
        doc: "Return field names with a residual identifier in reviewed media text.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn matched_residual_identifier_fields<'py>(
    corpus: &Bound<'py, PyString>,
    identifier_fields: Vec<(Bound<'py, PyString>, Vec<Bound<'py, PyString>>)>,
) -> PyResult<Bound<'py, PySet>> {
    let matched = PySet::empty(corpus.py())?;
    if !corpus.is_truthy()? {
        return Ok(matched);
    }
    let corpus = normalized_words(corpus)?;
    let corpus_length = corpus.len()?;
    for (field, values) in identifier_fields {
        for value in values {
            if contains_normalized_identifier(&corpus, corpus_length, &normalized_words(&value)?)? {
                matched.add(&field)?;
                break;
            }
        }
    }
    Ok(matched)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn residual_identifiers_preserve_unicode_word_boundaries_and_overlaps() {
        Python::initialize();
        Python::attach(|py| {
            let corpus = PyString::new(
                py,
                "xalpha alpha alpha X\t Straße 007 ¹42 _Bob Bob_ éEva Evaé X#4Y 😀Ada😀",
            );
            let fields = [
                ("overlap", "alpha alpha"),
                ("casefold", "x Straße"),
                ("numeric_word_boundary", "42"),
                ("leading_zeros", "007"),
                ("punctuation", "#4"),
                ("unicode_word_boundary", "Eva"),
                ("emoji_delimiter", "Ada"),
                ("underscore_word_boundary", "Bob"),
                ("blank", "  \t "),
            ]
            .into_iter()
            .map(|(field, value)| (PyString::new(py, field), vec![PyString::new(py, value)]))
            .collect();
            let matched = matched_residual_identifier_fields(&corpus, fields).unwrap();
            assert!(matched
                .eq(PySet::new(
                    py,
                    [
                        "overlap",
                        "casefold",
                        "leading_zeros",
                        "punctuation",
                        "emoji_delimiter"
                    ],
                )
                .unwrap())
                .unwrap());
        });
    }
}
