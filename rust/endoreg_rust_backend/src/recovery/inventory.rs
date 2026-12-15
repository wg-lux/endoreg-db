//! Classify protected inventory from observations; never grant deletion by name.
use crate::errors::validation_error;
use crate::runtime::transient_staging_name::is_atomic_publication_staging_name;
use crate::state_token::state_tokens;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::{Component, Path};

state_tokens! {
    pub(crate) enum InventoryRole {
        Source => "source",
        Sidecar => "sidecar",
        Working => "working",
        Retained => "retained",
        Quarantine => "quarantine",
    }
}

state_tokens! {
    pub(crate) enum InventoryObservation {
        Unknown => "unknown",
        Absent => "absent",
        Regular => "regular",
        Symlink => "symlink",
        NonRegular => "non_regular",
    }
}

state_tokens! {
    pub(crate) enum CanonicalEvidence {
        Unverified => "unverified",
        UnreferencedDistinct => "unreferenced_distinct",
        AuthenticatedUnreferencedDistinct => "authenticated_unreferenced_distinct",
    }
}

state_tokens! {
    pub(crate) enum InventoryDisposition {
        Ignore => "ignore",
        RemovedAbsent => "removed_absent",
        Missing => "missing",
        PrimarySource => "primary_source",
        ExistingRegistered => "existing_registered",
        ExistingLegacy => "existing_legacy",
        Unsafe => "unsafe",
        Symlink => "symlink",
        NonRegular => "non_regular",
        OrphanTransient => "orphan_transient",
        UnreferencedGeneration => "unreferenced_generation",
    }
}

#[derive(Clone, Copy)]
pub(crate) struct InventoryFacts<'a, Root = Vec<u8>> {
    pub(crate) path: &'a [u8],
    pub(crate) runtime_root: &'a [u8],
    pub(crate) allowed_roots: &'a [Root],
    pub(crate) canonical_roots: &'a [Root],
    pub(crate) role: InventoryRole,
    pub(crate) registered: bool,
    pub(crate) removed: bool,
    pub(crate) observation: InventoryObservation,
    pub(crate) root_verified: bool,
    pub(crate) primary_source: bool,
    pub(crate) evidence: CanonicalEvidence,
}

fn absolute_path(bytes: &[u8]) -> Option<&Path> {
    let path = Path::new(OsStr::from_bytes(bytes));
    (path.is_absolute()
        && !bytes.contains(&0)
        && !path
            .components()
            .any(|part| matches!(part, Component::ParentDir)))
    .then_some(path)
}

fn below_inventory_root(path: &Path, runtime_root: &Path, roots: &[impl AsRef<[u8]>]) -> bool {
    roots.iter().any(|root| {
        absolute_path(root.as_ref()).is_some_and(|root| {
            root != runtime_root && root.starts_with(runtime_root) && path.starts_with(root)
        })
    })
}

fn canonical_disposition(
    path: &Path,
    facts: &InventoryFacts<'_, impl AsRef<[u8]>>,
) -> InventoryDisposition {
    use InventoryDisposition::*;

    if !facts.registered
        || facts.role != InventoryRole::Working
        || facts.observation != InventoryObservation::Regular
        || facts.primary_source
    {
        return Unsafe;
    }
    let Some(name) = path.file_name().map(OsStrExt::as_bytes) else {
        return Unsafe;
    };
    match facts.evidence {
        CanonicalEvidence::Unverified => Unsafe,
        _ if is_atomic_publication_staging_name(name) => OrphanTransient,
        CanonicalEvidence::AuthenticatedUnreferencedDistinct
            if matches!(
                path.extension().map(OsStrExt::as_bytes),
                Some(b"mp4" | b"pdf")
            ) =>
        {
            UnreferencedGeneration
        }
        _ => Unsafe,
    }
}

/// Classification is advisory for canonical files. The caller must route them
/// through quarantine or generation cleanup and never collect them as sources.
pub(crate) fn classify(facts: InventoryFacts<'_, impl AsRef<[u8]>>) -> InventoryDisposition {
    use InventoryDisposition::*;

    if matches!(
        facts.role,
        InventoryRole::Retained | InventoryRole::Quarantine
    ) {
        return Ignore;
    }
    let (Some(path), Some(runtime_root)) =
        (absolute_path(facts.path), absolute_path(facts.runtime_root))
    else {
        return Unsafe;
    };
    if !facts.root_verified || path == runtime_root || !path.starts_with(runtime_root) {
        return Unsafe;
    }
    if facts.registered
        && facts.role == InventoryRole::Working
        && facts.removed
        && facts.observation == InventoryObservation::Absent
        && !facts.primary_source
    {
        return RemovedAbsent;
    }
    if below_inventory_root(path, runtime_root, facts.canonical_roots) {
        return canonical_disposition(path, &facts);
    }
    if !below_inventory_root(path, runtime_root, facts.allowed_roots) {
        return Unsafe;
    }
    match facts.observation {
        InventoryObservation::Unknown => Unsafe,
        InventoryObservation::Symlink => Symlink,
        _ if facts.primary_source => PrimarySource,
        InventoryObservation::Absent => Missing,
        InventoryObservation::NonRegular => NonRegular,
        InventoryObservation::Regular if facts.registered => ExistingRegistered,
        InventoryObservation::Regular => ExistingLegacy,
    }
}

