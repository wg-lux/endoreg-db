//! `EnvelopeValidator` must judge every envelope exactly like lx_dtypes.
//!
//! Feature `hub_intake_gateway`, criterion `gateway_mtls_intake`. The cases in
//! `tests/fixtures/envelope_cases.json` are generated from
//! `HubMediaEnvelopeMetadata` by `tests/hub/intake_gateway/envelope_cases.py`;
//! `test_envelope_parity_fixture.py` fails when lx_dtypes changes a verdict.
//! `test_gateway_envelope_parity.py` runs the same cases through the binary.

use endoreg_hub_gateway::envelope::EnvelopeValidator;
use serde_json::Value;

fn fixture(name: &str) -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(name);
    let text = std::fs::read_to_string(&path).unwrap_or_else(|error| panic!("{path:?}: {error}"));
    serde_json::from_str(&text).expect("fixture is JSON")
}

#[test]
fn verdicts_match_lx_dtypes_for_every_case() {
    let validator = EnvelopeValidator::from_contract().expect("embedded schema compiles");
    let cases = fixture("envelope_cases.json");
    let cases = cases.as_array().expect("case list");
    assert!(cases.len() >= 50, "fixture lost cases: {}", cases.len());

    let mut disagreements = Vec::new();
    for case in cases {
        let name = case["name"].as_str().expect("name");
        let raw = case["raw"].as_str().expect("raw");
        let valid = case["valid"].as_bool().expect("valid");
        if validator.parse(raw).is_some() != valid {
            disagreements.push(format!("{name}: lx_dtypes valid={valid}"));
        }
    }
    assert!(disagreements.is_empty(), "{}", disagreements.join("\n"));
}

#[test]
fn accepted_envelopes_expose_their_routing_fields() {
    let validator = EnvelopeValidator::from_contract().expect("embedded schema compiles");
    for case in fixture("envelope_cases.json")
        .as_array()
        .expect("case list")
    {
        if !case["valid"].as_bool().expect("valid") {
            continue;
        }
        let raw = case["raw"].as_str().expect("raw");
        let expected: Value = serde_json::from_str(raw).expect("valid case is JSON");
        let envelope = validator.parse(raw).expect("valid case parses");
        assert_eq!(
            envelope.transfer_key,
            expected["transfer_key"].as_str().unwrap()
        );
        assert_eq!(
            envelope.source_node_key,
            expected["source_node_key"].as_str().unwrap()
        );
        assert_eq!(
            Some(envelope.plaintext_size),
            expected["plaintext_size"].as_u64()
        );
    }
}

#[test]
fn the_committed_valid_envelope_is_accepted() {
    let validator = EnvelopeValidator::from_contract().expect("embedded schema compiles");
    let valid = fixture("envelope_valid.json");
    let envelope = validator
        .parse(&valid.to_string())
        .expect("lx_dtypes-generated envelope parses");
    assert_eq!(envelope.transfer_key, "site-node__video__abc__processed_v1");
    assert_eq!(envelope.source_node_key, "site-node");
    assert_eq!(envelope.plaintext_size, 4096);
}

#[test]
fn oversized_and_malformed_inputs_are_rejected_without_panicking() {
    let validator = EnvelopeValidator::from_contract().expect("embedded schema compiles");
    let deep = "[".repeat(10_000);
    for raw in ["", "null", "{}", "[]", "\"x\"", "1", deep.as_str()] {
        assert!(validator.parse(raw).is_none(), "{:.40}", raw);
    }
}
