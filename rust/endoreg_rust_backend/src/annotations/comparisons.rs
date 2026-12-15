use std::collections::BTreeMap;

use crate::errors::NativeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFrozenSet, PyList, PyModule, PySet, PyString, PyTuple};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

inventory::submit! {
    PyFunctionInfo {
        name: "compare_frame_annotation_tracks",
        args: &[
            ArgInfo { name: "own", r#type: || TypeInfo::builtin("dict[tuple[int, str], bool]") },
            ArgInfo { name: "other", r#type: || TypeInfo::builtin("dict[tuple[int, str], bool]") },
            ArgInfo { name: "durations", r#type: || TypeInfo::builtin("dict[int, float]") },
        ],
        r#return: || TypeInfo::builtin("tuple[int, int, float | None, float | None, float | None, float | None, int]"),
        doc: "Compare positive frame-label time and jointly assessed labels in two tracks.",
        signature: None,
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "compare_annotation_findings",
        args: &[
            ArgInfo { name: "own", r#type: || TypeInfo::builtin("set[str]") },
            ArgInfo { name: "other", r#type: || TypeInfo::builtin("set[str]") },
        ],
        r#return: || TypeInfo::with_module("tuple[list[str], list[str], list[str], typing.Optional[float]]", "typing".into()),
        doc: "Return shared, own-only and other-only finding names in lexical order.",
        signature: None,
        module: None,
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_annotation_findings",
        args: &[
            ArgInfo { name: "tracks", r#type: || TypeInfo::builtin("dict[str, dict[tuple[int, str], bool]]") },
            ArgInfo { name: "modalities", r#type: || TypeInfo::builtin("dict[str, set[tuple[str, str]]]") },
            ArgInfo { name: "mappings", r#type: || TypeInfo::builtin("list[tuple[str, list[str], str]]") },
            ArgInfo { name: "principal", r#type: || TypeInfo::builtin("str") },
        ],
        r#return: || TypeInfo::builtin("tuple[dict[str, set[str]], list[str]]"),
        doc: "Map unambiguous positive labels and observed modalities to clinical finding names.",
        signature: None,
        module: None,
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
    let finding_sets = PyDict::new_bound(py);
    let mut unmapped = PyList::empty_bound(py);
    for (author, track) in tracks.iter() {
        let positive_labels = PySet::empty_bound(py)?;
        for (frame_label, value) in track.downcast::<PyDict>()?.iter() {
            if value.is_truthy()? {
                positive_labels.add(frame_label.downcast::<PyTuple>()?.get_item(1)?)?;
            }
        }
        let findings = PySet::empty_bound(py)?;
        let mapped_labels = PySet::empty_bound(py)?;
        if let Some(observed) = modalities.get_item(&author)? {
            let observed = observed.downcast::<PySet>()?;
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
            let names = positive_labels
                .sub(mapped_labels)?
                .downcast_into::<PySet>()?;
            unmapped = PyList::new_bound(py, names.iter());
            unmapped.sort()?;
        }
    }
    Ok((finding_sets, unmapped))
}

fn positive_keys<'py>(track: &Bound<'py, PyDict>) -> PyResult<Bound<'py, PySet>> {
    let positive = PySet::empty_bound(track.py())?;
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
        if let Some(duration) = durations.get_item(key.downcast::<PyTuple>()?.get_item(0)?)? {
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
    let union = positive_own
        .bitor(&positive_other)?
        .downcast_into::<PySet>()?;
    let intersection = positive_own
        .bitand(&positive_other)?
        .downcast_into::<PySet>()?;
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
        let sum = PyModule::import_bound(py, "builtins")?.getattr("sum")?;
        let seconds = sum.call1((measured,))?;
        let common = sum.call1((measured_durations(&intersection, durations)?,))?;
        let overlap = if seconds.is_truthy()? {
            let hundred: PyObject = 100.into_py(py);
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

    Ok(PyTuple::new_bound(
        py,
        [
            shared.into_py(py),
            agreeing.into_py(py),
            percentage(agreeing, shared).into_py(py),
            common.into_py(py),
            seconds.into_py(py),
            overlap.into_py(py),
            missing.into_py(py),
        ],
    ))
}

fn ordered_finding_names(value: &Bound<'_, PyAny>) -> PyResult<BTreeMap<Vec<u8>, Py<PyString>>> {
    let findings: Box<dyn Iterator<Item = Bound<'_, PyAny>>> = match value.downcast::<PySet>() {
        Ok(set) => Box::new(set.iter()),
        Err(error) => match value.downcast::<PyFrozenSet>() {
            Ok(set) => Box::new(set.iter()),
            Err(_) => return Err(error.into()),
        },
    };
    let encode = value.py().get_type_bound::<PyString>().getattr("encode")?;
    findings
        .map(|finding| {
            let name = finding.downcast_into::<PyString>()?;
            // Surrogate-pass UTF-8 preserves Python code point ordering and identity.
            let key = encode
                .call1((&name, "utf-8", "surrogatepass"))?
                .downcast_into::<PyBytes>()?;
            Ok((key.as_bytes().to_vec(), name.unbind()))
        })
        .collect()
}

/// Return shared, own-only and other-only finding names in lexical order.
#[pyfunction]
pub(crate) fn compare_annotation_findings(
    py: Python<'_>,
    own: &Bound<'_, PyAny>,
    other: &Bound<'_, PyAny>,
) -> PyResult<(
    Vec<Py<PyString>>,
    Vec<Py<PyString>>,
    Vec<Py<PyString>>,
    Option<f64>,
)> {
    let own = ordered_finding_names(own)?;
    let mut other = ordered_finding_names(other)?;
    Ok(py.allow_threads(move || {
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
