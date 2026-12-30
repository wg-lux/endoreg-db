use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::{PyFloat, PyInt, PyList, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

fn normalized_token<'py>(value: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    Ok(value
        .call_method0("strip")?
        .call_method0("lower")?
        .cast_into()?)
}

/// Recognize production from the explicit environment or the selected settings module.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn is_production_runtime(
    settings_module: &Bound<'_, PyString>,
    environment: &Bound<'_, PyString>,
) -> PyResult<bool> {
    Ok(normalized_token(environment)?.as_any().eq("production")?
        || settings_module
            .call_method0("strip")?
            .call_method1("endswith", ((".prod", ".settings_prod"),))?
            .is_truthy()?)
}

/// Split configured list values, preserving Python whitespace and separator semantics.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_environment_list<'py>(
    value: &Bound<'py, PyString>,
    separator: &Bound<'py, PyString>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let entries = value
        .call_method1("split", (separator,))?
        .cast_into::<PyList>()?;
    let mut parsed = Vec::with_capacity(entries.len());
    for entry in entries.iter() {
        let token = entry.call_method0("strip")?.cast_into::<PyString>()?;
        if token.is_truthy()? {
            parsed.push(token);
        }
    }
    Ok(parsed)
}

/// Admit the configured proxy HTTPS header and normalize its accepted aliases.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_secure_proxy_ssl_header(
    name: &Bound<'_, PyString>,
    value: &Bound<'_, PyString>,
    keys: (String, String),
) -> PyResult<Option<(&'static str, &'static str)>> {
    let (name_key, value_key) = keys;
    let name = name.call_method0("strip")?;
    let value = value.call_method0("strip")?;
    match (name.is_truthy()?, value.is_truthy()?) {
        (false, false) => return Ok(None),
        (true, true) => (),
        _ => {
            return Err(validation_error(format!(
                "{name_key} and {value_key} must be set together"
            )));
        }
    }
    let header = name
        .call_method0("upper")?
        .call_method1("replace", ("-", "_"))?;
    if !header.eq("HTTP_X_FORWARDED_PROTO")? && !header.eq("X_FORWARDED_PROTO")? {
        return Err(validation_error(format!(
            "{name_key} must be HTTP_X_FORWARDED_PROTO"
        )));
    }
    if !value.call_method0("lower")?.eq("https")? {
        return Err(validation_error(format!("{value_key} must be https")));
    }
    Ok(Some(("HTTP_X_FORWARDED_PROTO", "https")))
}

/// Parse the eight supported boolean spellings using Python's Unicode whitespace rules.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_environment_bool(value: &Bound<'_, PyString>) -> PyResult<Option<bool>> {
    let token = normalized_token(value)?;
    match token.to_str() {
        Ok("1" | "true" | "yes" | "on") => Ok(Some(true)),
        Ok("0" | "false" | "no" | "off") => Ok(Some(false)),
        Ok(_) => Ok(None),
        Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(value.py()) => Ok(None),
        Err(error) => Err(error),
    }
}

/// Return the index of the first matching configured choice.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn find_environment_choice<'py>(
    value: &Bound<'py, PyString>,
    choices: Vec<Bound<'py, PyString>>,
) -> PyResult<Option<usize>> {
    let token = normalized_token(value)?;
    for (index, choice) in choices.into_iter().enumerate() {
        if PyAnyMethods::eq(token.as_any(), choice.call_method0("lower")?)? {
            return Ok(Some(index));
        }
    }
    Ok(None)
}

inventory::submit! {
    PyFunctionInfo {
        name: "parse_environment_int",
        parameters: &[
            parameter("value", || annotation("str | None")),
            parameter("default", || annotation("int")),
            parameter("minimum", || annotation("int | None")),
        ],
        r#return: <Option<Bound<'_, PyInt>> as PyStubType>::type_output,
        doc: "Parse a Python integer and reject values below the configured minimum.",
        ..FUNCTION_STUB
    }
}

/// Parse a Python integer and reject values below the configured minimum.
#[pyfunction(signature = (value, default, minimum))]
pub(crate) fn parse_environment_int<'py>(
    py: Python<'py>,
    value: Option<&Bound<'py, PyString>>,
    default: Bound<'py, PyInt>,
    minimum: Option<&Bound<'py, PyInt>>,
) -> PyResult<Option<Bound<'py, PyInt>>> {
    let parsed = match value {
        Some(value) => py
            .get_type::<PyInt>()
            .call1((value.call_method0("strip")?,))?
            .cast_into()?,
        None => default,
    };
    if let Some(minimum) = minimum {
        if parsed.lt(minimum)? {
            return Ok(None);
        }
    }
    Ok(Some(parsed))
}

