use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "deployment_package_conflicts",
        parameters: &[
            parameter("records", || annotation("collections.abc.Iterable[tuple[tuple[str, str, int | None], object, tuple[str, str] | None]]")),
            parameter("site_center_key", || annotation("str")),
            parameter("site_name", || annotation("str")),
        ],
        r#return: || annotation("list[str]"),
        doc: "Report conflicting catalogue definitions and site identities in package order.",
        ..FUNCTION_STUB
    }
}

type CenterFields<'py> = (Bound<'py, PyString>, Bound<'py, PyString>);
type CatalogueRecord<'py> = (
    Bound<'py, PyTuple>,
    Bound<'py, PyAny>,
    Option<CenterFields<'py>>,
);

#[pyfunction]
pub(crate) fn deployment_package_conflicts<'py>(
    records: &Bound<'py, PyAny>,
    site_center_key: &Bound<'py, PyString>,
    site_name: &Bound<'py, PyString>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let py = records.py();
    // Shared contract values retain their Python equality and integer identity semantics.
    let previous_records = PyDict::new(py);
    let mut conflicts = Vec::new();

    for item in records.try_iter()? {
        let (identity, record, center) = item?.extract::<CatalogueRecord<'py>>()?;
        if let Some(previous) = previous_records.get_item(&identity)? {
            if previous.ne(&record)? {
                conflicts.push(
                    PyString::new(py, "incompatible package definitions: {}/{}")
                        .call_method1("format", (identity.get_item(0)?, identity.get_item(1)?))?
                        .cast_into()?,
                );
            }
        }
        previous_records.set_item(identity, record)?;

        if let Some((center_key, center_name)) = center {
            let same_key = PyAnyMethods::eq(center_key.as_any(), site_center_key)?;
            let same_name = PyAnyMethods::eq(center_name.as_any(), site_name)?;
            if same_key && !same_name {
                conflicts.push(PyString::new(
                    py,
                    "site conflicts with a reference package center name",
                ));
            }
            if same_name && !same_key {
                conflicts.push(PyString::new(
                    py,
                    "site name belongs to a different package center key",
                ));
            }
        }
    }
    Ok(conflicts)
}

inventory::submit! {
    PyFunctionInfo {
        name: "finish_deployment_plan",
        parameters: &[
            parameter("conflicts", || annotation("list[str]")),
            parameter("existing_center_name", || annotation("str | None")),
            parameter("site_name", || annotation("str")),
            parameter("conflicting_name_exists", || annotation("bool")),
            parameter("default_center_matches", || annotation("bool")),
            parameter("catalogue_importable", || annotation("list[bool]")),
            parameter("template_activation_requested", || annotation("list[bool]")),
        ],
        r#return: || annotation("tuple[typing.Literal['create', 'reuse', 'conflict'], typing.Literal['select', 'reuse'], list[str], bool, typing.Literal['select', 'unchanged']]"),
        doc: "Combine existing site facts, catalogue conflicts and activation requests into deployment decisions.",
        ..FUNCTION_STUB
    }
}

type DeploymentDecisions<'py> = (
    &'static str,
    &'static str,
    Vec<Bound<'py, PyString>>,
    bool,
    &'static str,
);

#[pyfunction(signature = (conflicts, existing_center_name, site_name, conflicting_name_exists, default_center_matches, catalogue_importable, template_activation_requested))]
pub(crate) fn finish_deployment_plan<'py>(
    mut conflicts: Vec<Bound<'py, PyString>>,
    existing_center_name: Option<&Bound<'py, PyString>>,
    site_name: &Bound<'py, PyString>,
    conflicting_name_exists: bool,
    default_center_matches: bool,
    catalogue_importable: Vec<bool>,
    template_activation_requested: Vec<bool>,
) -> PyResult<DeploymentDecisions<'py>> {
    let py = site_name.py();
    let mut site_action = match existing_center_name {
        None => "create",
        Some(center_name) if center_name.as_any().ne(site_name)? => {
            conflicts.push(PyString::new(
                py,
                "existing center_key has a different name",
            ));
            "conflict"
        }
        Some(_) => "reuse",
    };
    if conflicting_name_exists {
        conflicts.push(PyString::new(
            py,
            "site name has an ambiguous or different center identity",
        ));
        site_action = "conflict";
    }
    let default_action = if default_center_matches {
        "reuse"
    } else {
        "select"
    };
    let can_apply = conflicts.is_empty() && catalogue_importable.into_iter().all(|allowed| allowed);
    let activation = if template_activation_requested
        .into_iter()
        .any(|activate| activate)
    {
        "select"
    } else {
        "unchanged"
    };
    Ok((
        site_action,
        default_action,
        conflicts,
        can_apply,
        activation,
    ))
}