/// Classify a byte-preserving inventory observation for cleanup or maintenance.
#[gen_stub_pyfunction]
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(crate) fn classify_inventory_reference(
    path: PyBackedBytes,
    runtime_root: PyBackedBytes,
    allowed_roots: Vec<PyBackedBytes>,
    canonical_roots: Vec<PyBackedBytes>,
    role: &str,
    observation: &str,
    evidence: &str,
    flags: (bool, bool, bool, bool),
) -> PyResult<&'static str> {
    let (registered, removed, root_verified, primary_source) = flags;
    let disposition = classify(InventoryFacts {
        path: &path,
        runtime_root: &runtime_root,
        allowed_roots: &allowed_roots,
        canonical_roots: &canonical_roots,
        role: InventoryRole::parse(role)
            .ok_or_else(|| validation_error("Unknown recovery inventory role"))?,
        observation: InventoryObservation::parse(observation)
            .ok_or_else(|| validation_error("Unknown recovery inventory observation"))?,
        evidence: CanonicalEvidence::parse(evidence)
            .ok_or_else(|| validation_error("Unknown recovery inventory evidence"))?,
        registered,
        removed,
        root_verified,
        primary_source,
    });
    Ok(disposition.as_str())
}

pub(crate) fn vocabularies() -> Vec<crate::state_token::Vocabulary> {
    vec![
        ("recovery_inventory_role", InventoryRole::tokens()),
        (
            "recovery_inventory_observation",
            InventoryObservation::tokens(),
        ),
        ("recovery_canonical_evidence", CanonicalEvidence::tokens()),
        (
            "recovery_inventory_disposition",
            InventoryDisposition::tokens(),
        ),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_working_entries_need_evidence_and_never_admit_direct_deletion() {
        let canonical = [b"/run/media/processed".as_slice()];
        let mut facts = InventoryFacts {
            path: b"/run/media/processed/.clip.mp4.abcd_123.tmp",
            runtime_root: b"/run/media",
            allowed_roots: &canonical,
            canonical_roots: &canonical,
            role: InventoryRole::Working,
            registered: true,
            removed: true,
            observation: InventoryObservation::Absent,
            root_verified: true,
            primary_source: false,
            evidence: CanonicalEvidence::Unverified,
        };
        assert_eq!(classify(facts), InventoryDisposition::RemovedAbsent);
        facts.observation = InventoryObservation::Regular;
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
        facts.evidence = CanonicalEvidence::UnreferencedDistinct;
        assert_eq!(classify(facts), InventoryDisposition::OrphanTransient);
        facts.path = b"/run/media/processed/clip.mp4";
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
        facts.evidence = CanonicalEvidence::AuthenticatedUnreferencedDistinct;
        assert_eq!(
            classify(facts),
            InventoryDisposition::UnreferencedGeneration
        );
        facts.observation = InventoryObservation::Symlink;
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
    }

    #[test]
    fn tombstones_cannot_hide_unknown_or_unconfined_paths() {
        let mut facts = InventoryFacts {
            path: b"/runtime-other/clip.mp4",
            runtime_root: b"/runtime",
            allowed_roots: &[] as &[&[u8]],
            canonical_roots: &[],
            role: InventoryRole::Working,
            registered: true,
            removed: true,
            observation: InventoryObservation::Absent,
            root_verified: true,
            primary_source: false,
            evidence: CanonicalEvidence::Unverified,
        };
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
        facts.path = b"/runtime/a/../clip.mp4";
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
        facts.path = b"/runtime/clip.mp4";
        facts.root_verified = false;
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
        facts.root_verified = true;
        facts.observation = InventoryObservation::Unknown;
        assert_eq!(classify(facts), InventoryDisposition::Unsafe);
    }
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn upload_disposition_action(disposition: &str) -> &'static str {
    use InventoryDisposition::*;
    match InventoryDisposition::parse(disposition) {
        Some(Ignore | RemovedAbsent | Missing | PrimarySource) => "ignore",
        Some(Symlink) => "source_symlink",
        Some(NonRegular) => "source_not_regular",
        Some(ExistingRegistered) => "registered",
        Some(ExistingLegacy) => "legacy",
        _ => "source_path_unsafe",
    }
}

/// Explicit deletion also covers intermediate replacements. Routine retirement
/// only accepts committed receipts pointing to the current processed master.
#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn retirement_sources(
    current: (Option<String>, Option<String>, Option<String>),
    receipts: Vec<(String, String, String, bool)>,
    explicit: bool,
) -> Option<Vec<(usize, bool)>> {
    let (raw, processed, hash) = current;
    let mut plan = Vec::new();
    for (i, (source, replacement, digest, committed)) in receipts.into_iter().enumerate() {
        if !explicit {
            if !committed
                || processed.as_ref() != Some(&replacement)
                || hash.as_ref() != Some(&digest)
            {
                return None;
            }
            plan.push((i, false));
        } else {
            for (name, is_replacement) in [(&source, false), (&replacement, true)] {
                if Some(name) != raw.as_ref() && Some(name) != processed.as_ref() {
                    plan.push((i, is_replacement));
                }
            }
        }
    }
    Some(plan)
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn retirement_playback_matches(
    expected: (Option<String>, Option<String>),
    digest: &str,
    playback: (String, String),
) -> bool {
    expected.0.as_ref() == Some(&playback.0)
        && expected.1.as_deref() == Some(digest)
        && playback.1 == digest
}
