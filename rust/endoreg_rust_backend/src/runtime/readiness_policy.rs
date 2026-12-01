use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::ffi::{CStr, CString, OsStr};
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

fn directory_issue_details(
    path: &[u8],
    has_access: impl Fn(&CStr, libc::c_int) -> bool,
) -> Vec<(&'static str, &'static str)> {
    let missing = ("missing", "Required directory does not exist");
    let Ok(c_path) = CString::new(path) else {
        return vec![missing];
    };
    let path = Path::new(OsStr::from_bytes(path));
    if !path.exists() {
        return vec![missing];
    }
    if !path.is_dir() {
        return vec![("not_dir", "Required path is not a directory")];
    }

    [
        (
            libc::R_OK,
            (
                "read_denied",
                "Missing read permission on required directory",
            ),
        ),
        (
            libc::W_OK,
            (
                "write_denied",
                "Missing write permission on required directory",
            ),
        ),
        (
            libc::X_OK,
            (
                "execute_denied",
                "Missing execute permission on required directory",
            ),
        ),
    ]
    .into_iter()
    .filter_map(|(mode, issue)| (!has_access(&c_path, mode)).then_some(issue))
    .collect()
}

/// Check an already resolved directory with the process's real-user access rules.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn runtime_directory_access_issues(
    py: Python<'_>,
    path: &Bound<'_, PyBytes>,
) -> Vec<(&'static str, &'static str)> {
    let path = path.as_bytes();
    py.allow_threads(|| {
        directory_issue_details(path, |path, mode| {
            // The C string is live for this read-only POSIX access check.
            unsafe { libc::access(path.as_ptr(), mode) == 0 }
        })
    })
}

/// Report protected-media mount and storage-confinement issues in operator order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn protected_media_readiness_issues<'py>(
    root: &Bound<'py, PyString>,
    protected_media_url: &Bound<'py, PyString>,
    media_url: &Bound<'py, PyString>,
    root_matches_storage: bool,
    root_within_storage: bool,
) -> PyResult<Vec<(&'static str, &'static str, Bound<'py, PyString>)>> {
    let mut issues = Vec::new();
    if !root_matches_storage {
        issues.push((
            "protected_media_root_mismatch",
            "Protected media root must equal canonical runtime storage.",
            root.clone(),
        ));
    }
    if !PyAnyMethods::eq(protected_media_url.as_any(), "/protected_media/")? {
        issues.push((
            "protected_media_url_invalid",
            "Protected media must be mounted at /protected_media/ for the LuxNix/Nginx contract.",
            protected_media_url.clone(),
        ));
    }
    if !media_url.is_empty()? {
        if media_url
            .call_method1("startswith", ("/media/",))?
            .is_truthy()?
        {
            issues.push((
                "media_url_public_mount",
                "Protected media must not be exposed under /media/.",
                media_url.clone(),
            ));
        }
        if !PyAnyMethods::eq(media_url.as_any(), protected_media_url)? {
            issues.push((
                "media_url_mismatch",
                "MEDIA_URL must match the protected media URL for protected payload delivery.",
                media_url.clone(),
            ));
        }
    }
    if !root_within_storage {
        issues.push((
            "protected_media_root_outside_storage_root",
            "Protected media root must remain inside canonical storage.",
            root.clone(),
        ));
    }
    Ok(issues)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn permission_failures_follow_read_write_execute_order() {
        let issues = directory_issue_details(b".", |_, _| false);
        assert_eq!(
            issues,
            [
                (
                    "read_denied",
                    "Missing read permission on required directory"
                ),
                (
                    "write_denied",
                    "Missing write permission on required directory"
                ),
                (
                    "execute_denied",
                    "Missing execute permission on required directory"
                ),
            ]
        );
    }
}
