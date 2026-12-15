//! Proposals for locked rows. Only the transaction commit establishes authority.
//! remaining_us is expiry minus PostgreSQL time, measured after locking.
use crate::{state_token::Vocabulary, state_tokens};

state_tokens! {
    pub enum LeaseVerdict {
        Missing => "missing", Expired => "expired", Live => "live",
        Free => "free", Takeover => "takeover", Handoff => "handoff", Busy => "busy",
        Owned => "owned", Stale => "stale",
    }
}

pub fn vocabularies() -> Vec<Vocabulary> {
    vec![("lease_verdict", LeaseVerdict::tokens())]
}

pub type Identity = (String, Option<i64>, String);

fn phase(remaining_us: Option<i64>) -> LeaseVerdict {
    match remaining_us {
        None => LeaseVerdict::Missing,
        Some(value) if value > 0 => LeaseVerdict::Live,
        _ => LeaseVerdict::Expired,
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct Proposal {
    pub verdict: LeaseVerdict,
    pub next_fence: Option<i64>,
}

impl Proposal {
    pub fn token(&self) -> &'static str {
        self.verdict.as_str()
    }
}

/// Snapshot checks authorize comparison only. Some export jobs use an
/// owner UUID without an epoch. New claims always require a numeric epoch.
pub fn decide(
    remaining_us: Option<i64>,
    current: Option<&Identity>,
    expected: Option<&Identity>,
    reservation: Option<&str>,
    snapshot: bool,
) -> Result<Proposal, &'static str> {
    use LeaseVerdict::*;
    if [current, expected]
        .into_iter()
        .flatten()
        .any(|id| id.1.is_some_and(|n| n < 0))
    {
        return Err("Negative fencing token");
    }
    let age = phase(remaining_us);
    let mut next_fence = None;
    let verdict = match (current, expected) {
        (None, None) if !snapshot && reservation.is_none() => age,
        (Some(row), Some(caller)) if reservation.is_none() => {
            if row == caller && (snapshot || (age == Live && !row.0.is_empty())) {
                Owned
            } else {
                Stale
            }
        }
        (Some(row), None) if !snapshot => {
            let epoch = row.1.ok_or("Claim requires a fencing token")?;
            let result = if row.0.is_empty() {
                if age == Live {
                    return Err("Live lease without an owner");
                }
                Free
            } else if age != Live {
                Takeover
            } else if reservation == Some(row.0.as_str()) {
                Handoff
            } else {
                Busy
            };
            if result != Busy {
                next_fence = Some(epoch.checked_add(1).ok_or("Fencing token exhausted")?);
            }
            result
        }
        _ => return Err("Invalid lease decision inputs"),
    };
    Ok(Proposal {
        verdict,
        next_fence,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    #[test]
    fn rejects_invalid_and_exhausted_claims() {
        for token in [None, Some(-1), Some(i64::MAX)] {
            let row = ("a".into(), token, "attempt".into());
            assert!(decide(Some(0), Some(&row), None, None, false).is_err());
        }
        let empty = (String::new(), Some(0), String::new());
        assert!(decide(Some(1), Some(&empty), None, None, false).is_err());
        assert!(decide(None, None, Some(&empty), None, false).is_err());
    }

    fn cases() -> ProptestConfig {
        if cfg!(miri) {
            // Keep the interpreter independent of filesystem regression files.
            ProptestConfig {
                cases: 16,
                failure_persistence: None,
                rng_seed: proptest::test_runner::RngSeed::Fixed(714),
                ..ProptestConfig::default()
            }
        } else {
            ProptestConfig::with_cases(4096)
        }
    }

    proptest! {
        #![proptest_config(cases())]
        #[test]
        fn ownership_is_exact(
            epoch in 0..i64::MAX,
            remaining in prop_oneof![Just(0i64), any::<i64>()],
            other_worker in any::<bool>(),
            other_attempt in any::<bool>(),
            newer in any::<bool>(),
        ) {
            let row = ("A".into(), Some(epoch), "first".into());
            let caller = (
                if other_worker { "B" } else { "A" }.into(),
                Some(epoch + i64::from(newer)),
                if other_attempt { "second" } else { "first" }.into(),
            );
            let check = || decide(Some(remaining), Some(&row), Some(&caller), None, false);
            prop_assert_eq!(check(), check());
            let verdict = check().unwrap();
            prop_assert_eq!(verdict.verdict == LeaseVerdict::Owned, remaining > 0 && row == caller);
            prop_assert_eq!(verdict.next_fence, None);
        }

        #[test]
        fn committed_takeover_excludes_prior_owner(
            epoch in 0..i64::MAX,
            remaining in i64::MIN..=0i64,
        ) {
            let prior = ("A".into(), Some(epoch), "one".into());
            let proposal = decide(Some(remaining), Some(&prior), None, None, false).unwrap();
            prop_assert_eq!(proposal.verdict, LeaseVerdict::Takeover);
            prop_assert_eq!(proposal.next_fence, Some(epoch + 1));
            let committed = ("B".into(), proposal.next_fence, "two".into());
            let competing = decide(Some(1), Some(&committed), None, None, false).unwrap();
            prop_assert_eq!(competing.verdict, LeaseVerdict::Busy);
            prop_assert_eq!(competing.next_fence, None);
            let stale = decide(Some(1), Some(&committed), Some(&prior), None, false).unwrap();
            prop_assert_eq!(stale.verdict, LeaseVerdict::Stale);
        }
    }
}
