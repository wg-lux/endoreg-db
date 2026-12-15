use std::collections::{BTreeMap, HashMap};

use pyo3::prelude::*;
use pyo3_stub_gen::derive::{gen_stub_pyclass, gen_stub_pymethods};

/// Release bindings used to rewrite the references in a portable study bundle.
#[gen_stub_pyclass]
#[pyclass]
pub(crate) struct StudyReleaseProjection {
    releases: BTreeMap<String, BTreeMap<String, String>>,
}

impl StudyReleaseProjection {
    fn lookup(&self, module: &str, version: &str) -> Option<&str> {
        self.releases
            .get(module)?
            .get(version)
            .filter(|version| !version.is_empty())
            .map(String::as_str)
    }
}

#[gen_stub_pymethods]
#[pymethods]
impl StudyReleaseProjection {
    #[new]
    fn new(releases: Vec<(String, String, String)>) -> Self {
        let mut by_module = BTreeMap::<_, BTreeMap<_, _>>::new();
        for (module, version, destination) in releases {
            by_module
                .entry(module)
                .or_default()
                .insert(version, destination);
        }
        Self {
            releases: by_module,
        }
    }

    fn updated_version(&self, module: &str, version: &str) -> Option<&str> {
        self.lookup(module, version)
    }

    /// A converged requirement retains its initial position and its final source.
    fn project_requirements(
        &self,
        requirements: Vec<(String, String)>,
    ) -> Vec<(usize, Option<&str>)> {
        let mut positions = HashMap::with_capacity(requirements.len());
        let mut projected = Vec::new();
        for (index, (module, version)) in requirements.iter().enumerate() {
            let destination = self.lookup(module, version);
            let target = (module.as_str(), destination.unwrap_or(version));
            let position = *positions.entry(target).or_insert(projected.len());
            if position == projected.len() {
                projected.push((index, destination));
            } else {
                projected[position] = (index, destination);
            }
        }
        projected
    }

    fn ordered_releases(&self) -> Vec<(&str, &str, &str)> {
        self.releases
            .iter()
            .flat_map(|(module, versions)| {
                versions.iter().map(|(version, destination)| {
                    (module.as_str(), version.as_str(), destination.as_str())
                })
            })
            .collect()
    }
}

type InstalledSnapshot = Option<String>;
type ActiveRelease = Option<(String, bool)>;

/// Version precedence is supplied by the packaging.version parser.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn study_package_action(
    requested: &str,
    module: &str,
    installed: InstalledSnapshot,
    active: ActiveRelease,
) -> PyResult<&'static str> {
    match (installed, active) {
        (Some(id), _) if id == requested => Ok("exact"),
        (Some(_), _) => Err(crate::errors::validation_error(
            "Installed package differs from study exchange snapshot",
        )),
        (None, Some((name, true))) if name == module => Ok("substitute"),
        _ => Ok("missing"),
    }
}
