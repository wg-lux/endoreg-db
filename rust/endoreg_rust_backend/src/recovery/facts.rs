use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use super::inventory::{CanonicalEvidence, InventoryFacts, InventoryObservation, InventoryRole};
use crate::errors::NativeError;
use crate::state_token::StateToken;
use crate::video_storage::integrity_probe::compare_recorded_media_digest;

const MAX_FACT_BYTES: usize = 8 * 1024 * 1024;
const MAX_INVENTORY: usize = 4096;
const MAX_PATH_BYTES: usize = 4096;
const MAX_ROOTS: usize = 64;

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Action {
    Blocked,
    NoneRequired,
    Quarantine,
    RouteToGenerationCleanup,
    KeepAndRetain,
    OfferIdentityPreservingRevalidation,
    DeleteRecord,
    QueueReprocessingFromRaw,
    MarkLost,
    RepairIntegrity,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum IntegrityIssue {
    HashMismatch,
    StorageModeDrift,
    StreamableProbe,
    FfmpegMetadata,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Check {
    Inventory,
    Identity,
    ProcessedOutput,
    Integrity,
    Deletion,
}

impl Check {
    const ALL: [Self; 5] = [
        Self::Inventory,
        Self::Identity,
        Self::ProcessedOutput,
        Self::Integrity,
        Self::Deletion,
    ];
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Blocker {
    StatusNotSuccessful,
    SuccessfulReplacementMissing,
    SourceStillReferenced,
    RetentionPolicyBlocks,
    SourceNotPersisted,
    CleanupStatusBlocks,
    NotDue,
    RetryAllowed,
    ActiveProcessingLease,
    FencingTokenChanged,
    UnsupportedMediaType,
    ProcessingHistoryMissing,
    TargetIntegrityFailed,
    VideoHlsNotReady,
    VideoHlsGenerationMismatch,
    ActiveMediaOperationLease,
    SourceNameMissing,
    SourceMissingUnexpected,
    SourcePathUnsafe,
    SourceSymlink,
    SourceNotRegular,
    SourceFileTypeUnexpected,
    SourceIdentityChanged,
    CleanupReceiptInvalid,
    DeleteFailed,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum ArtifactStatus {
    Absent,
    Authenticated,
    Unsafe,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct ArtifactFacts {
    pub(super) status: ArtifactStatus,
    sha256: Option<String>,
}

impl ArtifactFacts {
    fn compare_recorded_digest(&self, recorded: Option<&str>) -> Option<bool> {
        if self.status != ArtifactStatus::Authenticated {
            return None;
        }
        let (recorded, observed) = recorded.zip(self.sha256.as_deref())?;
        compare_recorded_media_digest(recorded, observed)
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct InventoryRoots {
    runtime_root: Vec<u8>,
    allowed_roots: Vec<Vec<u8>>,
    canonical_roots: Vec<Vec<u8>>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct InventoryEntry {
    pub(super) inventory_id: u64,
    path: Vec<u8>,
    role: String,
    registered: bool,
    removed: bool,
    observation: String,
    root_verified: bool,
    primary_source: bool,
    evidence: String,
    sha256: Option<String>,
}

impl InventoryEntry {
    pub(super) fn classifier_facts<'a>(
        &'a self,
        roots: &'a InventoryRoots,
    ) -> Result<InventoryFacts<'a>, NativeError> {
        let role = InventoryRole::parse_token(&self.role).ok_or_else(invalid_facts)?;
        let observation =
            InventoryObservation::parse_token(&self.observation).ok_or_else(invalid_facts)?;
        let evidence = CanonicalEvidence::parse_token(&self.evidence).ok_or_else(invalid_facts)?;
        Ok(InventoryFacts {
            path: &self.path,
            runtime_root: &roots.runtime_root,
            allowed_roots: &roots.allowed_roots,
            canonical_roots: &roots.canonical_roots,
            role,
            registered: self.registered,
            removed: self.removed,
            observation,
            root_verified: self.root_verified,
            primary_source: self.primary_source,
            evidence,
        })
    }
}

/// Internal database and filesystem facts. Public plans never serialize this body.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct RecoveryFacts {
    video_id: u64,
    pub(super) raw: ArtifactFacts,
    pub(super) processed: ArtifactFacts,
    raw_expected_sha256: Option<String>,
    processed_expected_sha256: Option<String>,
    pub(super) processed_expected: bool,
    pub(super) reimport_permitted: bool,
    pub(super) identifiers_erased: bool,
    pub(super) identity_verified: bool,
    pub(super) identity_committed: bool,
    pub(super) legacy_exemption: bool,
    pub(super) validated: bool,
    pub(super) previously_validated: bool,
    pub(super) hub_transfer_completed: bool,
    pub(super) shared_pseudonym: bool,
    pub(super) transfer_active: bool,
    pub(super) processing_active: bool,
    pub(super) media_lease_active: bool,
    pub(super) inventory_roots: InventoryRoots,
    pub(super) inventory: Vec<InventoryEntry>,
    pub(super) integrity_issues: BTreeSet<IntegrityIssue>,
    pub(super) checks: BTreeSet<Check>,
    pub(super) supported_actions: BTreeSet<Action>,
    pub(super) deletion_blocker: Option<Blocker>,
}

impl RecoveryFacts {
    pub(super) fn parse(payload: &str) -> Result<Self, NativeError> {
        if payload.len() > MAX_FACT_BYTES {
            return Err(invalid_facts());
        }
        let mut facts: Self = serde_json::from_str(payload).map_err(|_| invalid_facts())?;
        facts.validate()?;
        if facts.checks.is_empty() {
            facts.checks.extend(Check::ALL);
        }
        if facts
            .processed
            .compare_recorded_digest(facts.processed_expected_sha256.as_deref())
            == Some(false)
        {
            facts.integrity_issues.insert(IntegrityIssue::HashMismatch);
        }
        facts
            .inventory
            .sort_unstable_by_key(|item| item.inventory_id);
        let roots = &mut facts.inventory_roots;
        roots.allowed_roots.sort_unstable();
        roots.canonical_roots.sort_unstable();
        roots.allowed_roots.dedup();
        roots.canonical_roots.dedup();
        Ok(facts)
    }

    pub(super) fn busy(&self) -> bool {
        self.transfer_active || self.processing_active || self.media_lease_active
    }

    pub(super) fn raw_matches_recorded_digest(&self) -> bool {
        self.raw
            .compare_recorded_digest(self.raw_expected_sha256.as_deref())
            == Some(true)
    }

    pub(super) fn processed_matches_recorded_digest(&self) -> bool {
        self.processed
            .compare_recorded_digest(self.processed_expected_sha256.as_deref())
            == Some(true)
    }

    fn validate(&self) -> Result<(), NativeError> {
        if self.video_id == 0 || self.inventory.len() > MAX_INVENTORY {
            return Err(invalid_facts());
        }
        for artifact in [&self.raw, &self.processed] {
            match (artifact.status, artifact.sha256.as_deref()) {
                (ArtifactStatus::Authenticated, Some(digest)) if is_sha256(digest) => (),
                (ArtifactStatus::Absent | ArtifactStatus::Unsafe, None) => (),
                _ => return Err(invalid_facts()),
            }
        }
        for expected in [
            self.raw_expected_sha256.as_deref(),
            self.processed_expected_sha256.as_deref(),
        ] {
            if expected.is_some_and(|digest| !is_sha256(digest)) {
                return Err(invalid_facts());
            }
        }
        let roots = &self.inventory_roots;
        if roots.allowed_roots.len() > MAX_ROOTS
            || roots.canonical_roots.len() > MAX_ROOTS
            || !is_path_bytes(&roots.runtime_root)
            || !roots
                .allowed_roots
                .iter()
                .chain(&roots.canonical_roots)
                .all(|root| is_path_bytes(root))
        {
            return Err(invalid_facts());
        }
        let mut ids = BTreeSet::new();
        for entry in &self.inventory {
            let classifier = entry.classifier_facts(roots)?;
            if entry.inventory_id == 0
                || !ids.insert(entry.inventory_id)
                // Unsafe paths are evidence, not paths the planner may use for I/O.
                || entry.path.len() > MAX_PATH_BYTES
                || entry
                    .sha256
                    .as_deref()
                    .is_some_and(|digest| !is_sha256(digest))
                || (classifier.evidence != CanonicalEvidence::Unverified && entry.sha256.is_none())
            {
                return Err(invalid_facts());
            }
        }
        Ok(())
    }
}

fn invalid_facts() -> NativeError {
    NativeError::validation("Invalid media recovery facts".to_owned())
}

fn is_path_bytes(value: &[u8]) -> bool {
    value.starts_with(b"/")
        && value.len() <= MAX_PATH_BYTES
        && !value.contains(&0)
        && !value
            .split(|byte| *byte == b'/')
            .any(|part| matches!(part, b"." | b".."))
}

pub(super) fn is_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}
