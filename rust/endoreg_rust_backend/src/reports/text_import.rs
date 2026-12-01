use pyo3::exceptions::PyOverflowError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::io::{Cursor, Write};

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn is_report_source_suffix(suffix: &Bound<'_, PyString>) -> PyResult<bool> {
    let suffix = suffix.call_method0("lower")?;
    Ok(suffix.eq(".pdf")? || suffix.eq(".txt")?)
}

fn escaped_html_byte(byte: u8) -> Option<&'static [u8]> {
    match byte {
        b'&' => Some(b"&amp;"),
        b'<' => Some(b"&lt;"),
        b'>' => Some(b"&gt;"),
        b'"' => Some(b"&quot;"),
        b'\'' => Some(b"&#x27;"),
        _ => None,
    }
}

/// Build the complete UTF-8 input to the PDF renderer in one output buffer.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn prepare_report_render_html<'py>(
    py: Python<'py>,
    text: &str,
) -> PyResult<Bound<'py, PyBytes>> {
    const PREFIX: &[u8] = b"<html><body><pre style=\"white-space:pre-wrap\">";
    const SUFFIX: &[u8] = b"</pre></body></html>";
    let text = text.as_bytes();
    let length = py
        .allow_threads(|| {
            text.iter()
                .filter_map(|&byte| escaped_html_byte(byte))
                .try_fold(
                    text.len().checked_add(PREFIX.len() + SUFFIX.len())?,
                    |length, escaped| length.checked_add(escaped.len() - 1),
                )
        })
        .ok_or_else(|| PyOverflowError::new_err("Report HTML is too large to represent"))?;
    PyBytes::new_bound_with(py, length, |buffer| {
        py.allow_threads(|| {
            let mut writer = Cursor::new(buffer);
            writer.write_all(PREFIX)?;
            let mut start = 0;
            for (index, &byte) in text.iter().enumerate() {
                if let Some(escaped) = escaped_html_byte(byte) {
                    writer.write_all(&text[start..index])?;
                    writer.write_all(escaped)?;
                    start = index + 1;
                }
            }
            writer.write_all(&text[start..])?;
            writer.write_all(SUFFIX)
        })
        .map_err(crate::errors::map_io_error)
    })
}

// Windows-1252 maps every byte outside this range like ISO-8859-1.
const WINDOWS_1252_C1: [Option<char>; 32] = [
    Some('\u{20ac}'),
    None,
    Some('\u{201a}'),
    Some('\u{0192}'),
    Some('\u{201e}'),
    Some('\u{2026}'),
    Some('\u{2020}'),
    Some('\u{2021}'),
    Some('\u{02c6}'),
    Some('\u{2030}'),
    Some('\u{0160}'),
    Some('\u{2039}'),
    Some('\u{0152}'),
    None,
    Some('\u{017d}'),
    None,
    None,
    Some('\u{2018}'),
    Some('\u{2019}'),
    Some('\u{201c}'),
    Some('\u{201d}'),
    Some('\u{2022}'),
    Some('\u{2013}'),
    Some('\u{2014}'),
    Some('\u{02dc}'),
    Some('\u{2122}'),
    Some('\u{0161}'),
    Some('\u{203a}'),
    Some('\u{0153}'),
    None,
    Some('\u{017e}'),
    Some('\u{0178}'),
];

fn decode_txt(payload: &[u8]) -> String {
    let text = match std::str::from_utf8(payload) {
        Ok(text) => text.to_owned(),
        Err(_) => payload
            .iter()
            .map(|&byte| match byte {
                0x80..=0x9f => WINDOWS_1252_C1[usize::from(byte - 0x80)],
                _ => Some(char::from(byte)),
            })
            .collect::<Option<String>>()
            // A single undefined CP1252 byte selects Latin-1 for the whole document.
            .unwrap_or_else(|| payload.iter().copied().map(char::from).collect()),
    };
    if text.contains('\r') {
        text.replace("\r\n", "\n").replace('\r', "\n")
    } else {
        text
    }
}

/// Decode TXT report bytes and normalize universal newlines.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn decode_report_txt(py: Python<'_>, payload: &Bound<'_, PyBytes>) -> String {
    let bytes = payload.as_bytes();
    py.allow_threads(|| decode_txt(bytes))
}

fn report_words(text: &str) -> impl Iterator<Item = &str> {
    // CPython also includes ASCII information separators in its whitespace set.
    text.split(|character: char| character.is_whitespace() || matches!(character, '\x1c'..='\x1f'))
        .filter(|word| !word.is_empty())
}

/// Match the exact sequence of words before and after PDF rendering.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn report_text_matches_extracted(py: Python<'_>, source: &str, extracted: &str) -> bool {
    py.allow_threads(|| report_words(source).eq(report_words(extracted)))
}
