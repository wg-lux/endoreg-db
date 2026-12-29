use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::collections::BTreeMap;

use crate::errors::NativeError;
use pyo3::types::{PyBytes, PyDict, PyFrozenSet, PyList, PyModule, PySet, PyString, PyTuple};
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "compare_frame_annotation_tracks",
        parameters: &[
            parameter("own", || annotation("dict[tuple[int, str], bool]")),
            parameter("other", || annotation("dict[tuple[int, str], bool]")),
            parameter("durations", || annotation("dict[int, float]")),
        ],
        r#return: || annotation("tuple[int, int, float | None, float | None, float | None, float | None, int]"),
        doc: "Compare positive frame-label time and jointly assessed labels in two tracks.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "compare_annotation_findings",
        parameters: &[
            parameter("own", || annotation("set[str]")),
            parameter("other", || annotation("set[str]")),
        ],
        r#return: || annotation("tuple[list[str], list[str], list[str], typing.Optional[float]]"),
        doc: "Return shared, own-only and other-only finding names in lexical order.",
        ..FUNCTION_STUB
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_annotation_findings",
        parameters: &[
            parameter("tracks", || annotation("dict[str, dict[tuple[int, str], bool]]")),
            parameter("modalities", || annotation("dict[str, set[tuple[str, str]]]")),
            parameter("mappings", || annotation("list[tuple[str, list[str], str]]")),
            parameter("principal", || annotation("str")),
        ],
        r#return: || annotation("tuple[dict[str, set[str]], list[str]]"),
        doc: "Map unambiguous positive labels and observed modalities to clinical finding names.",
        ..FUNCTION_STUB
    }
}

type FindingMapping = (Py<PyString>, Vec<Py<PyString>>, Py<PyString>);

/// Map unambiguous positive labels and observed modalities to clinical finding names.
#[pyfunction]
pub(crate) fn project_annotation_findings<'py>(
    tracks: &Bound<'py, PyDict>,
    modalities: &Bound<'py, PyDict>,
    mappings: Vec<FindingMapping>,
    principal: &Bound<'py, PyString>,
) -> PyResult<(Bound<'py, PyDict>, Bound<'py, PyList>)> {
    let py = tracks.py();
    let finding_sets = PyDict::new(py);
    let mut unmapped = PyList::empty(py);
    for (author, track) in tracks.iter() {
        let positive_labels = PySet::empty(py)?;
        for (frame_label, value) in track.cast::<PyDict>()?.iter() {
            if value.is_truthy()? {
                positive_labels.add(frame_label.cast::<PyTuple>()?.get_item(1)?)?;
            }
        }
        let findings = PySet::empty(py)?;
        let mapped_labels = PySet::empty(py)?;
        if let Some(observed) = modalities.get_item(&author)? {
            let observed = observed.cast::<PySet>()?;
            for (label, allowed_modalities, finding) in &mappings {
                let label = label.bind(py);
                if !positive_labels.contains(label)? {
                    continue;
                }
                for modality in allowed_modalities {
                    if observed.contains((label, modality.bind(py)))? {
                        findings.add(finding.bind(py))?;
                        mapped_labels.add(label)?;
                        break;
                    }
                }
            }
        }
        finding_sets.set_item(&author, findings)?;
        if author.eq(principal)? {
            let names = positive_labels.sub(mapped_labels)?.cast_into::<PySet>()?;
            unmapped = PyList::new(py, names.iter())?;
            unmapped.sort()?;
        }
    }
    Ok((finding_sets, unmapped))
}

fn positive_keys<'py>(track: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PySet>> {
    let positive = PySet::empty(track.py())?;
    for (key, value) in track.iter() {
        if value.is_truthy()? {
            positive.add(key)?;
        }
    }
    Ok(positive)
}

fn measured_durations<'py>(
    keys: &Bound<'py, PySet>,
    durations: &Bound<'py, PyDict>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut measured = Vec::with_capacity(keys.len());
    for key in keys {
        if let Some(duration) = durations.get_item(key.cast::<PyTuple>()?.get_item(0)?)? {
            measured.push(duration);
        }
    }
    Ok(measured)
}

fn percentage(numerator: usize, denominator: usize) -> Option<f64> {
    (denominator != 0).then(|| (numerator as u128 * 100) as f64 / denominator as f64)
}

