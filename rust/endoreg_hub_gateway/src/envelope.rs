use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum ResourceKind {
    Video,
    Report,
}

#[derive(Deserialize)]
pub struct Envelope {
    pub transfer_key: String,
    pub source_node_key: String,
    pub plaintext_size: u64,
    #[serde(rename = "resource_kind")]
    _resource_kind: ResourceKind,
}

pub struct EnvelopeValidator(jsonschema::Validator);

impl EnvelopeValidator {
    pub fn from_contract() -> std::io::Result<Self> {
        let schema: Value = serde_json::from_str(include_str!("../envelope.schema.json"))?;
        let validator = jsonschema::validator_for(&schema)
            .map_err(|_| std::io::Error::other("invalid gateway envelope schema"))?;
        Ok(Self(validator))
    }

    pub fn parse(&self, raw: &str) -> Option<Envelope> {
        let value: Value = serde_json::from_str(raw).ok()?;
        if !self.0.is_valid(&value) || value["processed_media_hash"] != value["plaintext_sha256"] {
            return None;
        }
        // These lx_dtypes field validators are stricter than its generated JSON Schema.
        for (field, size) in [
            ("ephemeral_public_key", 32),
            ("wrap_salt", 16),
            ("wrap_nonce", 12),
            ("wrapped_data_encryption_key", 48),
            ("payload_nonce", 12),
            ("payload_tag", 16),
        ] {
            let bytes = URL_SAFE_NO_PAD.decode(value[field].as_str()?).ok()?;
            if bytes.len() != size {
                return None;
            }
        }
        serde_json::from_value(value).ok()
    }
}
