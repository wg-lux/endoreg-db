use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::borrow::Cow;
use std::collections::HashMap;
use std::hash::Hash;

use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyIterator, PyList, PySet, PyString, PyTuple};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

use crate::errors::NativeError;

fn categorical_atom_bytes<'a>(atom: &'a Bound<'_, PyString>) -> PyResult<Cow<'a, [u8]>> {
    match atom.to_str() {
        Ok(text) => Ok(Cow::Borrowed(text.as_bytes())),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(atom.py()) => {
            let encoded = atom
                .call_method1("encode", ("utf-8", "surrogatepass"))?
                .cast_into::<PyBytes>()?;
            Ok(Cow::Owned(encoded.as_bytes().to_vec()))
        }
        Err(error) => Err(error),
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "privacy_categorical_distribution",
        parameters: &[
            parameter("atoms", || annotation("typing.Iterable[str]")),
        ],
        r#return: || annotation("dict[str, float]"),
        doc: "Count canonical values and return relative frequencies in first occurrence order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn privacy_categorical_distribution<'py>(
    atoms: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let mut indices = HashMap::<Vec<u8>, usize>::new();
    let mut counts: Vec<(Bound<'py, PyString>, usize)> = Vec::new();
    let mut total = 0_usize;
    for atom in atoms.try_iter()? {
        let atom = atom?.cast_into::<PyString>()?;
        let bytes = categorical_atom_bytes(&atom)?;
        if let Some(&index) = indices.get(bytes.as_ref()) {
            counts[index].1 += 1;
        } else {
            indices.insert(bytes.into_owned(), counts.len());
            counts.push((atom, 1));
        }
        total += 1;
    }
    let distribution = PyDict::new(atoms.py());
    for (atom, count) in counts {
        distribution.set_item(atom, count as f64 / total as f64)?;
    }
    Ok(distribution)
}

fn mass<'py>(
    distribution: &Bound<'py, PyAny>,
    key: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    distribution.call_method1("get", (key, 0.0))
}

// Keep CPython's compensated sum and numeric tower without buffering the terms.
#[pyclass]
struct VariationTerms {
    support: Py<PyIterator>,
    left: Py<PyAny>,
    right: Py<PyAny>,
}

#[pymethods]
impl VariationTerms {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<Option<Py<PyAny>>> {
        let Some(key) = self.support.bind(py).clone().next().transpose()? else {
            return Ok(None);
        };
        let difference = mass(self.left.bind(py), &key)?.sub(mass(self.right.bind(py), &key)?)?;
        Ok(Some(difference.abs()?.unbind()))
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "privacy_total_variation",
        parameters: &[
            parameter("left", || annotation("typing.Mapping[str, float]")),
            parameter("right", || annotation("typing.Mapping[str, float]")),
            parameter("support", || annotation("set[str]")),
        ],
        r#return: || annotation("float"),
        doc: "Compute total variation in the supplied support traversal order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn privacy_total_variation<'py>(
    left: Bound<'py, PyAny>,
    right: Bound<'py, PyAny>,
    support: &Bound<'py, PySet>,
) -> PyResult<f64> {
    let py = support.py();
    let differences = Py::new(
        py,
        VariationTerms {
            support: support.as_any().try_iter()?.unbind(),
            left: left.unbind(),
            right: right.unbind(),
        },
    )?;
    let sum = py
        .import("builtins")?
        .getattr("sum")?
        .call1((differences,))?;
    PyFloat::new(py, 0.5).as_any().mul(sum)?.extract()
}

fn kl_divergence<'py>(
    source: &Bound<'py, PyAny>,
    support: &Bound<'py, PySet>,
    midpoint: &[Bound<'py, PyAny>],
    log2: &Bound<'py, PyAny>,
) -> PyResult<f64> {
    let mut result = 0.0;
    for (key, midpoint_mass) in support.as_any().try_iter()?.zip(midpoint) {
        let key = key?;
        let probability = mass(source, &key)?;
        if probability.le(0.0)? {
            continue;
        }
        let ratio = probability.div(midpoint_mass)?;
        let term = probability.mul(log2.call1((ratio,))?)?.extract::<f64>()?;
        result += term;
    }
    Ok(result)
}

inventory::submit! {
    PyFunctionInfo {
        name: "privacy_jensen_shannon",
        parameters: &[
            parameter("left", || annotation("typing.Mapping[str, float]")),
            parameter("right", || annotation("typing.Mapping[str, float]")),
            parameter("support", || annotation("set[str]")),
        ],
        r#return: || annotation("float"),
        doc: "Compute Jensen-Shannon divergence in the supplied support traversal order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn privacy_jensen_shannon<'py>(
    left: &Bound<'py, PyAny>,
    right: &Bound<'py, PyAny>,
    support: &Bound<'py, PySet>,
) -> PyResult<f64> {
    let py = support.py();
    let half = PyFloat::new(py, 0.5);
    let midpoint = support
        .as_any()
        .try_iter()?
        .map(|key| {
            let key = key?;
            half.as_any()
                .mul(mass(left, &key)?.add(mass(right, &key)?)?)
        })
        .collect::<PyResult<Vec<_>>>()?;
    let log2 = py.import("math")?.getattr("log2")?;
    Ok(0.5 * kl_divergence(left, support, &midpoint, &log2)?
        + 0.5 * kl_divergence(right, support, &midpoint, &log2)?)
}

/// Check a release bound with the same absolute tolerance as the predicate.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn privacy_constraint_satisfied(value: f64, threshold: f64) -> bool {
    const TOLERANCE: f64 = 1e-12;
    value <= threshold - TOLERANCE
        || value == threshold
        || (value.is_finite() && threshold.is_finite() && (value - threshold).abs() <= TOLERANCE)
}

#[derive(Default)]
struct WassersteinAccumulator {
    left_cdf: f64,
    right_cdf: f64,
    distance: f64,
}

impl WassersteinAccumulator {
    fn add_interval(&mut self, left_mass: f64, right_mass: f64, width: f64) {
        self.left_cdf += left_mass;
        self.right_cdf += right_mass;
        // Keep the sequential additions and separately rounded product.
        self.distance += (self.left_cdf - self.right_cdf).abs() * width;
    }
}

/// Integrate successive intervals in sample coordinate order using binary64.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn integrate_wasserstein_intervals(
    py: Python<'_>,
    intervals: Vec<(f64, f64, f64)>,
) -> f64 {
    py.detach(move || {
        let mut accumulator = WassersteinAccumulator::default();
        for (left_mass, right_mass, width) in intervals {
            accumulator.add_interval(left_mass, right_mass, width);
        }
        accumulator.distance
    })
}

type FloatHistogram = HashMap<u64, [usize; 2]>;

fn finite_float_samples(
    samples: [&Bound<'_, PyAny>; 2],
) -> PyResult<Option<(FloatHistogram, [usize; 2])>> {
    if samples.iter().any(|sample| {
        !sample.is_exact_instance_of::<PyList>() && !sample.is_exact_instance_of::<PyTuple>()
    }) {
        return Ok(None);
    }
    let mut histogram = FloatHistogram::new();
    let mut lengths = [0; 2];
    for (side, sample) in samples.into_iter().enumerate() {
        for value in sample.try_iter()? {
            let value = value?;
            let Ok(value) = value.cast_exact::<PyFloat>() else {
                return Ok(None);
            };
            let coordinate = value.value();
            if !coordinate.is_finite() {
                return Ok(None);
            }
            // Python groups negative and positive zero under the same key.
            let bits = if coordinate == 0.0 {
                0
            } else {
                coordinate.to_bits()
            };
            histogram.entry(bits).or_default()[side] += 1;
            lengths[side] += 1;
        }
    }
    Ok(Some((histogram, lengths)))
}

fn integrate_float_histogram(histogram: FloatHistogram, lengths: [usize; 2]) -> f64 {
    let mut ordered: Vec<_> = histogram
        .into_iter()
        .map(|(bits, counts)| (f64::from_bits(bits), counts))
        .collect();
    ordered.sort_unstable_by(|(left, _), (right, _)| left.total_cmp(right));
    let mut accumulator = WassersteinAccumulator::default();
    for pair in ordered.windows(2) {
        let (coordinate, [left_count, right_count]) = pair[0];
        accumulator.add_interval(
            left_count as f64 / lengths[0] as f64,
            right_count as f64 / lengths[1] as f64,
            pair[1].0 - coordinate,
        );
    }
    accumulator.distance
}

// Python handles only the coordinate and number semantics of mixed or nonfinite samples.
fn integrate_compatible_samples<'py>(
    left: &Bound<'py, PyAny>,
    right: &Bound<'py, PyAny>,
) -> PyResult<f64> {
    let py = left.py();
    let counter = py.import("collections")?.getattr("Counter")?;
    let left_counts = counter.call1((left,))?;
    let right_counts = counter.call1((right,))?;
    let set = py.get_type::<PySet>();
    let support = set
        .call1((&left_counts,))?
        .bitor(set.call1((&right_counts,))?)?;
    let coordinates = py
        .import("builtins")?
        .getattr("sorted")?
        .call1((support,))?;
    let mut coordinates = coordinates.try_iter()?;
    let Some(mut coordinate) = coordinates.next().transpose()? else {
        return Ok(0.0);
    };
    let mut accumulator = WassersteinAccumulator::default();
    for next in coordinates {
        let next = next?;
        let left_mass = left_counts
            .get_item(&coordinate)?
            .div(left.len()?)?
            .extract()?;
        let right_mass = right_counts
            .get_item(&coordinate)?
            .div(right.len()?)?
            .extract()?;
        let width = next.sub(&coordinate)?.extract()?;
        accumulator.add_interval(left_mass, right_mass, width);
        coordinate = next;
    }
    Ok(accumulator.distance)
}

inventory::submit! {
    PyFunctionInfo {
        name: "privacy_wasserstein_samples",
        parameters: &[
            parameter("left", || annotation("typing.Sequence[float]")),
            parameter("right", || annotation("typing.Sequence[float]")),
        ],
        r#return: || annotation("float"),
        doc: "Compare two ordered numeric distributions without materializing Python intervals.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn privacy_wasserstein_samples<'py>(
    left: &Bound<'py, PyAny>,
    right: &Bound<'py, PyAny>,
) -> PyResult<f64> {
    if !left.is_truthy()? || !right.is_truthy()? {
        return Err(NativeError::validation(
            "Wasserstein distance requires two non-empty samples".into(),
        )
        .into());
    }
    if let Some((histogram, lengths)) = finite_float_samples([left, right])? {
        return Ok(left
            .py()
            .detach(move || integrate_float_histogram(histogram, lengths)));
    }
    integrate_compatible_samples(left, right)
}

fn accumulate_privacy_groups<Key: Eq + Hash, Accumulator: Default>(
    keys: impl Iterator<Item = Key>,
    mut add_row: impl FnMut(&mut Accumulator, usize),
) -> Vec<Accumulator> {
    let mut lookup = HashMap::new();
    let mut groups = Vec::new();
    for (row, key) in keys.enumerate() {
        let group = *lookup.entry(key).or_insert_with(|| {
            let next_group = groups.len();
            groups.push(Accumulator::default());
            next_group
        });
        add_row(&mut groups[group], row);
    }
    groups
}

/// Group equal canonical keys by first occurrence, retaining input row order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn group_privacy_release_rows(py: Python<'_>, keys: Vec<Vec<usize>>) -> Vec<Vec<usize>> {
    py.detach(move || accumulate_privacy_groups(keys.into_iter(), Vec::push))
}

fn privacy_projections(
    keys: &[Vec<usize>],
    columns: &[Vec<usize>],
    minimum_size: usize,
) -> Result<Vec<(usize, usize, usize)>, NativeError> {
    if !columns.is_empty() && keys.is_empty() {
        return Err(NativeError::validation(
            "min() arg is an empty sequence".into(),
        ));
    }
    let width = keys.first().map_or(0, Vec::len);
    if keys.iter().any(|key| key.len() != width)
        || columns.iter().flatten().any(|&column| column >= width)
    {
        return Err(NativeError::validation(
            "Invalid privacy projection columns".into(),
        ));
    }

    columns
        .iter()
        .map(|projection| {
            let counts = accumulate_privacy_groups(
                keys.iter().map(|key| {
                    projection
                        .iter()
                        .map(|&index| key[index])
                        .collect::<Vec<_>>()
                }),
                |count: &mut usize, _| *count += 1,
            );
            let smallest =
                counts.iter().min().copied().ok_or_else(|| {
                    NativeError::validation("min() arg is an empty sequence".into())
                })?;
            let underprotected = counts.iter().filter(|&&count| count < minimum_size).count();
            Ok((counts.len(), smallest, underprotected))
        })
        .collect()
}

/// Return class count, smallest class and underprotected count per projection.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn audit_privacy_release_projections(
    py: Python<'_>,
    keys: Vec<Vec<usize>>,
    columns: Vec<Vec<usize>>,
    minimum_size: usize,
) -> PyResult<Vec<(usize, usize, usize)>> {
    py.detach(move || privacy_projections(&keys, &columns, minimum_size))
        .map_err(Into::into)
}
