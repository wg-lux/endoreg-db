use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyByteArray, PyBytes, PyDict, PyList, PySet, PyString, PyTuple, PyType};
use pyo3_stub_gen::{derive::gen_stub_pyfunction, PyStubType, TypeInfo};

pub(crate) struct LegacyTemporalOptions(Py<PyDict>);

impl IntoPy<PyObject> for LegacyTemporalOptions {
    fn into_py(self, _py: Python<'_>) -> PyObject {
        self.0.into_any()
    }
}

impl PyStubType for LegacyTemporalOptions {
    fn type_output() -> TypeInfo {
        TypeInfo::builtin("dict[str, str | float | bool | dict[str, object]]")
    }
}

fn config_error(error_type: &Bound<'_, PyType>, message: impl Into<String>) -> PyErr {
    PyErr::from_type_bound(error_type.clone(), (message.into(),))
}

fn omitted(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(value.is_none() || value.eq("")?)
}

fn normalized_string<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    value.call_method0("strip")?.call_method0("lower")
}

fn strict_bool(
    value: &Bound<'_, PyAny>,
    name: &str,
    error_type: &Bound<'_, PyType>,
) -> PyResult<bool> {
    if value.is_instance_of::<PyBool>() {
        return value.extract();
    }
    if value.is_instance_of::<PyString>() {
        let normalized = normalized_string(value)?;
        let truthy = PySet::new_bound(value.py(), &["1", "true", "yes", "y", "on"])?;
        let falsy = PySet::new_bound(value.py(), &["0", "false", "no", "n", "off"])?;
        if truthy.contains(&normalized)? {
            return Ok(true);
        }
        if falsy.contains(&normalized)? {
            return Ok(false);
        }
    }
    Err(config_error(
        error_type,
        format!("{name} must be a boolean."),
    ))
}

fn numeric_error(error_type: &Bound<'_, PyType>, name: &Bound<'_, PyAny>, suffix: &str) -> PyErr {
    let result = name.call_method1("__add__", (suffix,));
    match result {
        Ok(message) => PyErr::from_type_bound(error_type.clone(), (message.unbind(),)),
        Err(error) => error,
    }
}

