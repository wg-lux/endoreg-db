//! Typed native failures and the Python exception classes they raise.
//!
//! Every class subclasses the built-in exception the binding raised before the
//! taxonomy existed, so existing `except ValueError` and `except RuntimeError`
//! clauses keep working while new callers can catch the specific failure.
//! Messages copied verbatim from CPython built-ins (for example "list index out
//! of range") deliberately keep their built-in class and do not use this module.
use pyo3::exceptions::{PyOSError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use pyo3::PyErrArguments;
use std::fmt;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

pyo3_stub_gen::create_exception!(
    endoreg_rust_backend,
    NativeValidationError,
    PyValueError,
    "A caller-supplied argument violates a native input invariant."
);
pyo3_stub_gen::create_exception!(
    endoreg_rust_backend,
    NativeIntegrityError,
    PyValueError,
    "Persisted encrypted media is malformed, truncated or fails authentication."
);
pyo3_stub_gen::create_exception!(
    endoreg_rust_backend,
    NativeStateTransitionError,
    PyValueError,
    "A native state machine rejected the requested transition, including one naming a status the machine does not know."
);
pyo3_stub_gen::create_exception!(
    endoreg_rust_backend,
    NativeTimelineError,
    PyValueError,
    "Presentation timestamps, frame coordinates or clock alignment violate a timeline invariant."
);
pyo3_stub_gen::create_exception!(
    endoreg_rust_backend,
    NativeInvariantError,
    PyRuntimeError,
    "An internal native invariant was broken; this is a defect, never a caller error."
);

/// Expose the native exception classes on the extension module.
pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = module.py();
    module.add(
        "NativeValidationError",
        py.get_type_bound::<NativeValidationError>(),
    )?;
    module.add(
        "NativeIntegrityError",
        py.get_type_bound::<NativeIntegrityError>(),
    )?;
    module.add(
        "NativeStateTransitionError",
        py.get_type_bound::<NativeStateTransitionError>(),
    )?;
    module.add(
        "NativeTimelineError",
        py.get_type_bound::<NativeTimelineError>(),
    )?;
    module.add(
        "NativeInvariantError",
        py.get_type_bound::<NativeInvariantError>(),
    )?;
    Ok(())
}

/// Exhaustive failure taxonomy shared by pure Rust code and the bindings.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ErrorKind {
    Validation,
    Integrity,
    StateTransition,
    Timeline,
    Invariant,
}

impl ErrorKind {
    /// Raise this kind with the given exception arguments, preserving their shape.
    pub(crate) fn py_err<A>(self, args: A) -> PyErr
    where
        A: PyErrArguments + Send + Sync + 'static,
    {
        match self {
            Self::Validation => NativeValidationError::new_err(args),
            Self::Integrity => NativeIntegrityError::new_err(args),
            Self::StateTransition => NativeStateTransitionError::new_err(args),
            Self::Timeline => NativeTimelineError::new_err(args),
            Self::Invariant => NativeInvariantError::new_err(args),
        }
    }
}

/// A failure that stays native (no GIL, no Python objects) until a binding returns.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct NativeError {
    pub(crate) kind: ErrorKind,
    pub(crate) message: String,
}

impl NativeError {
    pub(crate) fn validation(message: String) -> Self {
        Self {
            kind: ErrorKind::Validation,
            message,
        }
    }

    pub(crate) fn timeline(message: String) -> Self {
        Self {
            kind: ErrorKind::Timeline,
            message,
        }
    }

    pub(crate) fn invariant(message: String) -> Self {
        Self {
            kind: ErrorKind::Invariant,
            message,
        }
    }
}

impl fmt::Display for NativeError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.message)
    }
}

impl std::error::Error for NativeError {}

impl From<NativeError> for PyErr {
    fn from(error: NativeError) -> Self {
        error.kind.py_err(error.message)
    }
}

pub(crate) fn validation_error<A>(args: A) -> PyErr
where
    A: PyErrArguments + Send + Sync + 'static,
{
    ErrorKind::Validation.py_err(args)
}

pub(crate) fn integrity_error<A>(args: A) -> PyErr
where
    A: PyErrArguments + Send + Sync + 'static,
{
    ErrorKind::Integrity.py_err(args)
}

pub(crate) fn state_transition_error<A>(args: A) -> PyErr
where
    A: PyErrArguments + Send + Sync + 'static,
{
    ErrorKind::StateTransition.py_err(args)
}

pub(crate) fn timeline_error<A>(args: A) -> PyErr
where
    A: PyErrArguments + Send + Sync + 'static,
{
    ErrorKind::Timeline.py_err(args)
}

pub(crate) fn map_io_error(err: std::io::Error) -> PyErr {
    err.into()
}

pub(crate) fn map_path_io_error(py: Python<'_>, error: io::Error, path: &Path) -> PyErr {
    let Some(number) = error.raw_os_error() else {
        return map_io_error(error);
    };
    let details = || -> PyResult<_> {
        let os = py.import_bound("os")?;
        let message = os.call_method1("strerror", (number,))?;
        let bytes = PyBytes::new_bound(py, path.as_os_str().as_bytes());
        let filename = os.call_method1("fsdecode", (bytes,))?;
        Ok((number, message.unbind(), filename.unbind()))
    };
    details().map_or_else(|error| error, PyOSError::new_err)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pyo3::exceptions::{PyRuntimeError, PyValueError};

    #[test]
    fn every_kind_raises_its_class_and_keeps_the_builtin_base() {
        pyo3::prepare_freethreaded_python();
        Python::with_gil(|py| {
            let cases = [
                (
                    ErrorKind::Validation,
                    py.get_type_bound::<NativeValidationError>(),
                ),
                (
                    ErrorKind::Integrity,
                    py.get_type_bound::<NativeIntegrityError>(),
                ),
                (
                    ErrorKind::StateTransition,
                    py.get_type_bound::<NativeStateTransitionError>(),
                ),
                (
                    ErrorKind::Timeline,
                    py.get_type_bound::<NativeTimelineError>(),
                ),
                (
                    ErrorKind::Invariant,
                    py.get_type_bound::<NativeInvariantError>(),
                ),
            ];
            for (kind, class) in cases {
                let error = PyErr::from(NativeError {
                    kind,
                    message: "boom".to_owned(),
                });
                assert!(error.get_type_bound(py).is(&class), "{kind:?}");
                assert_eq!(error.value_bound(py).to_string(), "boom");
                let builtin = if kind == ErrorKind::Invariant {
                    error.is_instance_of::<PyRuntimeError>(py)
                } else {
                    error.is_instance_of::<PyValueError>(py)
                };
                assert!(builtin, "{kind:?} lost its built-in base class");
            }
        });
    }

    #[test]
    fn tuple_arguments_keep_their_shape() {
        pyo3::prepare_freethreaded_python();
        Python::with_gil(|py| {
            let error = integrity_error(("code", "diagnostics"));
            let args = error.value_bound(py).getattr("args").unwrap();
            assert_eq!(args.len().unwrap(), 2);
        });
    }
}
