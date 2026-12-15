use super::{state_tokens, Apply, Ignore, Verdict, Vocabulary};

state_tokens! {
    pub(super) enum InboundTransfer {
        Pending => "pending",
        Claimed => "claimed",
        Running => "running",
        RetryWait => "retry_wait",
        AwaitingMedia => "awaiting_media",
        Applied => "applied",
        Failed => "failed",
        Inconsistent => "inconsistent",
        Lost => "lost",
    }
}

pub(super) fn inbound_transfer(
    current: Option<InboundTransfer>,
    target: InboundTransfer,
) -> Verdict {
    use InboundTransfer::*;
    match (current, target) {
        (None, Pending | AwaitingMedia) => Some(Apply),
        // Claims: initial, retry, reconcile, or reclaim of an expired owner.
        (
            Some(Pending | AwaitingMedia | Claimed | RetryWait | Failed | Lost | Running),
            Running,
        ) => Some(Apply),
        (Some(Pending | AwaitingMedia | Claimed | Running), Applied | Failed | AwaitingMedia) => {
            Some(Apply)
        }
        // An integrity or ownership conflict outranks every other outcome.
        (
            Some(Pending | AwaitingMedia | Claimed | Running | RetryWait | Applied | Failed | Lost),
            Inconsistent,
        ) => Some(Apply),
        (Some(Applied), Lost) => Some(Apply),
        (Some(Lost), Failed) => Some(Apply),
        (Some(Pending), Pending)
        | (Some(Applied), Applied)
        | (Some(Failed), Failed)
        | (Some(Lost), Lost) => Some(Ignore),
        (Some(Inconsistent), Inconsistent) => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum CaseResolution {
        Pending => "pending",
        Linked => "linked",
        Ambiguous => "ambiguous",
        Unresolved => "unresolved",
    }
}

pub(super) fn case_resolution(current: Option<CaseResolution>, target: CaseResolution) -> Verdict {
    use CaseResolution::*;
    match (current, target) {
        (None, _) => Some(Apply),
        (Some(previous), next) if previous == next => Some(Ignore),
        // Each applied delivery resolves the case again from current evidence.
        (Some(_), Linked | Ambiguous | Unresolved) => Some(Apply),
        (Some(_), Pending) => None,
    }
}

state_tokens! {
    pub(super) enum SourceCleanup {
        Pending => "pending",
        Eligible => "eligible",
        Deleting => "deleting",
        Completed => "completed",
        Skipped => "skipped",
    }
}

pub(super) fn source_cleanup(current: Option<SourceCleanup>, target: SourceCleanup) -> Verdict {
    use SourceCleanup::*;
    match (current, target) {
        (None, _) => Some(Apply),
        (Some(Pending | Skipped), Eligible) => Some(Apply),
        (Some(Pending | Eligible), Deleting) => Some(Apply),
        (Some(Pending | Eligible | Deleting | Skipped), Completed) => Some(Apply),
        (Some(Pending | Eligible), Skipped) => Some(Apply),
        // Deleted sources stay deleted; a late skip or eligibility is stale.
        (Some(Completed), Skipped | Eligible) => Some(Ignore),
        (Some(previous), next) if previous == next => Some(Ignore),
        _ => None,
    }
}

state_tokens! {
    pub(super) enum OutboundLocalCleanup {
        NotApplicable => "not_applicable",
        Retained => "retained",
        Eligible => "eligible",
        Cleaning => "cleaning",
        Cleaned => "cleaned",
    }
}

pub(super) fn outbound_local_cleanup(
    current: Option<OutboundLocalCleanup>,
    target: OutboundLocalCleanup,
) -> Verdict {
    use OutboundLocalCleanup::*;
    match (current, target) {
        (None, NotApplicable) => Some(Apply),
        // The completion policy may be re-applied until cleaning starts.
        (Some(NotApplicable | Retained | Eligible), Retained | Eligible) => Some(Apply),
        (Some(NotApplicable), NotApplicable) => Some(Ignore),
        (Some(Eligible), Cleaning) => Some(Apply),
        (Some(Cleaning), Cleaning) => Some(Ignore),
        // The caller authenticated a fresh hub receipt before reclaiming files.
        (Some(NotApplicable | Retained | Eligible | Cleaning), Cleaned) => Some(Apply),
        (Some(Cleaned), Cleaned) => Some(Ignore),
        _ => None,
    }
}

pub(super) fn vocabularies() -> Vec<Vocabulary> {
    vec![
        ("hub_inbound_transfer_status", InboundTransfer::tokens()),
        (
            "hub_inbound_case_resolution_status",
            CaseResolution::tokens(),
        ),
        ("upload_job_source_cleanup_status", SourceCleanup::tokens()),
        (
            "hub_outbound_local_cleanup_status",
            OutboundLocalCleanup::tokens(),
        ),
    ]
}
