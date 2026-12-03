#![forbid(unsafe_code)]

pub mod format;
use sha2::{Digest, Sha256};

#[derive(Default)]
pub struct StreamingSha256(Sha256);

impl StreamingSha256 {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn update(&mut self, data: &[u8]) {
        self.0.update(data);
    }

    pub fn hexdigest(&self) -> String {
        format!("{:x}", self.0.clone().finalize())
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
