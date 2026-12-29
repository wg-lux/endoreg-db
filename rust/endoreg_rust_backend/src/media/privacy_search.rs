use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::{cell::OnceCell, collections::HashSet};

use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyIterator, PySet, PyString, PyTuple};
use pyo3::{prelude::*, IntoPyObjectExt};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

use super::privacy_metrics::{privacy_categorical_distribution, privacy_total_variation};
use crate::errors::validation_error;

const IMPROVEMENT_TOLERANCE: f64 = 1e-12;

type Rows<'py> = Vec<Bound<'py, PyDict>>;
type SensitiveDomain<'py> = (Bound<'py, PyString>, Bound<'py, PyTuple>);
type SensitiveSupport<'py> = (
    Bound<'py, PyString>,
    Vec<Bound<'py, PyString>>,
    Option<Bound<'py, PyInt>>,
    Option<f64>,
);

fn release_field_error<'py>(
    py: Python<'py>,
    template: &str,
    args: impl pyo3::call::PyCallArgs<'py>,
) -> PyResult<PyErr> {
    let message = PyString::new(py, template).call_method1("format", args)?;
    Ok(validation_error((message.unbind(),)))
}

fn admit_release_row<'py>(
    row: Bound<'py, PyAny>,
    row_index: usize,
    columns: &[Bound<'py, PyString>],
    missing_value_token: &Bound<'py, PyString>,
    scalar_types: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = row.py();
    let separator = PyString::new(py, ", ");
    let mut missing = Vec::new();
    for column in columns {
        if !row.contains(column)? {
            missing.push(column);
        }
    }
    if !missing.is_empty() {
        let fields = separator.call_method1("join", (missing,))?;
        return Err(release_field_error(
            py,
            "row {} is missing release columns: {}",
            (row_index, fields),
        )?);
    }

    let normalized = PyDict::new(py);
    let float_type = py.get_type::<PyFloat>();
    for column in columns {
        let value = row.get_item(column)?;
        let admitted = if value.is_none() || value.eq("")? {
            missing_value_token.as_any()
        } else if value.is_instance(scalar_types)? {
            &value
        } else if value.is_instance(float_type.as_any())? {
            if !value.extract::<f64>()?.is_finite() {
                return Err(release_field_error(
                    py,
                    "row {} column {} contains a non-finite number",
                    (row_index, column),
                )?);
            }
            &value
        } else {
            return Err(release_field_error(
                py,
                "row {} column {} must contain a scalar value",
                (row_index, column),
            )?);
        };
        normalized.set_item(column, admitted)?;
    }
    Ok(normalized)
}

