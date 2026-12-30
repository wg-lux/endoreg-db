use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

fn fallback_text_block<'py>(
    py: Python<'py>,
    section: &str,
    text: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let variables = PyDict::new(py);
    variables.set_item("text", text)?;
    let sentence = PyDict::new(py);
    sentence.set_item("template", "{text}")?;
    sentence.set_item("enabled", true)?;
    sentence.set_item("variables", variables)?;
    let block = PyDict::new(py);
    block.set_item("type", "sentence_group")?;
    block.set_item("section_title", section)?;
    block.set_item("variables", PyDict::new(py))?;
    block.set_item("sentences", PyList::new(py, [sentence])?)?;
    Ok(block)
}

inventory::submit! {
    PyFunctionInfo {
        name: "assemble_report_pdf_payload",
        parameters: &[
            parameter("language", || annotation("str")),
            parameter("report_text", || annotation("tuple[str, str, str | None]")),
            parameter("header", || annotation("dict[str, object]")),
            parameter("assets_root", || annotation("str | None")),
            parameter("section_blocks", || annotation("list[dict[str, object]] | None")),
            parameter("frames", || annotation("tuple[list[str] | None, list[str] | None]")),
        ],
        r#return: || annotation("dict[str, object]"),
        doc: "Assemble the renderer's ordered Python payload from report values and supplied blocks.",
        ..FUNCTION_STUB
    }
}

/// Assemble the renderer's ordered Python payload from report values and supplied blocks.
#[pyfunction]
pub(crate) fn assemble_report_pdf_payload<'py>(
    py: Python<'py>,
    language: &Bound<'py, PyAny>,
    report_text: (Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyAny>),
    header: &Bound<'py, PyDict>,
    assets_root: &Bound<'py, PyAny>,
    section_blocks: &Bound<'py, PyAny>,
    frames: (Bound<'py, PyAny>, Bound<'py, PyAny>),
) -> PyResult<Bound<'py, PyDict>> {
    let (title, template_name, rendered_text) = report_text;
    let (image_paths, captions) = frames;
    let (fallback_title, section, fallback_text, grid_title, caption_prefix) =
        if language.eq("de")? {
            (
                "{} Befundbericht",
                "Befund",
                "Kein Befundtext verfügbar.",
                "Bilddokumentation",
                "Bild",
            )
        } else {
            (
                "{} report",
                "Report",
                "No rendered report text available.",
                "Frames",
                "frame",
            )
        };

    let blocks = PyList::empty(py);
    if section_blocks.is_truthy()? {
        blocks.call_method1("extend", (section_blocks,))?;
    } else if rendered_text.is_truthy()? {
        let paragraph = PyDict::new(py);
        paragraph.set_item("type", "paragraph")?;
        paragraph.set_item("text", rendered_text)?;
        blocks.append(paragraph)?;
    } else {
        blocks.append(fallback_text_block(py, section, fallback_text)?)?;
    }
    if image_paths.is_truthy()? {
        let grid = PyDict::new(py);
        grid.set_item("type", "image_grid")?;
        grid.set_item("title", grid_title)?;
        grid.set_item("columns", 3)?;
        grid.set_item("image_paths", &image_paths)?;
        if captions.is_truthy()? {
            grid.set_item("captions", captions)?;
        } else {
            let captions =
                (0..image_paths.len()?).map(|index| format!("{caption_prefix} {}", index + 1));
            grid.set_item("captions", PyList::new(py, captions)?)?;
        }
        blocks.append(grid)?;
    }

    let payload = PyDict::new(py);
    if title.is_truthy()? {
        payload.set_item("title", title)?;
    } else {
        payload.set_item(
            "title",
            PyString::new(py, fallback_title).call_method1("format", (&template_name,))?,
        )?;
    }
    payload.set_item("subtitle", template_name)?;
    payload.set_item("header", header)?;
    payload.set_item("assets_root", assets_root)?;
    payload.set_item("blocks", blocks)?;
    Ok(payload)
}

/// Resolve one linked finding by its requested ID, or require an unambiguous singleton.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn select_report_linked_finding(
    candidate_ids: Vec<Bound<'_, PyAny>>,
    requested: &Bound<'_, PyAny>,
) -> PyResult<Option<usize>> {
    if !requested.is_none() {
        for (index, candidate) in candidate_ids.iter().enumerate() {
            if candidate.eq(requested)? {
                return Ok(Some(index));
            }
        }
        return Err(validation_error(
            "Selected patient finding is not active and linked to this segment.",
        ));
    }
    match candidate_ids.len() {
        0 => Ok(None),
        1 => Ok(Some(0)),
        _ => Err(validation_error(
            "Ambiguous segment findings; select patient_finding_id explicitly.",
        )),
    }
}
