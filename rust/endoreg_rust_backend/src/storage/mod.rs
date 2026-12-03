//! Binary and plaintext file identity hashing and descriptor copies.

use endoreg_platform::duplicate_descriptor;

pub(crate) mod binary_digest;
pub(crate) mod file_copy;
pub(crate) mod file_identity;
pub(crate) mod identity_encoding;
pub(crate) mod path_policy;
pub(crate) mod salt_validation;