/// Parse a Python float and return it only when finite.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_environment_float(value: &Bound<'_, PyString>) -> PyResult<Option<f64>> {
    let parsed = value
        .py()
        .get_type::<PyFloat>()
        .call1((value.call_method0("strip")?,))?
        .cast_into::<PyFloat>()?
        .value();
    Ok(parsed.is_finite().then_some(parsed))
}

/// Classify the configured defaults for the Celery runtime profile.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn celery_strict_default<'py>(
    settings_module: &Bound<'py, PyString>,
    deployment_role: &Bound<'py, PyString>,
) -> PyResult<bool> {
    let role = normalized_token(deployment_role)?;
    let production = settings_module
        .call_method0("strip")?
        .call_method1("endswith", (".prod",))?
        .extract::<bool>()?;
    Ok(production
        || PyAnyMethods::eq(role.as_any(), "central_hub")?
        || PyAnyMethods::eq(role.as_any(), "local_study_server")?)
}

/// Classify the normalized broker scheme without interpreting the authority.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn celery_broker_has_secure_scheme(broker_url: &Bound<'_, PyString>) -> PyResult<bool> {
    let scheme = broker_url
        .call_method1("split", (":", 1))?
        .get_item(0)?
        .cast_into::<PyString>()?;
    let normalized_scheme = normalized_token(&scheme)?;
    Ok(PyAnyMethods::eq(normalized_scheme.as_any(), "amqps")?
        || PyAnyMethods::eq(normalized_scheme.as_any(), "rediss")?)
}

enum CeleryBrokerDecision {
    Allow,
    MissingBroker,
    InvalidConfirmation,
    SecureTransportRequired,
}

impl CeleryBrokerDecision {
    const fn token(self) -> &'static str {
        match self {
            Self::Allow => "allow",
            Self::MissingBroker => "missing_broker",
            Self::InvalidConfirmation => "invalid_confirmation",
            Self::SecureTransportRequired => "secure_transport_required",
        }
    }
}

fn decide_celery_broker_transport<'py>(
    broker_url: &Bound<'py, PyString>,
    require_broker: bool,
    require_secure_transport: bool,
    raw_confirmation: Option<&Bound<'py, PyString>>,
) -> PyResult<CeleryBrokerDecision> {
    let broker_url = broker_url.call_method0("strip")?.cast_into::<PyString>()?;
    if broker_url.is_empty()? {
        return Ok(if require_broker {
            CeleryBrokerDecision::MissingBroker
        } else {
            CeleryBrokerDecision::Allow
        });
    }
    if !require_secure_transport {
        return Ok(CeleryBrokerDecision::Allow);
    }
    if let Some(value) = raw_confirmation {
        match parse_environment_bool(value)? {
            Some(true) => return Ok(CeleryBrokerDecision::Allow),
            None => return Ok(CeleryBrokerDecision::InvalidConfirmation),
            Some(false) => (),
        }
    }
    Ok(if celery_broker_has_secure_scheme(&broker_url)? {
        CeleryBrokerDecision::Allow
    } else {
        CeleryBrokerDecision::SecureTransportRequired
    })
}

inventory::submit! {
    PyFunctionInfo {
        name: "assess_celery_broker_transport",
        parameters: &[
            parameter("broker_url", || annotation("str")),
            parameter("require_broker", || annotation("bool")),
            parameter("require_secure_transport", || annotation("bool")),
            parameter("raw_confirmation", || annotation("str | None")),
        ],
        r#return: || annotation("typing.Literal['allow', 'missing_broker', 'invalid_confirmation', 'secure_transport_required']"),
        doc: "Apply required broker and secure transport policy in operator error order.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (broker_url, require_broker, require_secure_transport, raw_confirmation))]
pub(crate) fn assess_celery_broker_transport<'py>(
    broker_url: &Bound<'py, PyString>,
    require_broker: bool,
    require_secure_transport: bool,
    raw_confirmation: Option<&Bound<'py, PyString>>,
) -> PyResult<&'static str> {
    decide_celery_broker_transport(
        broker_url,
        require_broker,
        require_secure_transport,
        raw_confirmation,
    )
    .map(CeleryBrokerDecision::token)
}