/// Compare positive frame-label time and jointly assessed labels in two tracks.
#[pyfunction]
pub(crate) fn compare_frame_annotation_tracks<'py>(
    own: &Bound<'py, PyDict>,
    other: &Bound<'py, PyDict>,
    durations: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = own.py();
    let (mut shared, mut agreeing) = (0, 0);
    for (key, value) in own.iter() {
        if let Some(other_value) = other.get_item(&key)? {
            shared += 1;
            if value.eq(other_value)? {
                agreeing += 1;
            }
        }
    }
    // Match CPython set traversal when accumulating the exact released numeric values.
    let positive_own = positive_keys(own)?;
    let positive_other = positive_keys(other)?;
    let union = positive_own.bitor(&positive_other)?.cast_into::<PySet>()?;
    let intersection = positive_own.bitand(&positive_other)?.cast_into::<PySet>()?;
    let measured = measured_durations(&union, durations)?;
    let missing = union.len() - measured.len();
    for (_, duration) in durations.iter() {
        if !duration.extract::<f64>()?.is_finite() || duration.le(0)? {
            return Err(NativeError::validation(
                "Frame durations must be finite and positive".into(),
            )
            .into());
        }
    }

    let (common, seconds, overlap) = if missing == 0 {
        // CPython sum preserves compensated addition and the int/float distinction of zero.
        let sum = PyModule::import(py, "builtins")?.getattr("sum")?;
        let seconds = sum.call1((measured,))?;
        let common = sum.call1((measured_durations(&intersection, durations)?,))?;
        let overlap = if seconds.is_truthy()? {
            let hundred: Py<PyAny> = 100.into_py_any(py)?;
            Some(
                hundred
                    .bind(py)
                    .mul(&common)?
                    .div(&seconds)?
                    .extract::<f64>()?,
            )
        } else {
            None
        };
        (Some(common), Some(seconds), overlap)
    } else {
        (None, None, None)
    };

    PyTuple::new(
        py,
        [
            shared.into_py_any(py)?,
            agreeing.into_py_any(py)?,
            percentage(agreeing, shared).into_py_any(py)?,
            common.into_py_any(py)?,
            seconds.into_py_any(py)?,
            overlap.into_py_any(py)?,
            missing.into_py_any(py)?,
        ],
    )
}

fn ordered_finding_names(value: &Bound<'_, PyAny>) -> PyResult<BTreeMap<Vec<u8>, Py<PyString>>> {
    let findings: Box<dyn Iterator<Item = Bound<'_, PyAny>>> = match value.cast::<PySet>() {
        Ok(set) => Box::new(set.iter()),
        Err(error) => match value.cast::<PyFrozenSet>() {
            Ok(set) => Box::new(set.iter()),
            Err(_) => return Err(error.into()),
        },
    };
    let encode = value.py().get_type::<PyString>().getattr("encode")?;
    findings
        .map(|finding| {
            let name = finding.cast_into::<PyString>()?;
            // Surrogate-pass UTF-8 preserves Python code point ordering and identity.
            let key = encode
                .call1((&name, "utf-8", "surrogatepass"))?
                .cast_into::<PyBytes>()?;
            Ok((key.as_bytes().to_vec(), name.unbind()))
        })
        .collect()
}

type FindingComparison = (
    Vec<Py<PyString>>,
    Vec<Py<PyString>>,
    Vec<Py<PyString>>,
    Option<f64>,
);

/// Return shared, own-only and other-only finding names in lexical order.
#[pyfunction]
pub(crate) fn compare_annotation_findings(
    py: Python<'_>,
    own: &Bound<'_, PyAny>,
    other: &Bound<'_, PyAny>,
) -> PyResult<FindingComparison> {
    let own = ordered_finding_names(own)?;
    let mut other = ordered_finding_names(other)?;
    Ok(py.detach(move || {
        let mut matching = Vec::new();
        let mut own_only = Vec::new();
        for (key, name) in own {
            if other.remove(&key).is_some() {
                matching.push(name);
            } else {
                own_only.push(name);
            }
        }
        let overlap = percentage(
            matching.len(),
            matching.len() + own_only.len() + other.len(),
        );
        (matching, own_only, other.into_values().collect(), overlap)
    }))
}

use std::collections::{HashMap, HashSet};
type LabelKey = (i64, String);
type AuthorTracks = HashMap<String, HashMap<LabelKey, bool>>;
type AmbiguousKeys = HashMap<String, HashSet<LabelKey>>;
type Modalities = HashMap<String, HashSet<(String, String)>>;

/// A contradictory observation is absorbing, including when a later row repeats a value.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn annotation_tracks(
    rows: Vec<(String, i64, String, bool, bool)>,
) -> (AuthorTracks, AmbiguousKeys, Modalities, usize) {
    let mut tracks = AuthorTracks::new();
    let mut ambiguous = AmbiguousKeys::new();
    let mut modalities = Modalities::new();
    let mut conflicts = 0;
    for (author, number, label, value, segment) in rows {
        if value {
            modalities.entry(author.clone()).or_default().insert((
                label.clone(),
                if segment { "segment" } else { "frame" }.to_owned(),
            ));
        }
        let key = (number, label);
        let excluded = ambiguous.entry(author.clone()).or_default();
        let track = tracks.entry(author).or_default();
        if excluded.contains(&key) {
            continue;
        }
        if track
            .insert(key.clone(), value)
            .is_some_and(|prior| prior != value)
        {
            track.remove(&key);
            excluded.insert(key);
            conflicts += 1;
        }
    }
    (tracks, ambiguous, modalities, conflicts)
}

/// Preserve run order even for a run whose entire prediction is ambiguous.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn annotation_predictions(
    segments: Vec<(Option<i64>, String, i64, i64)>,
    excluded: HashSet<LabelKey>,
) -> Vec<(Option<i64>, HashMap<LabelKey, bool>)> {
    let mut positions = HashMap::new();
    let mut runs: Vec<(Option<i64>, HashMap<LabelKey, bool>)> = Vec::new();
    for (run, label, start, end) in segments {
        let i = *positions.entry(run).or_insert_with(|| {
            runs.push((run, HashMap::new()));
            runs.len() - 1
        });
        let track = &mut runs[i].1;
        for number in start..end {
            let key = (number, label.clone());
            if !excluded.contains(&key) {
                track.insert(key, true);
            }
        }
    }
    runs.sort_by_key(|row| row.0.unwrap_or(0));
    runs
}