fn validate_sensitive_domains<'py>(
    py: Python<'py>,
    rows: &Rows<'py>,
    domains: &[SensitiveDomain<'py>],
    max_candidate_combinations: usize,
) -> PyResult<()> {
    let str_type = py.get_type::<PyString>();
    let set_type = py.get_type::<PySet>();
    let separator = PyString::new(py, ", ");
    let mut combinations = Some(1_usize);
    for (field, allowed) in domains {
        let observed = PySet::empty(py)?;
        for row in rows {
            observed.add(row.as_any().get_item(field)?)?;
        }
        for value in observed.as_any().try_iter()? {
            if !value?.is_instance(str_type.as_any())? {
                return Err(release_field_error(
                    py,
                    "sensitive attribute {} must contain categorical string values; continuous values must be pre-binned",
                    (field,),
                )?);
            }
        }
        let allowed_set = set_type.call1((allowed,))?;
        let unexpected = observed.as_any().sub(allowed_set)?;
        if unexpected.is_truthy()? {
            let labels = unexpected
                .try_iter()?
                .map(|value| value?.str())
                .collect::<PyResult<Vec<_>>>()?;
            let labels = py.import("builtins")?.getattr("sorted")?.call1((labels,))?;
            let labels = separator.call_method1("join", (labels,))?;
            return Err(release_field_error(
                py,
                "sensitive attribute {} contains values outside its pre-specified domain: {}",
                (field, labels),
            )?);
        }
        combinations = combinations.and_then(|count| count.checked_mul(allowed.len()));
    }
    if combinations.is_none_or(|count| count > max_candidate_combinations) {
        return Err(validation_error(format!(
            "sensitive candidate product exceeds max_candidate_combinations={max_candidate_combinations}"
        )));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "prepare_k_pseudonymity_rows",
        parameters: &[
            parameter("rows", || annotation("typing.Sequence[typing.Mapping[str, object]]")),
            parameter("release_columns", || annotation("tuple[str, ...]")),
            parameter("missing_value_token", || annotation("str")),
            parameter("max_input_rows", || annotation("int")),
            parameter("sensitive_supports", || annotation("list[tuple[str, tuple[str, ...]]]")),
            parameter("max_candidate_combinations", || annotation("int")),
        ],
        r#return: || annotation("tuple[dict[str, str | int | float | bool | None], ...]"),
        doc: "Normalize release rows and admit them against the configured sensitive domains.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn prepare_k_pseudonymity_rows<'py>(
    rows: &Bound<'py, PyAny>,
    release_columns: Vec<Bound<'py, PyString>>,
    missing_value_token: &Bound<'py, PyString>,
    max_input_rows: usize,
    sensitive_supports: Vec<SensitiveDomain<'py>>,
    max_candidate_combinations: usize,
) -> PyResult<Bound<'py, PyTuple>> {
    if !rows.is_truthy()? {
        return Err(validation_error("input release table must not be empty"));
    }
    let row_count = rows.len()?;
    let row_limit_error = || {
        validation_error(format!(
            "input row count exceeds max_input_rows={max_input_rows}"
        ))
    };
    if row_count > max_input_rows {
        return Err(row_limit_error());
    }
    let py = rows.py();
    let scalar_types = py
        .get_type::<PyBool>()
        .as_any()
        .bitor(py.get_type::<PyInt>())?
        .bitor(py.get_type::<PyString>())?;
    let mut normalized = Vec::with_capacity(row_count);
    for (row_index, row) in rows.try_iter()?.enumerate() {
        let row = row?;
        if row_index == max_input_rows {
            return Err(row_limit_error());
        }
        normalized.push(admit_release_row(
            row,
            row_index,
            &release_columns,
            missing_value_token,
            &scalar_types,
        )?);
    }
    validate_sensitive_domains(
        py,
        &normalized,
        &sensitive_supports,
        max_candidate_combinations,
    )?;
    PyTuple::new(py, normalized)
}

fn with_candidate<'py>(
    py: Python<'py>,
    rows: &[Bound<'py, PyDict>],
    candidate: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyTuple>> {
    let items = (0..rows.len() + 1).map(|index| rows.get(index).unwrap_or(candidate));
    PyTuple::new(py, items)
}

struct SensitiveAttribute<'py> {
    name: Bound<'py, PyString>,
    allowed_values: Vec<Bound<'py, PyString>>,
    l_diversity: Option<Bound<'py, PyInt>>,
    t_closeness: Option<f64>,
    reference: OnceCell<Bound<'py, PyDict>>,
}

#[pyclass]
struct CanonicalSensitiveAtoms {
    rows: Py<PyIterator>,
    field: Py<PyString>,
    canonical_value: Py<PyAny>,
}

#[pymethods]
impl CanonicalSensitiveAtoms {
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<Option<Py<PyAny>>> {
        let Some(row) = self.rows.bind(py).clone().next().transpose()? else {
            return Ok(None);
        };
        let value = row.get_item(self.field.bind(py))?;
        Ok(Some(
            self.canonical_value.bind(py).call1((value,))?.unbind(),
        ))
    }
}

struct ClassAttribute<'py> {
    distribution: Bound<'py, PyDict>,
    loss: Option<f64>,
}

struct RepairMetrics<'py> {
    k: Bound<'py, PyInt>,
    weights: (f64, f64, f64),
    reference_rows: Bound<'py, PyTuple>,
    canonical_value: Bound<'py, PyAny>,
    sum: Bound<'py, PyAny>,
}

fn deficit_ratio(threshold: &Bound<'_, PyInt>, current: usize) -> PyResult<f64> {
    // k is an arbitrary-width Python integer and the ratio uses CPython's
    // correctly rounded integer division even when k cannot fit in a float.
    let deficit = threshold.as_any().sub(current)?;
    let numerator = if deficit.lt(0)? {
        let zero: Py<PyAny> = 0.into_py_any(threshold.py())?;
        zero.into_bound(threshold.py())
    } else {
        deficit
    };
    numerator.div(threshold)?.extract()
}

