//! Known-answer tests for the primitives behind the encrypted media format.
//!
//! The values are fixed so that a dependency upgrade (aes, aes-gcm, sha2)
//! cannot silently change key identifiers, wrapped data keys or ciphertext.
//! AES-GCM vectors are test cases 2, 8 and 14 of the original GCM
//! specification (McGrew and Viega); the project-shaped values were produced
//! with aes 0.8.4, aes-gcm 0.10.3 and sha2 0.10.9 and must not change. They were cross-checked
//! against Python's hashlib and cryptography AESGCM.

use endoreg_crypto::format::{
    authenticate_wrapped_data_key, chunk_aad, chunk_nonce, decrypt_aes_gcm, encode_header,
    file_wrapping_aad, master_key_id, parse_header, transform_aes_gcm, unwrap_data_key, AesGcmMode,
    EncryptedHeader, KeyAuthentication,
};
use endoreg_crypto::{sha256_hex, StreamingSha256};

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn encrypt(key: &[u8], nonce: &[u8], message: &[u8], aad: &[u8]) -> Vec<u8> {
    transform_aes_gcm(key, nonce, message, aad, AesGcmMode::Encrypt)
        .unwrap()
        .unwrap()
}

#[test]
fn sha256_known_answers() {
    assert_eq!(
        sha256_hex(b"abc"),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    assert_eq!(
        sha256_hex(b""),
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    let mut streaming = StreamingSha256::new();
    streaming.update(b"a");
    streaming.update(b"bc");
    assert_eq!(streaming.hexdigest(), sha256_hex(b"abc"));
    // hexdigest does not consume the stream.
    streaming.update(b"d");
    assert_eq!(streaming.hexdigest(), sha256_hex(b"abcd"));
}

#[test]
fn aes_gcm_specification_vectors() {
    let nonce = [0_u8; 12];
    let plaintext = [0_u8; 16];
    let cases: [(usize, &str); 3] = [
        (
            16,
            "0388dace60b6a392f328c2b971b2fe78ab6e47d42cec13bdf53a67b21257bddf",
        ),
        (
            24,
            "98e7247c07f0fe411c267e4384b0f6002ff58d80033927ab8ef4d4587514f0fb",
        ),
        (
            32,
            "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919",
        ),
    ];
    for (key_length, expected) in cases {
        let key = vec![0_u8; key_length];
        let ciphertext = encrypt(&key, &nonce, &plaintext, b"");
        assert_eq!(hex(&ciphertext), expected, "AES-{}", key_length * 8);
        assert_eq!(
            decrypt_aes_gcm(&key, &nonce, &ciphertext, b"").unwrap(),
            plaintext
        );
    }
}

#[test]
fn aes_gcm_rejects_tampering_wrong_key_wrong_aad_and_bad_sizes() {
    let key = [7_u8; 32];
    let nonce = [9_u8; 12];
    let ciphertext = encrypt(&key, &nonce, b"payload", b"aad");
    for index in 0..ciphertext.len() {
        let mut tampered = ciphertext.clone();
        tampered[index] ^= 0x01;
        assert!(decrypt_aes_gcm(&key, &nonce, &tampered, b"aad").is_err());
    }
    assert!(decrypt_aes_gcm(&[8_u8; 32], &nonce, &ciphertext, b"aad").is_err());
    assert!(decrypt_aes_gcm(&key, &nonce, &ciphertext, b"other").is_err());
    assert!(decrypt_aes_gcm(&key, &nonce, &ciphertext[..ciphertext.len() - 1], b"aad").is_err());
    assert!(transform_aes_gcm(&[0_u8; 20], &nonce, b"", b"", AesGcmMode::Encrypt).is_err());
    assert!(transform_aes_gcm(&key, &[0_u8; 11], b"", b"", AesGcmMode::Encrypt).is_err());
}

/// Synthetic test-only key material: the byte sequences 0x00..=0x1f and 0xa0..=0xbf.
fn synthetic_master_key() -> Vec<u8> {
    (0x00..=0x1f).collect()
}

fn synthetic_data_key() -> Vec<u8> {
    (0xa0..=0xbf).collect()
}
const FILE_ID: [u8; 16] = [0x42; 16];
const WRAP_NONCE: [u8; 12] = [0x24; 12];
const NONCE_PREFIX: [u8; 8] = [0x11; 8];

fn v2_header(master_key: &[u8]) -> EncryptedHeader {
    let key_id = master_key_id(master_key);
    let wrapped = encrypt(
        master_key,
        &WRAP_NONCE,
        &synthetic_data_key(),
        &file_wrapping_aad(&key_id, &FILE_ID),
    );
    EncryptedHeader {
        version: 2,
        chunk_size: 4096,
        wrapped_dek: wrapped.try_into().unwrap(),
        wrap_nonce: WRAP_NONCE,
        nonce_prefix: NONCE_PREFIX,
        key_id: Some(key_id),
        file_id: Some(FILE_ID),
    }
}

#[test]
fn version_two_key_identifier_wrapping_and_chunks_are_stable() {
    let master_key = synthetic_master_key();
    assert_eq!(
        hex(&master_key_id(&master_key)),
        "d376143460e3c443a6ef621d9b9f5ecb"
    );
    let header = v2_header(&master_key);
    assert_eq!(hex(&header.wrapped_dek), "a6501b6c43da04a76fbcba873409919901af3846dc1737088b9a0f9c696c89d21e1ae1d7d068609b482b22457b6a13c8");

    let header_bytes = encode_header(&header).unwrap();
    let parsed = parse_header(&header_bytes).unwrap();
    assert_eq!(parsed.wrapped_dek, header.wrapped_dek);
    let data_key = unwrap_data_key(&parsed, &[vec![0_u8; 32], master_key.clone()]).unwrap();
    assert_eq!(data_key, synthetic_data_key());

    let nonce = chunk_nonce(&parsed, 0).unwrap();
    let aad = chunk_aad(&parsed, &header_bytes, true);
    let chunk = encrypt(&data_key, &nonce, b"synthetic chunk", &aad);
    assert_eq!(
        hex(&chunk),
        "c4828e01bdcd11e072ce46d59564c042222f7c23ba35a1514018953b295128"
    );
    assert_eq!(
        decrypt_aes_gcm(&data_key, &nonce, &chunk, &aad).unwrap(),
        b"synthetic chunk"
    );
    // The same chunk is not authentic as a non-final chunk.
    let non_final = chunk_aad(&parsed, &header_bytes, false);
    assert!(decrypt_aes_gcm(&data_key, &nonce, &chunk, &non_final).is_err());
}

#[test]
fn version_two_unwrap_fails_closed_for_wrong_key_and_tampered_wrap() {
    let master_key = synthetic_master_key();
    let header = v2_header(&master_key);
    assert!(matches!(
        authenticate_wrapped_data_key(&header, &[0_u8; 32]).unwrap(),
        KeyAuthentication::WrongGeneration
    ));
    assert!(unwrap_data_key(&header, &[vec![0_u8; 32]]).is_err());

    let mut tampered = v2_header(&master_key);
    tampered.wrapped_dek[0] ^= 0x80;
    assert!(matches!(
        authenticate_wrapped_data_key(&tampered, &master_key).unwrap(),
        KeyAuthentication::InvalidTag
    ));
    let mut other_file = v2_header(&master_key);
    other_file.file_id = Some([0x43; 16]);
    assert!(matches!(
        authenticate_wrapped_data_key(&other_file, &master_key).unwrap(),
        KeyAuthentication::InvalidTag
    ));
}
