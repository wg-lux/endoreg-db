use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::errors::{validation_error, NativeError};

use super::facts::{
    is_sha256, Action, ArtifactStatus, Blocker, Check, IntegrityIssue, RecoveryFacts,
};
use super::inventory::{classify, InventoryDisposition};

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum RecoveryFinding {
    InventoryEntryRemovedAbsent,
    InventoryOrphanTransient,
    InventoryUnreferencedGeneration,
    InventoryUnsafeUnknown,
    ErasedIdentityRevalidationAvailable,
    ErasedIdentityUnverified,
    LegacyExemptionWithoutValidation,
    ErasedIdentityNoRaw,
    ProcessedOutputMissing,
    ProcessedOutputMissingNoRaw,
    IntegrityHashMismatch,
    IntegrityStorageModeDrift,
    IntegrityStreamableProbe,
    IntegrityFfmpegMetadata,
    DeletionBlocked,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Consequence {
    FileMovedToQuarantine,
    ManualPurgeRequired,
    GenerationCleanupRequested,
    FileRetained,
    IdentityRetained,
    RecordAndFilesDeleted,
    NotReversible,
    HubCopyNotRetracted,
    SharedPseudonymRetained,
    RawSourceReprocessed,
    SupersededDataRemoved,
    HubReimportNotice,
    RecordMarkedLost,
    IntegrityRepairApplied,
}

#[derive(Default, Debug, Serialize)]
struct Evidence {
    #[serde(skip_serializing_if = "Option::is_none")]
    inventory_id: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    blocker: Option<Blocker>,
}

#[derive(Debug, Serialize)]
struct OptionPlan {
    action: Action,
    consequences: Vec<Consequence>,
}

#[derive(Debug, Serialize)]
struct FindingPlan {
    finding: RecoveryFinding,
    options: Vec<OptionPlan>,
    evidence: Evidence,
}

#[derive(Debug, Serialize)]
struct Plan {
    findings: Vec<FindingPlan>,
    plan_digest: String,
}

fn consequences(action: Action, facts: &RecoveryFacts) -> Vec<Consequence> {
    use Consequence::*;
    match action {
        Action::Blocked | Action::NoneRequired => vec![],
        Action::Quarantine => vec![FileMovedToQuarantine, ManualPurgeRequired],
        Action::RouteToGenerationCleanup => vec![GenerationCleanupRequested],
        Action::KeepAndRetain => vec![FileRetained],
        Action::OfferIdentityPreservingRevalidation => vec![IdentityRetained],
        Action::DeleteRecord => {
            let mut codes = vec![RecordAndFilesDeleted, NotReversible];
            if facts.hub_transfer_completed {
                codes.push(HubCopyNotRetracted);
            }
            if facts.shared_pseudonym {
                codes.push(SharedPseudonymRetained);
            }
            codes
        }
        Action::QueueReprocessingFromRaw => {
            let mut codes = vec![RawSourceReprocessed, SupersededDataRemoved];
            if facts.hub_transfer_completed {
                codes.push(HubCopyNotRetracted);
                if facts.validated || facts.previously_validated {
                    codes.push(HubReimportNotice);
                }
            }
            codes
        }
        Action::MarkLost => vec![RecordMarkedLost],
        Action::RepairIntegrity => vec![IntegrityRepairApplied],
    }
}

fn permits(action: Action, facts: &RecoveryFacts) -> bool {
    match action {
        Action::NoneRequired | Action::Blocked => true,
        Action::QueueReprocessingFromRaw => {
            !facts.busy()
                && facts.reimport_permitted
                && facts.raw_matches_recorded_digest()
                && facts.supported_actions.contains(&action)
        }
        Action::DeleteRecord => {
            !facts.busy()
                && facts.deletion_blocker.is_none()
                && facts.supported_actions.contains(&action)
        }
        Action::OfferIdentityPreservingRevalidation | Action::KeepAndRetain => {
            facts.supported_actions.contains(&action)
        }
        Action::Quarantine
        | Action::RouteToGenerationCleanup
        | Action::MarkLost
        | Action::RepairIntegrity => !facts.busy() && facts.supported_actions.contains(&action),
    }
}

fn finding(
    finding: RecoveryFinding,
    actions: &[Action],
    evidence: Evidence,
    facts: &RecoveryFacts,
) -> FindingPlan {
    let mut options = actions
        .iter()
        .copied()
        .filter(|action| permits(*action, facts))
        .map(|action| OptionPlan {
            action,
            consequences: consequences(action, facts),
        })
        .collect::<Vec<_>>();
    if options.is_empty() {
        options.push(OptionPlan {
            action: Action::Blocked,
            consequences: vec![],
        });
    }
    FindingPlan {
        finding,
        options,
        evidence,
    }
}

fn inventory_findings(
    facts: &RecoveryFacts,
    findings: &mut Vec<FindingPlan>,
) -> Result<(), NativeError> {
    for entry in &facts.inventory {
        let (kind, actions): (RecoveryFinding, &[Action]) =
            match classify(entry.classifier_facts(&facts.inventory_roots)?) {
                InventoryDisposition::Ignore
                | InventoryDisposition::PrimarySource
                | InventoryDisposition::ExistingRegistered
                | InventoryDisposition::ExistingLegacy => continue,
                InventoryDisposition::RemovedAbsent => (
                    RecoveryFinding::InventoryEntryRemovedAbsent,
                    &[Action::NoneRequired],
                ),
                InventoryDisposition::OrphanTransient => (
                    RecoveryFinding::InventoryOrphanTransient,
                    &[Action::Quarantine],
                ),
                InventoryDisposition::UnreferencedGeneration => (
                    RecoveryFinding::InventoryUnreferencedGeneration,
                    &[Action::RouteToGenerationCleanup, Action::KeepAndRetain],
                ),
                InventoryDisposition::Missing
                | InventoryDisposition::Unsafe
                | InventoryDisposition::Symlink
                | InventoryDisposition::NonRegular => {
                    (RecoveryFinding::InventoryUnsafeUnknown, &[Action::Blocked])
                }
            };
        findings.push(finding(
            kind,
            actions,
            Evidence {
                inventory_id: Some(entry.inventory_id),
                blocker: None,
            },
            facts,
        ));
    }
    Ok(())
}

fn identity_finding(facts: &RecoveryFacts) -> Option<FindingPlan> {
    use Action::*;
    use RecoveryFinding::*;
    if facts.validated {
        return None;
    }
    let destructive: &[Action] = &[DeleteRecord, QueueReprocessingFromRaw];
    let (kind, actions): (RecoveryFinding, &[Action]) = match (
        facts.legacy_exemption,
        facts.identifiers_erased,
        facts.identity_verified && facts.identity_committed,
        facts.processed_matches_recorded_digest(),
        facts.raw.status,
    ) {
        (true, _, _, _, _) => (LegacyExemptionWithoutValidation, destructive),
        (false, true, true, true, _) => (
            ErasedIdentityRevalidationAvailable,
            &[OfferIdentityPreservingRevalidation],
        ),
        (false, true, _, _, ArtifactStatus::Absent) => (ErasedIdentityNoRaw, &[DeleteRecord]),
        (false, true, false, _, _) => (ErasedIdentityUnverified, destructive),
        (false, false, _, _, _) | (false, true, true, _, _) => return None,
    };
    Some(finding(kind, actions, Evidence::default(), facts))
}

fn missing_processed_finding(facts: &RecoveryFacts) -> Option<FindingPlan> {
    use Action::*;
    use RecoveryFinding::*;
    if !facts.processed_expected || facts.processed.status != ArtifactStatus::Absent {
        return None;
    }
    let (kind, actions): (RecoveryFinding, &[Action]) = match facts.raw.status {
        ArtifactStatus::Authenticated => (
            ProcessedOutputMissing,
            &[QueueReprocessingFromRaw, MarkLost],
        ),
        ArtifactStatus::Absent => (ProcessedOutputMissingNoRaw, &[MarkLost]),
        ArtifactStatus::Unsafe => (ProcessedOutputMissingNoRaw, &[Blocked]),
    };
    Some(finding(kind, actions, Evidence::default(), facts))
}

fn integrity_findings(facts: &RecoveryFacts, findings: &mut Vec<FindingPlan>) {
    use Action::*;
    use RecoveryFinding::*;
    for issue in &facts.integrity_issues {
        let (kind, actions): (RecoveryFinding, &[Action]) = match issue {
            IntegrityIssue::HashMismatch => (IntegrityHashMismatch, &[RepairIntegrity, MarkLost]),
            IntegrityIssue::StorageModeDrift => (IntegrityStorageModeDrift, &[RepairIntegrity]),
            IntegrityIssue::StreamableProbe => (IntegrityStreamableProbe, &[RepairIntegrity]),
            IntegrityIssue::FfmpegMetadata => (IntegrityFfmpegMetadata, &[RepairIntegrity]),
        };
        findings.push(finding(kind, actions, Evidence::default(), facts));
    }
}

fn build_plan(facts: &RecoveryFacts) -> Result<Plan, NativeError> {
    let mut findings = Vec::new();
    for check in &facts.checks {
        match check {
            Check::Inventory => inventory_findings(facts, &mut findings)?,
            Check::Identity => findings.extend(identity_finding(facts)),
            Check::ProcessedOutput => findings.extend(missing_processed_finding(facts)),
            Check::Integrity => integrity_findings(facts, &mut findings),
            Check::Deletion => {
                if let Some(blocker) = facts.deletion_blocker {
                    findings.push(finding(
                        RecoveryFinding::DeletionBlocked,
                        &[Action::Blocked],
                        Evidence {
                            inventory_id: None,
                            blocker: Some(blocker),
                        },
                        facts,
                    ));
                }
            }
        }
    }

    // Bind both the complete checked snapshot and the choices shown to the operator.
    let snapshot = serde_json::to_vec(&(facts, &findings))
        .map_err(|_| NativeError::invariant("Could not encode the recovery plan".to_owned()))?;
    let mut digest = Sha256::new();
    digest.update(b"endoreg-media-recovery-plan-v1\0");
    digest.update(snapshot);
    Ok(Plan {
        findings,
        plan_digest: endoreg_crypto::lower_hex(&digest.finalize()),
    })
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Plan one video from validated internal facts, exposing only safe evidence identifiers.
pub(crate) fn plan_media_recovery(facts_json: &str) -> PyResult<String> {
    let plan = build_plan(&RecoveryFacts::parse(facts_json)?)?;
    serde_json::to_string(&plan)
        .map_err(|_| NativeError::invariant("Could not encode the recovery plan".to_owned()).into())
}

#[gen_stub_pyfunction]
#[pyfunction]
/// Recheck an approved digest, distinguishing busy media from stale review evidence.
pub(crate) fn media_recovery_apply_admission(
    expected_digest: &str,
    facts_json: &str,
) -> PyResult<String> {
    if !is_sha256(expected_digest) {
        return Err(validation_error("Invalid media recovery plan digest"));
    }
    let facts = RecoveryFacts::parse(facts_json)?;
    let result = if facts.busy() {
        "deferred"
    } else if build_plan(&facts)?.plan_digest != expected_digest {
        "drifted"
    } else {
        "ready"
    };
    Ok(result.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    fn base_facts() -> Value {
        json!({
            "video_id": 58, "raw":{"status":"authenticated","sha256":"a".repeat(64)},
            "processed":{"status":"authenticated","sha256":"b".repeat(64)},
            "raw_expected_sha256":"a".repeat(64),"processed_expected_sha256":"b".repeat(64),
            "processed_expected":true, "reimport_permitted": true, "identifiers_erased":true,"identity_verified":true,
            "identity_committed":true,"legacy_exemption":false,"validated":false,
            "previously_validated":false,"hub_transfer_completed":false,"shared_pseudonym":false,
            "transfer_active":false,"processing_active":false,"media_lease_active":false,
            "inventory_roots":{"allowed_roots":[],"canonical_roots":[],"runtime_root":[47,97]},
            "inventory":[],"integrity_issues":[],"deletion_blocker":null,"checks":[],
            "supported_actions":["offer_identity_preserving_revalidation","delete_record",
                "queue_reprocessing_from_raw","mark_lost"]
        })
    }

    fn from(value: &Value) -> Plan {
        build_plan(&RecoveryFacts::parse(&value.to_string()).unwrap()).unwrap()
    }

    #[test]
    fn legacy_exemption_never_offers_revalidation() {
        let mut facts = base_facts();
        let initial = from(&facts);
        assert!(initial.findings.iter().any(|entry| {
            entry.finding == RecoveryFinding::ErasedIdentityRevalidationAvailable
                && entry.options[0].action == Action::OfferIdentityPreservingRevalidation
        }));
        facts["legacy_exemption"] = json!(true);
        let plan = from(&facts);
        assert_ne!(initial.plan_digest, plan.plan_digest);
        assert!(plan
            .findings
            .iter()
            .any(|entry| { entry.finding == RecoveryFinding::LegacyExemptionWithoutValidation }));
        assert!(!plan
            .findings
            .iter()
            .flat_map(|entry| &entry.options)
            .any(|option| { option.action == Action::OfferIdentityPreservingRevalidation }));
    }

    #[test]
    fn unauthenticated_sources_and_busy_media_have_no_reprocess_or_delete_action() {
        let mut facts = base_facts();
        facts["identity_verified"] = json!(false);
        facts["raw"] = json!({"status":"unsafe","sha256":null});
        facts["media_lease_active"] = json!(true);
        let plan = from(&facts);
        assert_eq!(plan.findings[0].options[0].action, Action::Blocked);
    }

    #[test]
    fn decisions_require_an_authenticated_match_to_the_recorded_generation() {
        let mut facts = base_facts();
        facts["processed_expected_sha256"] = json!("c".repeat(64));
        let mismatch = from(&facts);
        assert_eq!(mismatch.findings.len(), 1);
        assert_eq!(
            mismatch.findings[0].finding,
            RecoveryFinding::IntegrityHashMismatch
        );
        facts["processed"] = json!({"status":"absent","sha256":null});
        facts["raw_expected_sha256"] = Value::Null;
        let plan = from(&facts);
        assert_eq!(plan.findings[0].options[0].action, Action::MarkLost);
        assert_eq!(plan.findings[0].options.len(), 1);
    }

    #[test]
    fn reprocess_notice_requires_both_prior_validation_and_completed_hub_transfer() {
        let mut facts = base_facts();
        facts["processed"] = json!({"status":"absent","sha256":null});
        facts["previously_validated"] = json!(true);
        let local = from(&facts);
        assert!(!local.findings[0].options[0]
            .consequences
            .contains(&Consequence::HubReimportNotice));
        facts["hub_transfer_completed"] = json!(true);
        let sent = from(&facts);
        assert!(sent.findings[0].options[0]
            .consequences
            .contains(&Consequence::HubReimportNotice));
        assert_ne!(local.plan_digest, sent.plan_digest);
    }

    #[test]
    fn plan_digest_is_canonical_and_binds_identity_even_on_same_findings() {
        let mut facts = base_facts();
        let initial = from(&facts);
        facts["supported_actions"] = json!([
            "delete_record",
            "mark_lost",
            "queue_reprocessing_from_raw",
            "offer_identity_preserving_revalidation",
            "delete_record"
        ]);
        assert_eq!(initial.plan_digest, from(&facts).plan_digest);
        facts["raw"]["sha256"] = json!("c".repeat(64));
        assert_ne!(initial.plan_digest, from(&facts).plan_digest);
    }

    #[test]
    fn busy_items_defer_before_the_digest_drift_check() {
        let mut facts = base_facts();
        let digest = from(&facts).plan_digest;
        assert_eq!(
            media_recovery_apply_admission(&digest, &facts.to_string()).unwrap(),
            "ready"
        );
        facts["raw"]["sha256"] = json!("c".repeat(64));
        assert_eq!(
            media_recovery_apply_admission(&digest, &facts.to_string()).unwrap(),
            "drifted"
        );
        facts["media_lease_active"] = json!(true);
        assert_eq!(
            media_recovery_apply_admission(&digest, &facts.to_string()).unwrap(),
            "deferred"
        );
    }

    #[test]
    fn inventory_evidence_keeps_invalid_internal_paths_out_of_the_result() {
        let mut facts = base_facts();
        facts["checks"] = json!(["inventory"]);
        facts["inventory"] = json!([{
            "inventory_id": 5, "path": b"../secret".as_slice(),
            "role": "working", "registered": true, "removed": false,
            "observation": "unknown", "root_verified": false, "primary_source":false,
            "evidence":"unverified", "sha256":null
        }]);
        let plan = from(&facts);
        assert_eq!(plan.findings.len(), 1);
        assert_eq!(
            plan.findings[0].finding,
            RecoveryFinding::InventoryUnsafeUnknown
        );
        assert_eq!(plan.findings[0].evidence.inventory_id, Some(5));
        let output = serde_json::to_string(&plan).unwrap();
        assert!(!output.contains("path") && !output.contains("sha256"));
    }
}