fn distribution_loss<'py>(left: &Bound<'py, PyDict>, right: &Bound<'py, PyDict>) -> PyResult<f64> {
    let set = left.py().get_type::<PySet>();
    let support = set
        .call1((left,))?
        .bitor(set.call1((right,))?)?
        .cast_into::<PySet>()?;
    privacy_total_variation(left.clone().into_any(), right.clone().into_any(), &support)
}

impl<'py> RepairMetrics<'py> {
    fn distribution(
        &self,
        rows: &Bound<'py, PyTuple>,
        field: &Bound<'py, PyString>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let atoms = Py::new(
            rows.py(),
            CanonicalSensitiveAtoms {
                rows: rows.as_any().try_iter()?.unbind(),
                field: field.clone().unbind(),
                canonical_value: self.canonical_value.clone().unbind(),
            },
        )?;
        privacy_categorical_distribution(atoms.bind(rows.py()).as_any())
    }

    fn reference_distribution<'attribute>(
        &self,
        attribute: &'attribute SensitiveAttribute<'py>,
    ) -> PyResult<&'attribute Bound<'py, PyDict>> {
        if let Some(distribution) = attribute.reference.get() {
            return Ok(distribution);
        }
        let distribution = self.distribution(&self.reference_rows, &attribute.name)?;
        Ok(attribute.reference.get_or_init(|| distribution))
    }

    fn measure_class(
        &self,
        rows: &Bound<'py, PyTuple>,
        attributes: &[SensitiveAttribute<'py>],
    ) -> PyResult<(f64, Vec<ClassAttribute<'py>>)> {
        let mut severity = deficit_ratio(&self.k, rows.len())?;
        let mut measurements = Vec::with_capacity(attributes.len());
        for attribute in attributes {
            let distribution = self.distribution(rows, &attribute.name)?;
            if let Some(threshold) = &attribute.l_diversity {
                severity += deficit_ratio(threshold, distribution.len())?;
            }
            let loss = if let Some(threshold) = attribute.t_closeness {
                let loss =
                    distribution_loss(&distribution, self.reference_distribution(attribute)?)?;
                let excess = loss - threshold;
                severity += if excess < 0.0 { 0.0 } else { excess };
                Some(loss)
            } else {
                None
            };
            measurements.push(ClassAttribute { distribution, loss });
        }
        Ok((severity, measurements))
    }

    fn score(
        &self,
        class_rows: &Bound<'py, PyTuple>,
        measurements: &[ClassAttribute<'py>],
        attributes: &[SensitiveAttribute<'py>],
        row_count: usize,
        utility_distance: f64,
    ) -> PyResult<f64> {
        let template = class_rows.get_item(0)?;
        let synthetic = class_rows.get_item(class_rows.len() - 1)?;
        let mut sensitive_changes = 0;
        for attribute in attributes {
            let before = self
                .canonical_value
                .call1((template.get_item(&attribute.name)?,))?;
            let after = self
                .canonical_value
                .call1((synthetic.get_item(&attribute.name)?,))?;
            sensitive_changes += usize::from(before.ne(after)?);
        }
        let references = attributes
            .iter()
            .map(|attribute| self.reference_distribution(attribute))
            .collect::<PyResult<Vec<_>>>()?;
        let losses = measurements
            .iter()
            .zip(references)
            .map(|(measurement, reference)| match measurement.loss {
                Some(loss) => Ok(loss),
                None => distribution_loss(&measurement.distribution, reference),
            })
            .collect::<PyResult<Vec<_>>>()?;
        let loss: f64 = self.sum.call1((losses,))?.extract()?;
        let (size_weight, sensitive_weight, distribution_weight) = self.weights;
        let synthetic_count = row_count - self.reference_rows.len();
        Ok(size_weight * synthetic_count as f64
            + sensitive_weight * sensitive_changes as f64
            + distribution_weight * loss
            + utility_distance)
    }
}

struct Candidate<'py> {
    row: Bound<'py, PyDict>,
    severity: f64,
    score: f64,
    key: Bound<'py, PyBytes>,
    feasible: bool,
    audit: Py<PyAny>,
}

impl Candidate<'_> {
    fn precedes(&self, incumbent: &Self) -> bool {
        self.severity < incumbent.severity
            || (self.severity == incumbent.severity
                && (self.score < incumbent.score
                    || (self.score == incumbent.score
                        && self.key.as_bytes() < incumbent.key.as_bytes())))
    }
}

