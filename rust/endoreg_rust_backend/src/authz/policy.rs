use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};
use pyo3_stub_gen::{inventory, type_info::PyFunctionInfo, TypeInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "authz_role_satisfies",
        args: &[],
        r#return: || TypeInfo::builtin("bool"),
        doc: "Apply the configured role entitlement and compatibility rules.",
        signature: Some("user_roles: set[str], needed: str, *, allow_generic: bool = True"),
        module: None,
    }
}

/// Apply role entitlement rules to the caller's role collection.
#[pyfunction]
#[pyo3(signature = (user_roles, needed, *, allow_generic=true))]
pub(crate) fn authz_role_satisfies(
    user_roles: &Bound<'_, PyAny>,
    needed: &Bound<'_, PyAny>,
    allow_generic: bool,
) -> PyResult<bool> {
    if !needed.is_truthy()? {
        return Ok(false);
    }
    if user_roles.contains(needed)? || (allow_generic && user_roles.contains("endoregdb_user")?) {
        return Ok(true);
    }
    if needed.call_method1("endswith", (":read",))?.is_truthy()? {
        if allow_generic
            && (user_roles.contains("data:read")? || user_roles.contains("data:write")?)
        {
            return Ok(true);
        }
        let base = needed.call_method1("rsplit", (":", 1))?.get_item(0)?;
        let write_role =
            PyString::new_bound(needed.py(), "{}:write").call_method1("format", (base,))?;
        return user_roles.contains(write_role);
    }
    Ok(allow_generic
        && needed.call_method1("endswith", (":write",))?.is_truthy()?
        && user_roles.contains("data:write")?)
}

inventory::submit! {
    PyFunctionInfo {
        name: "authz_select_needed_role",
        args: &[],
        r#return: || TypeInfo::builtin("str"),
        doc: "Resolve the per-route, resource, and global role policy in precedence order.",
        signature: Some("route_name: str, method: str, required_roles: dict[str, dict[str, str]], route_resource: dict[str, str], resource_roles: dict[str, dict[str, str]], default_roles: dict[str, str]"),
        module: None,
    }
}

/// Resolve roles in precedence order against the existing live policy tables.
#[pyfunction]
pub(crate) fn authz_select_needed_role<'py>(
    route_name: &Bound<'py, PyString>,
    method: &Bound<'py, PyString>,
    required_roles: &Bound<'py, PyAny>,
    route_resource: &Bound<'py, PyAny>,
    resource_roles: &Bound<'py, PyAny>,
    default_roles: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = route_name.py();
    let per_route = required_roles.call_method1("get", (route_name, PyDict::new_bound(py)))?;
    let explicit_role = per_route.call_method1("get", (method, ""))?;
    if explicit_role.is_truthy()? {
        return Ok(explicit_role);
    }

    let resource = route_resource.call_method1("get", (route_name,))?;
    if resource_roles.contains(&resource)? {
        let method = method.as_any();
        let op = if method.eq("GET")? || method.eq("HEAD")? || method.eq("OPTIONS")? {
            "read"
        } else {
            "write"
        };
        let role = resource_roles
            .get_item(&resource)?
            .call_method1("get", (op,))?;
        if role.is_truthy()? {
            return Ok(role);
        }
    }

    default_roles.call_method1("get", (method, ""))
}