fn parse_float(
    value: &Bound<'_, PyAny>,
    name: &Bound<'_, PyAny>,
    default: Option<f64>,
    error_type: &Bound<'_, PyType>,
) -> PyResult<f64> {
    if omitted(value)? {
        return default.ok_or_else(|| numeric_error(error_type, name, " is required."));
    }
    let py = value.py();
    let conversion = py.get_type_bound::<pyo3::types::PyFloat>().call1((value,));
    let numeric: f64 = match conversion {
        Ok(numeric) => numeric.extract()?,
        Err(cause)
            if cause.is_instance_of::<PyTypeError>(py)
                || cause.is_instance_of::<PyValueError>(py) =>
        {
            let error = numeric_error(error_type, name, " must be numeric.");
            error.set_cause(py, Some(cause));
            return Err(error);
        }
        Err(error) => return Err(error),
    };
    if !numeric.is_finite() {
        return Err(numeric_error(error_type, name, " must be finite."));
    }
    Ok(numeric)
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn coerce_temporal_option_float(
    value: &Bound<'_, PyAny>,
    name: &str,
    default: f64,
    error_type: &Bound<'_, PyType>,
) -> PyResult<f64> {
    parse_float(
        value,
        PyString::new_bound(value.py(), name).as_any(),
        Some(default),
        error_type,
    )
}

fn nonnegative(
    value: &Bound<'_, PyAny>,
    name: &str,
    default: f64,
    error_type: &Bound<'_, PyType>,
) -> PyResult<f64> {
    let number = coerce_temporal_option_float(value, name, default, error_type)?;
    if number < 0.0 {
        return Err(config_error(
            error_type,
            format!("{name} must be non-negative."),
        ));
    }
    Ok(number)
}

fn probability(
    value: &Bound<'_, PyAny>,
    name: &Bound<'_, PyAny>,
    error_type: &Bound<'_, PyType>,
) -> PyResult<f64> {
    let number = parse_float(value, name, None, error_type)?;
    if !(0.0..=1.0).contains(&number) {
        return Err(numeric_error(error_type, name, " must be between 0 and 1."));
    }
    Ok(number)
}

fn probability_entry(entry: Bound<'_, PyAny>) -> PyResult<(Bound<'_, PyAny>, Bound<'_, PyAny>)> {
    if let Ok(pair) = entry.downcast::<PyTuple>() {
        if pair.len() == 2 {
            return Ok((pair.get_item(0)?, pair.get_item(1)?));
        }
    }
    let mut items = entry.iter()?;
    let key = items
        .next()
        .transpose()?
        .ok_or_else(|| PyValueError::new_err("not enough values to unpack (expected 2, got 0)"))?;
    let value = items
        .next()
        .transpose()?
        .ok_or_else(|| PyValueError::new_err("not enough values to unpack (expected 2, got 1)"))?;
    if items.next().transpose()?.is_some() {
        return Err(PyValueError::new_err(
            "too many values to unpack (expected 2)",
        ));
    }
    Ok((key, value))
}

fn probability_option<'py>(
    value: &Bound<'py, PyAny>,
    name: &str,
    mapping_type: &Bound<'py, PyAny>,
    sequence_type: &Bound<'py, PyAny>,
    error_type: &Bound<'py, PyType>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = value.py();
    if omitted(value)? {
        return Ok(py.None().into_bound(py));
    }
    if value.is_instance(mapping_type)? {
        let result = PyDict::new_bound(py);
        for entry in value.call_method0("items")?.iter()? {
            let (key, item) = probability_entry(entry?)?;
            if !key.is_instance_of::<PyString>() {
                return Err(config_error(
                    error_type,
                    format!("{name} keys must be strings."),
                ));
            }
            let field =
                PyString::new_bound(py, &format!("{name}.{{}}")).call_method1("format", (&key,))?;
            result.set_item(key, probability(&item, &field, error_type)?)?;
        }
        return Ok(result.into_any());
    }
    if value.is_instance(sequence_type)?
        && !value.is_instance_of::<PyString>()
        && !value.is_instance_of::<PyBytes>()
        && !value.is_instance_of::<PyByteArray>()
    {
        let result = PyList::empty_bound(py);
        for (index, item) in value.iter()?.enumerate() {
            let field = PyString::new_bound(py, &format!("{name}[{index}]"));
            result.append(probability(&item?, field.as_any(), error_type)?)?;
        }
        return Ok(result.into_any());
    }
    Ok(
        probability(value, PyString::new_bound(py, name).as_any(), error_type)?
            .into_py(py)
            .into_bound(py),
    )
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn normalize_legacy_temporal_options<'py>(
    raw: &Bound<'py, PyAny>,
    option_keys: &Bound<'py, PyAny>,
    supported_models: &Bound<'py, PyAny>,
    error_type: &Bound<'py, PyType>,
) -> PyResult<LegacyTemporalOptions> {
    let py = raw.py();
    let builtins = py.import_bound("builtins")?;
    for key in raw.iter()? {
        if !key?.is_instance_of::<PyString>() {
            return Err(config_error(
                error_type,
                "temporal option keys must be strings.",
            ));
        }
    }
    let keys = py.get_type_bound::<PySet>().call1((raw,))?;
    let unknown = keys.call_method1("difference", (option_keys,))?;
    let sorted = builtins.getattr("sorted")?;
    if unknown.is_truthy()? {
        let joined =
            PyString::new_bound(py, ", ").call_method1("join", (sorted.call1((unknown,))?,))?;
        let message = PyString::new_bound(py, "unknown temporal options: ")
            .call_method1("__add__", (joined,))?;
        return Err(PyErr::from_type_bound(
            error_type.clone(),
            (message.unbind(),),
        ));
    }

    let model = if raw.contains("temporal_model")? {
        normalized_string(raw.get_item("temporal_model")?.str()?.as_any())?
    } else {
        PyString::new_bound(py, "hysteresis").into_any()
    };
    if !supported_models.contains(&model)? {
        let supported = PyString::new_bound(py, ", ")
            .call_method1("join", (sorted.call1((supported_models,))?,))?
            .extract::<String>()?;
        return Err(config_error(
            error_type,
            format!("temporal_model must be one of: {supported}."),
        ));
    }

    let smoothing_key = "temporal_smoothing_enabled";
    let smoothing = if raw.contains(smoothing_key)? {
        strict_bool(&raw.get_item(smoothing_key)?, smoothing_key, error_type)?
    } else {
        true
    };
    let canonical = PyDict::new_bound(py);
    canonical.set_item("coordinate_basis", "presentation_timestamps")?;
    for (name, default) in [
        ("min_length_seconds", 1.0),
        ("max_gap_seconds", 0.0),
        ("smoothing_window_seconds", 1.0),
    ] {
        let seconds = nonnegative(
            &raw.call_method1("get", (name,))?,
            name,
            default,
            error_type,
        )?;
        canonical.set_item(
            name,
            if name == "smoothing_window_seconds" && !smoothing {
                0.0
            } else {
                seconds
            },
        )?;
    }
    canonical.set_item(smoothing_key, smoothing)?;

    let lx_options = PyDict::new_bound(py);
    lx_options.set_item("temporal_model", model)?;
    lx_options.set_item("include_score_vectors", false)?;
    lx_options.set_item("min_length", 1)?;
    lx_options.set_item("max_gap", 0)?;
    lx_options.set_item("smoothing_window", 1)?;
    let abc = py.import_bound("collections.abc")?;
    let mapping = abc.getattr("Mapping")?;
    let sequence = abc.getattr("Sequence")?;
    let parse_probability = |value: &Bound<'py, PyAny>, name: &str| {
        probability_option(value, name, &mapping, &sequence, error_type)
    };

    let threshold = parse_probability(&raw.call_method1("get", ("threshold", 0.5))?, "threshold")?;
    if threshold.is_instance_of::<PyDict>() || threshold.is_instance_of::<PyList>() {
        lx_options.set_item("threshold", 0.5)?;
        lx_options.set_item("thresholds", threshold)?;
    } else if threshold.is_none() {
        lx_options.set_item("threshold", 0.5)?;
    } else {
        lx_options.set_item("threshold", threshold)?;
    }
    let thresholds = parse_probability(&raw.call_method1("get", ("thresholds",))?, "thresholds")?;
    if !thresholds.is_none() {
        lx_options.set_item("thresholds", thresholds)?;
    }
    let low_threshold = parse_probability(
        &raw.call_method1("get", ("low_threshold",))?,
        "low_threshold",
    )?;
    if low_threshold.is_instance_of::<PyDict>() || low_threshold.is_instance_of::<PyList>() {
        lx_options.set_item("low_thresholds", low_threshold)?;
    } else if !low_threshold.is_none() {
        lx_options.set_item("low_threshold", low_threshold)?;
    }
    let low_thresholds = parse_probability(
        &raw.call_method1("get", ("low_thresholds",))?,
        "low_thresholds",
    )?;
    if !low_thresholds.is_none() {
        lx_options.set_item("low_thresholds", low_thresholds)?;
    }

    for name in [
        "markov_stay_probability",
        "markov_enter_probability",
        "markov_label_priors",
        "markov_diffusion_target",
        "state_stay_probability",
    ] {
        if raw.contains(name)? {
            lx_options.set_item(name, parse_probability(&raw.get_item(name)?, name)?)?;
        }
    }
    let sensitivity_key = "markov_change_sensitivity";
    if raw.contains(sensitivity_key)? {
        let sensitivity = nonnegative(
            &raw.get_item(sensitivity_key)?,
            sensitivity_key,
            0.0,
            error_type,
        )?;
        lx_options.set_item(sensitivity_key, sensitivity)?;
    }
    for name in ["change_scores", "transition_matrix", "initial_distribution"] {
        if raw.contains(name)? {
            lx_options.set_item(name, raw.get_item(name)?)?;
        }
    }
    let uncertainty_key = "include_uncertainty";
    if raw.contains(uncertainty_key)? {
        lx_options.set_item(
            uncertainty_key,
            strict_bool(&raw.get_item(uncertainty_key)?, uncertainty_key, error_type)?,
        )?;
    }
    canonical.set_item("lx_options", lx_options)?;
    Ok(LegacyTemporalOptions(canonical.unbind()))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn temporal_reservation_action(
    status: &str,
    same_intent: bool,
) -> PyResult<Option<&'static str>> {
    if !same_intent {
        return Err(crate::errors::validation_error(
            "Automatic prediction intent changed after reservation.",
        ));
    }
    Ok(match status {
        "success" => Some("completed"),
        "running" => Some("already_queued"),
        "pending" => Some("redispatch"),
        _ => None,
    })
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn temporal_rebuild_blocker(
    outside: Vec<bool>,
    automatic: bool,
) -> (Option<usize>, bool) {
    if let Some(i) = outside.iter().position(|v| !*v) {
        return (Some(i), true);
    }
    ((!outside.is_empty()).then_some(0), automatic)
}