enum Successor<'py> {
    Best(Candidate<'py>),
    Missing,
    BudgetExhausted,
}

struct SearchPolicy<'py> {
    attributes: Vec<SensitiveAttribute<'py>>,
    max_evaluations: usize,
    metrics: RepairMetrics<'py>,
    assess: Bound<'py, PyAny>,
    canonical_key: Bound<'py, PyAny>,
}

impl<'py> SearchPolicy<'py> {
    fn select_target(&self, classes: &[Rows<'py>]) -> PyResult<Option<(usize, f64)>> {
        let mut target = None;
        let mut highest_severity = 0.0;
        for (index, rows) in classes.iter().enumerate() {
            let rows = PyTuple::new(self.assess.py(), rows.iter())?;
            let (severity, _) = self.metrics.measure_class(&rows, &self.attributes)?;
            // Classes arrive in canonical-key order. An equal score keeps the
            // first class, matching the prior (negative severity, key) ordering.
            if severity > highest_severity {
                target = Some((index, severity));
                highest_severity = severity;
            }
        }
        Ok(target)
    }

    fn advance_support_product(&self, positions: &mut [usize]) -> bool {
        for (position, attribute) in positions.iter_mut().zip(&self.attributes).rev() {
            *position += 1;
            if *position < attribute.allowed_values.len() {
                return true;
            }
            *position = 0;
        }
        false
    }

    fn select_successor(
        &self,
        rows: &[Bound<'py, PyDict>],
        target_class: &[Bound<'py, PyDict>],
        target_severity: f64,
        evaluations: &mut usize,
    ) -> PyResult<Successor<'py>> {
        let py = self.assess.py();
        let template = target_class
            .first()
            .ok_or_else(|| validation_error("Privacy search target class must not be empty"))?;
        let mut positions = vec![0; self.attributes.len()];
        let mut best: Option<Candidate<'py>> = None;
        // All candidates in this round extend the same multiset by one row.
        // Its canonical row uniquely identifies the successor. A later round
        // has a different row count, so its visited set can start empty.
        let mut visited = HashSet::new();
        loop {
            let row = template.copy()?;
            for (attribute, index) in self.attributes.iter().zip(&positions) {
                row.set_item(&attribute.name, &attribute.allowed_values[*index])?;
            }
            let class_rows = with_candidate(py, target_class, &row)?;
            let (severity, measurements) =
                self.metrics.measure_class(&class_rows, &self.attributes)?;
            if severity < target_severity - IMPROVEMENT_TOLERANCE {
                let key = self.canonical_key.call1((&row,))?.cast_into::<PyBytes>()?;
                if visited.insert(key.as_bytes().to_vec()) {
                    if *evaluations == self.max_evaluations {
                        // A partial scan may favor an earlier candidate, even
                        // when feasible. Publish nothing from an incomplete round.
                        return Ok(Successor::BudgetExhausted);
                    }
                    *evaluations += 1;
                    let candidate_rows = with_candidate(py, rows, &row)?;
                    let (feasible, utility_distance, audit) =
                        self.assess.call1((&candidate_rows,))?.extract()?;
                    let score = self.metrics.score(
                        &class_rows,
                        &measurements,
                        &self.attributes,
                        candidate_rows.len(),
                        utility_distance,
                    )?;
                    let candidate = Candidate {
                        row,
                        severity,
                        score,
                        key,
                        feasible,
                        audit,
                    };
                    if best
                        .as_ref()
                        .is_none_or(|current| candidate.precedes(current))
                    {
                        best = Some(candidate);
                    }
                }
            }
            if !self.advance_support_product(&mut positions) {
                return Ok(best.map_or(Successor::Missing, Successor::Best));
            }
        }
    }
}

enum StopReason {
    Feasible,
    EvaluationLimit,
    SyntheticLimit,
    NoSuccessor,
    UtilityOnly,
}

impl StopReason {
    fn token(self) -> &'static str {
        match self {
            Self::Feasible => "bounded_search_found_feasible_release",
            Self::EvaluationLimit => "max_state_evaluations_reached",
            Self::SyntheticLimit => "max_synthetic_rows_reached",
            Self::NoSuccessor => "no_permitted_unvisited_successor",
            Self::UtilityOnly => "utility_threshold_exceeded_without_local_privacy_violation",
        }
    }
}

struct SearchState<'py> {
    rows: Rows<'py>,
    classes: Vec<Rows<'py>>,
    audit: Option<Py<PyAny>>,
    evaluations: usize,
}

