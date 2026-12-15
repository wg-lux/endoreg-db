use crate::errors::NativeError;
use crate::runtime::python_text::python_splitlines;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

const OUTPUT_LIMIT: usize = 65_536;

#[derive(Debug, PartialEq, Eq)]
enum AggregateResult {
    Complete,
    NoMatch,
    SingleMatch(usize),
    AmbiguousMatches,
    KeyEpochInvalid,
    ContextInvalid,
}

impl AggregateResult {
    fn into_wire(self) -> (&'static str, Option<usize>) {
        match self {
            Self::Complete => ("complete", None),
            Self::NoMatch => ("no_match", None),
            Self::SingleMatch(index) => ("single_match", Some(index)),
            Self::AmbiguousMatches => ("ambiguous_matches", None),
            Self::KeyEpochInvalid => ("key_epoch_invalid", None),
            Self::ContextInvalid => ("context_invalid", None),
        }
    }
}

fn parse_output(
    output: &[u8],
    party: i64,
    candidate_count: i64,
) -> Result<AggregateResult, &'static str> {
    if !matches!(party, 0 | 1)
        || !(1..=100).contains(&candidate_count)
        || output.len() > OUTPUT_LIMIT
    {
        return Err("Invalid backend output envelope");
    }
    let text = std::str::from_utf8(output).map_err(|_| "Invalid backend output encoding")?;
    let mut markers = python_splitlines(text).filter(|line| line.contains("LX_MATCH"));
    let marker = markers.next().filter(|_| markers.next().is_none());
    if party == 0 {
        return match marker {
            Some("LX_MATCH_COMPLETE") => Ok(AggregateResult::Complete),
            _ => Err("Unexpected source worker output"),
        };
    }
    let value = marker
        .and_then(|line| line.strip_prefix("LX_MATCH_RESULT="))
        .filter(|digits| {
            *digits == "0"
                || ((1..=3).contains(&digits.len())
                    && !digits.starts_with('0')
                    && digits.bytes().all(|digit| digit.is_ascii_digit()))
        })
        .and_then(|digits| digits.parse::<i64>().ok())
        .ok_or("Missing or malformed aggregate result")?;
    if value == 0 {
        return Ok(AggregateResult::NoMatch);
    }
    if value <= candidate_count {
        return Ok(AggregateResult::SingleMatch((value - 1) as usize));
    }
    match value - candidate_count {
        1 => Ok(AggregateResult::AmbiguousMatches),
        2 => Ok(AggregateResult::KeyEpochInvalid),
        3 => Ok(AggregateResult::ContextInvalid),
        _ => Err("Aggregate result is outside its approved batch"),
    }
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn matching_worker_output_limit() -> usize {
    OUTPUT_LIMIT
}

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn parse_matching_worker_output(
    py: Python<'_>,
    output: &Bound<'_, PyBytes>,
    party: i64,
    candidate_count: i64,
) -> PyResult<(&'static str, Option<usize>)> {
    let output = output.as_bytes();
    py.allow_threads(|| parse_output(output, party, candidate_count))
        .map(AggregateResult::into_wire)
        .map_err(|message| NativeError::validation(message.into()).into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn worker_markers_admit_only_the_result_for_the_selected_role_and_batch() {
        assert_eq!(
            parse_output(b"LX_MATCH_COMPLETE", 0, 1),
            Ok(AggregateResult::Complete)
        );
        assert_eq!(
            parse_output(b"LX_MATCH_RESULT=100", 1, 100),
            Ok(AggregateResult::SingleMatch(99))
        );
        assert_eq!(
            parse_output(b"LX_MATCH_RESULT=103", 1, 100),
            Ok(AggregateResult::ContextInvalid)
        );
        assert!(parse_output(b"LX_MATCH_RESULT=104", 1, 100).is_err());
        assert!(parse_output(b"LX_MATCH_RESULT=100", 0, 100).is_err());
        assert!(parse_output(b"LX_MATCH_RESULT=0\r\ndiagnostic LX_MATCH\r\n", 1, 1).is_err());
    }
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn admit_matching_worker(
    enrollment: (bool, bool, bool),
    source: bool,
    party: u8,
    centre_matches: bool,
    dimensions_match: bool,
) -> PyResult<()> {
    let error = match () {
        _ if enrollment != (true, true, true) => {
            "Worker artifacts or dimensions differ from authorized request"
        }
        _ if source && (party != 0 || !centre_matches) => "Source role mismatch",
        _ if !source && (party != 1 || !centre_matches) => "Candidate role mismatch",
        _ if source && !dimensions_match => "Source key length mismatch",
        _ if !dimensions_match => "Candidate payload dimensions mismatch",
        _ => return Ok(()),
    };
    Err(crate::errors::validation_error(error))
}

type CandidateIndex = Option<i64>;

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn matching_completion(
    party: u8,
    outcome: &str,
    count: usize,
    index: CandidateIndex,
) -> PyResult<(&'static str, Option<usize>)> {
    use crate::errors::validation_error;
    let result = match (party, outcome) {
        (0, "complete") => AggregateResult::Complete,
        (0, _) => return Err(validation_error("Invalid source completion")),
        (1, "single_match") => AggregateResult::SingleMatch(
            index
                .and_then(|i| usize::try_from(i).ok())
                .filter(|i| *i < count)
                .ok_or_else(|| validation_error("Invalid candidate index"))?,
        ),
        (1, "no_match") => AggregateResult::NoMatch,
        (1, "ambiguous_matches") => AggregateResult::AmbiguousMatches,
        (1, "context_invalid") => AggregateResult::ContextInvalid,
        (1, "key_epoch_invalid") => AggregateResult::KeyEpochInvalid,
        _ => return Err(validation_error("Invalid candidate completion")),
    };
    Ok(match result {
        AggregateResult::ContextInvalid => ("aborted_or_incomplete", None),
        AggregateResult::KeyEpochInvalid => ("key_epoch_unavailable", None),
        other => other.into_wire(),
    })
}
