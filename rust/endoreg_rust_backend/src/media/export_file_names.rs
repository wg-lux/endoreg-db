use crate::errors::validation_error;
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

const MINIMUM_NAME_PART_LENGTH: usize = 2;

fn comparable_text(unicode: &Bound<'_, PyModule>, value: &Bound<'_, PyAny>) -> PyResult<String> {
    let normalized = unicode
        .call_method1("normalize", ("NFKD", value))?
        .downcast_into::<PyString>()?;
    // Surrogates have no alphanumeric value. Drop them after normalization so
    // they still delimit combining sequences just as they do in CPython.
    let surrogate_free;
    let text = match normalized.to_str() {
        Ok(text) => text,
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(unicode.py()) => {
            surrogate_free = normalized
                .call_method1("encode", ("utf-8", "ignore"))?
                .downcast_into::<PyBytes>()?;
            std::str::from_utf8(surrogate_free.as_bytes())
                .map_err(|_| validation_error("Invalid normalized filename text"))?
        }
        Err(error) => return Err(error),
    };
    let mut comparable = String::with_capacity(text.len());
    for character in text.chars() {
        if character.is_ascii_alphanumeric() {
            comparable.push(character);
        } else if !character.is_ascii() {
            let character_text =
                PyString::new_bound(unicode.py(), character.encode_utf8(&mut [0; 4]));
            if character_text.call_method0("isalnum")?.is_truthy()?
                && unicode
                    .call_method1("combining", (character_text,))?
                    .extract::<u8>()?
                    == 0
            {
                comparable.push(character);
            }
        }
    }
    Ok(comparable)
}

fn comparable_variants(
    unicode: &Bound<'_, PyModule>,
    german: &Bound<'_, PyDict>,
    text: &Bound<'_, PyAny>,
) -> PyResult<[String; 2]> {
    let folded = text.call_method0("casefold")?;
    let transliterated = folded.call_method1("translate", (german,))?;
    Ok([
        comparable_text(unicode, &folded)?,
        comparable_text(unicode, &transliterated)?,
    ])
}

inventory::submit! {
    PyFunctionInfo {
        name: "export_file_stem_contains_patient_name",
        args: &[
            ArgInfo { name: "stem", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "first_name", r#type: || TypeInfo::builtin("str | None") },
            ArgInfo { name: "last_name", r#type: || TypeInfo::builtin("str | None") },
        ],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Match name parts against the caller's lexical filename stem.",
        signature: None,
        module: None,
    }
}

/// Match name parts against the caller's lexical filename stem.
#[pyfunction(signature = (stem, first_name, last_name))]
pub(crate) fn export_file_stem_contains_patient_name<'py>(
    py: Python<'py>,
    stem: &Bound<'py, PyString>,
    first_name: Option<&Bound<'py, PyString>>,
    last_name: Option<&Bound<'py, PyString>>,
) -> PyResult<bool> {
    let unicode = py.import_bound("unicodedata")?;
    let german = PyDict::new_bound(py);
    for (letter, replacement) in [('ä', "ae"), ('ö', "oe"), ('ü', "ue"), ('ß', "ss")] {
        german.set_item(letter as u32, replacement)?;
    }
    let file_variants = comparable_variants(&unicode, &german, stem.as_any())?;
    let separators = PyDict::new_bound(py);
    for separator in b"-_.,'" {
        separators.set_item(*separator, " ")?;
    }
    for name in [first_name, last_name].into_iter().flatten() {
        let parts = name
            .call_method1("translate", (&separators,))?
            .call_method0("split")?
            .downcast_into::<PyList>()?;
        for part in parts.iter() {
            for variant in comparable_variants(&unicode, &german, &part)? {
                if variant.chars().take(MINIMUM_NAME_PART_LENGTH).count()
                    == MINIMUM_NAME_PART_LENGTH
                    && file_variants.iter().any(|file| file.contains(&variant))
                {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

/// Remove unsafe characters and extensions from the caller's lexical basename.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn sanitize_export_video_file_stem<'py>(
    base_name: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyString>> {
    let encoded = base_name
        .call_method1("encode", ("utf-8", "surrogatepass"))?
        .downcast_into::<PyBytes>()?;
    let bytes = encoded.as_bytes();
    let stem_len = bytes
        .iter()
        .rposition(|&byte| byte == b'.')
        .unwrap_or(bytes.len());
    let safe: Vec<u8> = bytes[..stem_len]
        .iter()
        .map(|&byte| match byte {
            0..=31 | 127 | b'/' | b'\\' | b':' | b'*' | b'?' | b'"' | b'<' | b'>' | b'|' => b'_',
            _ => byte,
        })
        .collect();
    let stem = PyBytes::new_bound(base_name.py(), &safe)
        .call_method1("decode", ("utf-8", "surrogatepass"))?
        .call_method0("strip")?
        .call_method1("lstrip", (".",))?
        .downcast_into::<PyString>()?;
    if stem.is_empty()? {
        return Err(validation_error("Original file name has no usable stem"));
    }
    Ok(stem)
}