impl<'py> SearchState<'py> {
    fn run(
        &mut self,
        policy: &SearchPolicy<'py>,
        max_synthetic_rows: usize,
    ) -> PyResult<StopReason> {
        for _ in 0..max_synthetic_rows {
            let Some((index, severity)) = policy.select_target(&self.classes)? else {
                return Ok(StopReason::UtilityOnly);
            };
            let selected = policy.select_successor(
                &self.rows,
                &self.classes[index],
                severity,
                &mut self.evaluations,
            )?;
            match selected {
                Successor::Best(candidate) => {
                    self.classes[index].push(candidate.row.clone());
                    self.rows.push(candidate.row);
                    self.audit = Some(candidate.audit);
                    if candidate.feasible {
                        return Ok(StopReason::Feasible);
                    }
                }
                Successor::Missing => return Ok(StopReason::NoSuccessor),
                Successor::BudgetExhausted => return Ok(StopReason::EvaluationLimit),
            }
        }
        Ok(StopReason::SyntheticLimit)
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "search_k_pseudonymous_release",
        parameters: &[
            parameter("rows", || annotation("tuple[dict[str, str | int | float | bool | None], ...]")),
            parameter("classes", || annotation("list[list[dict[str, str | int | float | bool | None]]]")),
            parameter("supports", || annotation("list[tuple[str, tuple[str, ...], int | None, float | None]]")),
            parameter("max_synthetic_rows", || annotation("int")),
            parameter("max_state_evaluations", || annotation("int")),
            parameter("k", || annotation("int")),
            parameter("weights", || annotation("tuple[float, float, float]")),
            parameter("assess_candidate", || annotation("typing.Callable[[tuple[dict[str, str | int | float | bool | None], ...]], tuple[bool, float, object]]")),
            parameter("canonical_value", || annotation("typing.Callable[[str | int | float | bool | None], str]")),
            parameter("canonical_row_key", || annotation("typing.Callable[[dict[str, str | int | float | bool | None]], bytes]")),
        ],
        r#return: || annotation("tuple[tuple[dict[str, str | int | float | bool | None], ...], object | None, int, str]"),
        doc: "Run the bounded release repair search and score candidates against the host predicate.",
        ..FUNCTION_STUB
    }
}

type SearchResult<'py> = (Bound<'py, PyTuple>, Option<Py<PyAny>>, usize, &'static str);

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(crate) fn search_k_pseudonymous_release<'py>(
    rows: Bound<'py, PyTuple>,
    classes: Vec<Rows<'py>>,
    supports: Vec<SensitiveSupport<'py>>,
    max_synthetic_rows: usize,
    max_state_evaluations: usize,
    k: Bound<'py, PyInt>,
    weights: (f64, f64, f64),
    assess_candidate: Bound<'py, PyAny>,
    canonical_value: Bound<'py, PyAny>,
    canonical_row_key: Bound<'py, PyAny>,
) -> PyResult<SearchResult<'py>> {
    if max_state_evaluations == 0 || supports.iter().any(|(_, values, _, _)| values.is_empty()) {
        return Err(validation_error("Invalid privacy search budget or support"));
    }
    let py = rows.py();
    let state_rows = rows.extract()?;
    let attributes = supports
        .into_iter()
        .map(
            |(name, allowed_values, l_diversity, t_closeness)| SensitiveAttribute {
                name,
                allowed_values,
                l_diversity,
                t_closeness,
                reference: OnceCell::new(),
            },
        )
        .collect();
    let policy = SearchPolicy {
        attributes,
        max_evaluations: max_state_evaluations,
        metrics: RepairMetrics {
            k,
            weights,
            reference_rows: rows,
            canonical_value,
            sum: py.import("builtins")?.getattr("sum")?,
        },
        assess: assess_candidate,
        canonical_key: canonical_row_key,
    };
    let mut state = SearchState {
        rows: state_rows,
        classes,
        audit: None,
        evaluations: 1,
    };
    let reason = state.run(&policy, max_synthetic_rows)?;
    let rows = PyTuple::new(py, state.rows)?;
    Ok((rows, state.audit, state.evaluations, reason.token()))
}
