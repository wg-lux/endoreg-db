use std::ffi::OsStr;
use std::fs::{File, Metadata, OpenOptions};
use std::io::{self, ErrorKind};
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3_stub_gen::{
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

use crate::encryption::status::has_encryption_magic;
use crate::errors::validation_error;
use crate::storage::file_identity::stable_file_identity_impl;

const CHUNK_SIZE: usize = 1024 * 1024;
const MAX_BATCH: usize = 4096;
const MAX_PATH_BYTES: usize = 4096;

type Probe = (&'static str, Option<u64>, Option<String>);

const ABSENT: Probe = ("absent", None, None);
const UNSAFE: Probe = ("unsafe", None, None);

fn descriptor_path(file: &File) -> PathBuf {
    PathBuf::from("/proc/self/fd").join(file.as_raw_fd().to_string())
}

fn directory(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
}

fn pin_parent(path: &Path) -> io::Result<File> {
    let parent = path.parent().ok_or(ErrorKind::InvalidInput)?;
    let mut current = directory(Path::new("/"))?;
    // Missing descriptor-relative access is a probe failure, never evidence
    // that a clinical artifact is absent.
    let root_via_descriptor = descriptor_path(&current)
        .metadata()
        .map_err(|_| ErrorKind::InvalidData)?;
    if !same_inode(&current.metadata()?, &root_via_descriptor) {
        return Err(ErrorKind::InvalidData.into());
    }
    for component in parent.components() {
        match component {
            Component::RootDir => (),
            Component::Normal(name) => {
                current = directory(&descriptor_path(&current).join(name))?;
            }
            _ => return Err(ErrorKind::InvalidInput.into()),
        }
    }
    Ok(current)
}

fn same_inode(first: &Metadata, second: &Metadata) -> bool {
    (first.dev(), first.ino()) == (second.dev(), second.ino())
}

fn same_generation(first: &Metadata, second: &Metadata) -> bool {
    same_inode(first, second)
        && first.len() == second.len()
        && first.mtime() == second.mtime()
        && first.mtime_nsec() == second.mtime_nsec()
        && first.ctime() == second.ctime()
        && first.ctime_nsec() == second.ctime_nsec()
}

fn check_parent(path: &Path, pinned: &File) -> io::Result<()> {
    if same_inode(&pinned.metadata()?, &pin_parent(path)?.metadata()?) {
        Ok(())
    } else {
        Err(ErrorKind::InvalidData.into())
    }
}

fn probe_path(path: &Path, keys: &[Vec<u8>], require_encrypted: bool) -> io::Result<Probe> {
    let Some(name) = path.file_name() else {
        return Ok(UNSAFE);
    };
    let parent = match pin_parent(path) {
        Ok(parent) => parent,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(ABSENT),
        Err(error) => return Err(error),
    };
    let pinned_path = descriptor_path(&parent).join(name);
    let initial = match pinned_path.symlink_metadata() {
        Ok(metadata) if metadata.is_file() => metadata,
        Ok(_) => return Ok(UNSAFE),
        Err(error) if error.kind() == ErrorKind::NotFound => {
            check_parent(path, &parent)?;
            return Ok(ABSENT);
        }
        Err(error) => return Err(error),
    };
    let encrypted = if require_encrypted {
        true
    } else {
        // This read is only needed for callers diagnosing legacy plaintext.
        let mut file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(&pinned_path)?;
        if !same_generation(&initial, &file.metadata()?) {
            return Ok(UNSAFE);
        }
        has_encryption_magic(&mut file)?
    };
    let (size, _, digest) =
        stable_file_identity_impl(pinned_path.clone(), CHUNK_SIZE, keys, encrypted)?;
    check_parent(path, &parent)?;
    if !same_generation(&initial, &pinned_path.symlink_metadata()?) {
        return Ok(UNSAFE);
    }
    Ok((
        if encrypted { "authenticated" } else { "plain" },
        Some(size),
        Some(digest),
    ))
}

fn probe_one(raw: &[u8], keys: &[Vec<u8>], require_encrypted: bool) -> Probe {
    if raw.len() > MAX_PATH_BYTES
        || !raw.starts_with(b"/")
        || raw.ends_with(b"/")
        || raw.contains(&0)
        || raw
            .split(|byte| *byte == b'/')
            .any(|part| matches!(part, b"." | b".."))
    {
        return UNSAFE;
    }
    let path = Path::new(OsStr::from_bytes(raw));
    match probe_path(path, keys, require_encrypted) {
        Ok(result) => result,
        Err(_) => UNSAFE,
    }
}

fn stub_paths() -> TypeInfo {
    TypeInfo::builtin("list[bytes]")
}

fn stub_require_encrypted() -> TypeInfo {
    TypeInfo::builtin("bool")
}

fn stub_probe_rows() -> TypeInfo {
    TypeInfo::builtin("list[tuple[str, int | None, str | None]]")
}

inventory::submit! {
    PyFunctionInfo {
        name: "probe_media_recovery_files",
        args: &[
            ArgInfo { name: "paths", r#type: stub_paths },
            ArgInfo { name: "master_keys", r#type: stub_paths },
            ArgInfo { name: "require_encrypted", r#type: stub_require_encrypted },
        ],
        r#return: stub_probe_rows,
        doc: "Probe internal media paths in order, hashing verified generations with bounded buffers.",
        signature: Some("paths: list[bytes], master_keys: list[bytes], require_encrypted: bool = True"),
        module: None,
    }
}

#[pyfunction]
#[pyo3(signature = (paths, master_keys, require_encrypted=true))]
/// Probe internal media paths in order, hashing verified generations with bounded buffers.
pub(crate) fn probe_media_recovery_files(
    py: Python<'_>,
    paths: Vec<PyBackedBytes>,
    master_keys: Vec<PyBackedBytes>,
    require_encrypted: bool,
) -> PyResult<Vec<Probe>> {
    if paths.len() > MAX_BATCH
        || master_keys
            .iter()
            .any(|key| !matches!(key.len(), 16 | 24 | 32))
    {
        return Err(validation_error("Invalid media recovery probe batch"));
    }
    let keys: Vec<Vec<u8>> = master_keys
        .iter()
        .map(|key| key.as_ref().to_vec())
        .collect();
    Ok(py.allow_threads(|| {
        paths
            .iter()
            .map(|path| probe_one(path.as_ref(), &keys, require_encrypted))
            .collect()
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::encryption::format::{
        chunk_aad, chunk_nonce, master_key_id, parse_header, WRAP_AAD_V2_PREFIX,
    };
    use aes_gcm::aead::{Aead, KeyInit, Payload};
    use aes_gcm::{Aes256Gcm, Nonce};
    use base64::{engine::general_purpose::URL_SAFE, Engine};
    use serde_json::json;
    use sha2::{Digest, Sha256};
    use std::fs;
    use std::os::unix::fs::symlink;
    use std::process::Command;
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT_DIRECTORY: AtomicU64 = AtomicU64::new(0);

    struct Scratch(PathBuf);

    impl Scratch {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "endoreg-recovery-probe-{}-{}",
                std::process::id(),
                NEXT_DIRECTORY.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn distinguishes_missing_plaintext_and_unsafe_entries() {
        let scratch = Scratch::new();
        let file = scratch.0.join("regular");
        let alias = scratch.0.join("link");
        let missing = scratch.0.join("missing");
        fs::write(&file, b"abc").unwrap();
        symlink(&file, &alias).unwrap();
        assert_eq!(probe_one(missing.as_os_str().as_bytes(), &[], true), ABSENT);
        assert_eq!(probe_one(file.as_os_str().as_bytes(), &[], true), UNSAFE);
        assert_eq!(probe_one(alias.as_os_str().as_bytes(), &[], false), UNSAFE);
        let plain = probe_one(file.as_os_str().as_bytes(), &[], false);
        assert_eq!(plain.0, "plain");
        assert_eq!(plain.1, Some(3));
        assert_eq!(
            plain.2.as_deref(),
            Some("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        );
    }

    #[test]
    fn refuses_ancestor_symlinks_for_present_and_missing_files() {
        let scratch = Scratch::new();
        let directory = scratch.0.join("parent");
        let alias = scratch.0.join("link");
        fs::create_dir(&directory).unwrap();
        fs::write(directory.join("file"), b"secret").unwrap();
        symlink(&directory, &alias).unwrap();
        for name in ["file", "missing"] {
            assert_eq!(
                probe_one(alias.join(name).as_os_str().as_bytes(), &[], false),
                UNSAFE
            );
        }
    }

    fn encrypted_fixture(plaintext: &[u8], key: &[u8]) -> Vec<u8> {
        let chunk_size = 32;
        let dek = [7; 32];
        let wrap_nonce = [3; 12];
        let nonce_prefix = [9; 8];
        let key_id = master_key_id(key);
        let file_id = [6; 16];
        let aad = [WRAP_AAD_V2_PREFIX, &key_id, &file_id].concat();
        let wrapped = Aes256Gcm::new_from_slice(key)
            .unwrap()
            .encrypt(
                Nonce::from_slice(&wrap_nonce),
                Payload {
                    msg: &dek,
                    aad: &aad,
                },
            )
            .unwrap();
        let encoded = serde_json::to_vec(&json!({
            "algorithm": "AESGCM-chunked-v2",
            "chunk_size": chunk_size,
            "file_id": URL_SAFE.encode(file_id),
            "key_id": URL_SAFE.encode(key_id),
            "nonce_prefix": URL_SAFE.encode(nonce_prefix),
            "version": 2,
            "wrap_nonce": URL_SAFE.encode(wrap_nonce),
            "wrapped_dek": URL_SAFE.encode(wrapped)
        }))
        .unwrap();
        let header = parse_header(&encoded).unwrap();
        let cipher = Aes256Gcm::new_from_slice(&dek).unwrap();
        let mut output = b"LXENC01\n".to_vec();
        output.extend((encoded.len() as u32).to_be_bytes());
        output.extend_from_slice(&encoded);
        for (index, chunk) in plaintext.chunks(chunk_size).enumerate() {
            let nonce = chunk_nonce(&header, index as u64).unwrap();
            let aad = chunk_aad(
                &header,
                &encoded,
                (index + 1) * chunk_size >= plaintext.len(),
            );
            let record = cipher
                .encrypt(
                    Nonce::from_slice(&nonce),
                    Payload {
                        msg: chunk,
                        aad: &aad,
                    },
                )
                .unwrap();
            output.extend((record.len() as u32).to_be_bytes());
            output.extend(record);
        }
        output
    }

    #[test]
    fn verifies_ciphertext_and_refuses_wrong_key_tamper_and_truncation() {
        let scratch = Scratch::new();
        let path = scratch.0.join("asset");
        let bytes = path.as_os_str().as_bytes();
        let key = vec![12; 32];
        let plaintext = [21; 95];
        let mut ciphertext = encrypted_fixture(&plaintext, &key);
        fs::write(&path, &ciphertext).unwrap();
        let actual = probe_one(bytes, std::slice::from_ref(&key), true);
        assert_eq!(actual.0, "authenticated");
        assert_eq!(actual.2, Some(format!("{:x}", Sha256::digest(plaintext))));
        assert_eq!(probe_one(bytes, &[vec![13; 32]], true), UNSAFE);
        *ciphertext.last_mut().unwrap() ^= 1;
        fs::write(&path, &ciphertext).unwrap();
        assert_eq!(probe_one(bytes, std::slice::from_ref(&key), true), UNSAFE);
        ciphertext.pop();
        fs::write(&path, &ciphertext).unwrap();
        assert_eq!(probe_one(bytes, &[key], true), UNSAFE);
    }

    #[test]
    fn refuses_fifo_without_opening_it_and_rejects_grown_generations() {
        let scratch = Scratch::new();
        let fifo = scratch.0.join("fifo");
        assert!(Command::new("mkfifo")
            .arg(&fifo)
            .status()
            .unwrap()
            .success());
        assert_eq!(probe_one(fifo.as_os_str().as_bytes(), &[], false), UNSAFE);
        let file = scratch.0.join("file");
        fs::write(&file, b"initial").unwrap();
        let initial = file.metadata().unwrap();
        fs::write(&file, b"growing file").unwrap();
        assert!(!same_generation(&initial, &file.metadata().unwrap()));
    }
}
