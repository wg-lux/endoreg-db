use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

inventory::submit! {
    PyFunctionInfo {
        name: "deployment_package_conflicts",
        args: &[
            ArgInfo {
                name: "records",
                r#type: || TypeInfo::with_module(
                    "collections.abc.Iterable[tuple[tuple[str, str, int | None], object, tuple[str, str] | None]]",
                    "collections.abc".into(),
                ),
            },
            ArgInfo { name: "site_center_key", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "site_name", r#type: || TypeInfo::builtin("str") },
        ],
        r#return: || TypeInfo::builtin("list[str]"),
        doc: "Report conflicting catalogue definitions and site identities in package order.",
        signature: None,
        module: None,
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
    let previous_records = PyDict::new_bound(py);
    let mut conflicts = Vec::new();

    for item in records.iter()? {
        let (identity, record, center) = item?.extract::<CatalogueRecord<'py>>()?;
        if let Some(previous) = previous_records.get_item(&identity)? {
            if previous.ne(&record)? {
                conflicts.push(
                    PyString::new_bound(py, "incompatible package definitions: {}/{}")
                        .call_method1("format", (identity.get_item(0)?, identity.get_item(1)?))?
                        .downcast_into()?,
                );
            }
        }
        previous_records.set_item(identity, record)?;

        if let Some((center_key, center_name)) = center {
            let same_key = PyAnyMethods::eq(center_key.as_any(), site_center_key)?;
            let same_name = PyAnyMethods::eq(center_name.as_any(), site_name)?;
            if same_key && !same_name {
                conflicts.push(PyString::new_bound(
                    py,
                    "site conflicts with a reference package center name",
                ));
            }
            if same_name && !same_key {
                conflicts.push(PyString::new_bound(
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
        args: &[],
        r#return: || TypeInfo::with_module(
            "tuple[typing.Literal['create', 'reuse', 'conflict'], typing.Literal['select', 'reuse'], list[str], bool, typing.Literal['select', 'unchanged']]",
            "typing".into(),
        ),
        doc: "Combine existing site facts, catalogue conflicts and activation requests into deployment decisions.",
        signature: Some("conflicts: list[str], existing_center_name: str | None, site_name: str, conflicting_name_exists: bool, default_center_matches: bool, catalogue_importable: list[bool], template_activation_requested: list[bool]"),
        module: None,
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
            conflicts.push(PyString::new_bound(
                py,
                "existing center_key has a different name",
            ));
            "conflict"
        }
        Some(_) => "reuse",
    };
    if conflicting_name_exists {
        conflicts.push(PyString::new_bound(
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
