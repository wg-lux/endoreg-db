//! Contract tests for `endoreg_atomic_stage::StageDirectory`.
//!
//! Feature `hub_intake_gateway`, criteria `crate_workspace_split` and
//! `gateway_fail_closed`. Uploads are written into `<root>/.incoming`, hashed
//! while streaming, checked against the declared size and the sender's digest,
//! then renamed into the root. A published `StagedFile` deletes itself on drop.
//!
//! Required dev-dependencies: `tokio = { version = "1", features = ["rt"] }` and
//! `sha2 = "0.10"`. Tests drive the async writer on a current-thread runtime and
//! check digests against `sha2`, independent of the crate's own hasher.

use std::fs;
use std::future::Future;
use std::os::unix::fs::{symlink, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

use endoreg_atomic_stage::{StageDirectory, StageError, StagedFile};
use sha2::{Digest, Sha256};
use tempfile::TempDir;

const LOCK_FILE: &str = ".gateway.lock";

fn block_on<F: Future>(future: F) -> F::Output {
    tokio::runtime::Builder::new_current_thread()
        .build()
        .expect("tokio runtime")
        .block_on(future)
}

fn root_with_mode(mode: u32) -> (TempDir, PathBuf) {
    let temp = TempDir::new().expect("temporary directory");
    let root = temp.path().join("staging");
    fs::create_dir(&root).expect("staging root");
    fs::set_permissions(&root, fs::Permissions::from_mode(mode)).expect("chmod root");
    // The kernel drops set-group-ID silently when the caller is not in the group.
    assert_eq!(
        mode_of(&root),
        mode,
        "test setup could not apply mode {mode:o}"
    );
    (temp, root)
}

fn private_root() -> (TempDir, PathBuf) {
    root_with_mode(0o700)
}

fn mode_of(path: &Path) -> u32 {
    fs::symlink_metadata(path)
        .expect("metadata")
        .permissions()
        .mode()
        & 0o7777
}

/// Visible staged files: everything in the root except dot entries.
fn published(root: &Path) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = fs::read_dir(root)
        .expect("read root")
        .map(|entry| entry.expect("entry").path())
        .filter(|path| {
            !path
                .file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with('.'))
        })
        .collect();
    files.sort();
    files
}

fn incoming(root: &Path) -> Vec<PathBuf> {
    let directory = root.join(".incoming");
    if !directory.exists() {
        return Vec::new();
    }
    let mut files: Vec<PathBuf> = fs::read_dir(directory)
        .expect("read incoming")
        .map(|entry| entry.expect("entry").path())
        .collect();
    files.sort();
    files
}

fn sha256_hex(data: &[u8]) -> String {
    Sha256::digest(data)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn open(root: &Path) -> StageDirectory {
    StageDirectory::open(root.to_path_buf()).expect("open staging directory")
}

/// Stage `chunks` with the matching size and digest.
fn stage(directory: &StageDirectory, chunks: &[&[u8]]) -> StagedFile {
    let all: Vec<u8> = chunks.concat();
    block_on(async {
        let mut writer = directory.writer(all.len() as u64).expect("writer");
        for chunk in chunks {
            writer.write(chunk).await.expect("write");
        }
        writer.publish(&sha256_hex(&all)).await.expect("publish")
    })
}

// ------------------------------------------------------------- publishing

#[test]
fn writes_via_incoming_then_renames_into_the_root() {
    let (_temp, root) = private_root();
    let directory = open(&root);
    let body = b"first chunk second chunk";

    let staged = block_on(async {
        let mut writer = directory.writer(body.len() as u64).expect("writer");
        writer.write(b"first chunk ").await.expect("write");
        writer.write(b"second chunk").await.expect("write");
        assert!(
            published(&root).is_empty(),
            "nothing is visible before publish"
        );
        assert_eq!(incoming(&root).len(), 1, "data goes to .incoming first");
        writer.publish(&sha256_hex(body)).await.expect("publish")
    });

    assert!(incoming(&root).is_empty(), "temporary file is renamed away");
    let [file] = published(&root).try_into().expect("one published file");
    assert_eq!(file.file_name().unwrap().to_str().unwrap(), staged.name);
    assert_eq!(fs::read(&file).unwrap(), body);
    assert_eq!(staged.size, body.len() as u64);
    assert_eq!(staged.digest, sha256_hex(body));
}

#[test]
fn dropping_a_staged_file_deletes_it() {
    let (_temp, root) = private_root();
    let directory = open(&root);
    let staged = stage(&directory, &[b"ciphertext"]);
    assert_eq!(published(&root).len(), 1);

    drop(staged);

    assert!(
        published(&root).is_empty(),
        "staged file is removed on drop"
    );
    assert!(incoming(&root).is_empty());
}

#[test]
fn hash_is_computed_while_streaming_large_uploads() {
    let (_temp, root) = private_root();
    let directory = open(&root);
    let chunk: Vec<u8> = (0..=255u8).cycle().take(64 * 1024).collect();
    let chunks: Vec<&[u8]> = std::iter::repeat_n(chunk.as_slice(), 48).collect();
    let all = chunks.concat();

    let staged = stage(&directory, &chunks);

    assert_eq!(staged.size, all.len() as u64);
    assert_eq!(staged.digest, sha256_hex(&all));
    assert_eq!(fs::read(root.join(&staged.name)).unwrap(), all);
}

#[test]
fn staged_names_are_unique_and_safe() {
    let (_temp, root) = private_root();
    let directory = open(&root);
    let mut names = std::collections::BTreeSet::new();
    let mut keep = Vec::new();
    for index in 0..200u32 {
        let staged = stage(&directory, &[&index.to_le_bytes()]);
        let name = staged.name.clone();
        assert!(!name.is_empty() && name.len() <= 128, "{name}");
        assert!(!name.starts_with('.'), "{name}");
        assert!(
            name.bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_'),
            "unsafe staged name {name}"
        );
        assert!(names.insert(name), "staged names must be unique");
        keep.push(staged);
    }
    assert_eq!(published(&root).len(), 200);
    drop(keep);
    assert!(published(&root).is_empty());
}

#[test]
fn concurrent_writers_publish_distinct_files() {
    let (_temp, root) = private_root();
    let directory = open(&root);

    let results: Vec<(String, Vec<u8>)> = std::thread::scope(|scope| {
        let handles: Vec<_> = (0..8u8)
            .map(|index| {
                let directory = &directory;
                let root = &root;
                scope.spawn(move || {
                    let body = vec![index; 64 * 1024];
                    let staged = stage(directory, &[&body[..32 * 1024], &body[32 * 1024..]]);
                    assert_eq!(fs::read(root.join(&staged.name)).unwrap(), body);
                    (staged.name.clone(), body)
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|handle| handle.join().unwrap())
            .collect()
    });

    let names: std::collections::BTreeSet<_> = results.iter().map(|(name, _)| name).collect();
    assert_eq!(names.len(), 8, "every writer got its own name");
    assert!(published(&root).is_empty(), "every staged file was dropped");
    assert!(incoming(&root).is_empty());
}

// ------------------------------------------------- size and digest checks

#[test]
fn writing_beyond_the_declared_size_fails_and_leaves_nothing() {
    let (_temp, root) = private_root();
    let directory = open(&root);

    block_on(async {
        let mut writer = directory.writer(4).expect("writer");
        writer.write(b"abcd").await.expect("declared bytes");
        assert!(matches!(
            writer.write(b"e").await,
            Err(StageError::LengthMismatch)
        ));
    });

    assert!(incoming(&root).is_empty());
    assert!(published(&root).is_empty());
}

#[test]
fn publishing_a_short_upload_fails_and_leaves_nothing() {
    let (_temp, root) = private_root();
    let directory = open(&root);

    let result = block_on(async {
        let mut writer = directory.writer(8).expect("writer");
        writer.write(b"abcd").await.expect("write");
        writer.publish(&sha256_hex(b"abcd")).await
    });

    assert!(matches!(result, Err(StageError::LengthMismatch)));
    assert!(incoming(&root).is_empty());
    assert!(published(&root).is_empty());
}

#[test]
fn digest_mismatch_is_rejected_and_leaves_nothing() {
    let (_temp, root) = private_root();
    let directory = open(&root);
    let body = b"ciphertext";
    let mut tampered = body.to_vec();
    tampered[0] ^= 1;

    for expected in [
        sha256_hex(&tampered),
        sha256_hex(body).to_uppercase(),
        String::new(),
        "0".repeat(64),
    ] {
        let result = block_on(async {
            let mut writer = directory.writer(body.len() as u64).expect("writer");
            writer.write(body).await.expect("write");
            writer.publish(&expected).await
        });
        assert!(
            matches!(result, Err(StageError::DigestMismatch)),
            "digest {expected:?} must be rejected"
        );
    }

    assert!(incoming(&root).is_empty());
    assert!(published(&root).is_empty());
}

#[test]
fn abandoned_writer_leaves_nothing() {
    let (_temp, root) = private_root();
    let directory = open(&root);

    block_on(async {
        let mut writer = directory.writer(64).expect("writer");
        writer.write(b"partial").await.expect("write");
        drop(writer);
    });

    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        block_on(async {
            let mut writer = directory.writer(64).expect("writer");
            writer.write(b"partial").await.expect("write");
            panic!("simulated failure while streaming");
        })
    }));
    assert!(panicked.is_err());

    assert!(incoming(&root).is_empty(), "no temporary file survives");
    assert!(published(&root).is_empty(), "nothing was published");
}

// ------------------------------------------------------------- permissions

#[test]
fn private_root_stages_files_with_mode_0600() {
    let (_temp, root) = private_root();
    let directory = open(&root);

    let staged = block_on(async {
        let mut writer = directory.writer(1).expect("writer");
        writer.write(b"x").await.expect("write");
        let [temporary] = incoming(&root).try_into().expect("one temporary file");
        assert_eq!(mode_of(&temporary) & 0o077, 0, "temporary file is private");
        writer.publish(&sha256_hex(b"x")).await.expect("publish")
    });

    assert_eq!(mode_of(&root.join(&staged.name)), 0o600);
}

#[test]
fn setgid_root_stages_group_readable_files_in_the_root_group() {
    let (_temp, root) = root_with_mode(0o2750);
    let directory = open(&root);

    let staged = stage(&directory, &[b"x"]);

    let path = root.join(&staged.name);
    assert_eq!(mode_of(&path), 0o640);
    assert_eq!(
        fs::metadata(&path).unwrap().gid(),
        fs::metadata(&root).unwrap().gid(),
        "the receiver group must own the staged file"
    );
}

#[test]
fn rejects_unsafe_root_permissions() {
    for mode in [
        0o755, 0o750, 0o770, 0o777, 0o711, 0o701, 0o705, 0o2770, 0o2755, 0o2777,
    ] {
        let (_temp, root) = root_with_mode(mode);
        assert!(
            StageDirectory::open(root.clone()).is_err(),
            "mode {mode:o} must be rejected"
        );
        // Restore write access so TempDir can clean up.
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        assert!(
            published(&root).is_empty(),
            "mode {mode:o}: nothing created"
        );
    }
}

#[test]
fn incoming_directory_is_created_privately() {
    let (_temp, root) = private_root();
    open(&root);
    let incoming_dir = root.join(".incoming");
    assert!(incoming_dir.symlink_metadata().unwrap().is_dir());
    assert_eq!(mode_of(&incoming_dir) & 0o777, 0o700);
}

#[test]
fn rejects_a_shared_incoming_directory() {
    let (_temp, root) = private_root();
    let incoming_dir = root.join(".incoming");
    fs::create_dir(&incoming_dir).unwrap();
    fs::set_permissions(&incoming_dir, fs::Permissions::from_mode(0o755)).unwrap();

    assert!(StageDirectory::open(root).is_err());
}

#[test]
fn rejects_relative_and_missing_roots() {
    let temp = TempDir::new().unwrap();
    assert!(StageDirectory::open(temp.path().join("absent")).is_err());
    assert!(StageDirectory::open(PathBuf::from("relative/staging")).is_err());
}

#[test]
fn rejects_a_file_as_root() {
    let temp = TempDir::new().unwrap();
    let file = temp.path().join("file");
    fs::write(&file, b"").unwrap();
    fs::set_permissions(&file, fs::Permissions::from_mode(0o700)).unwrap();

    assert!(StageDirectory::open(file).is_err());
}

// ---------------------------------------------------------------- symlinks

#[test]
fn refuses_a_symlinked_root() {
    let (temp, root) = private_root();
    let link = temp.path().join("link");
    symlink(&root, &link).unwrap();

    assert!(StageDirectory::open(link).is_err());
    assert!(
        !root.join(".incoming").exists(),
        "nothing created through the link"
    );
}

#[test]
fn refuses_a_symlinked_incoming_directory() {
    let (temp, root) = private_root();
    let elsewhere = temp.path().join("elsewhere");
    fs::create_dir(&elsewhere).unwrap();
    fs::set_permissions(&elsewhere, fs::Permissions::from_mode(0o700)).unwrap();
    symlink(&elsewhere, root.join(".incoming")).unwrap();

    assert!(StageDirectory::open(root).is_err());
}

// -------------------------------------------------- exclusivity and recovery

#[test]
fn a_second_gateway_cannot_open_a_root_in_use() {
    let (_temp, root) = private_root();
    let first = open(&root);

    assert!(
        StageDirectory::open(root.clone()).is_err(),
        "a second instance would delete the first one's live uploads"
    );

    drop(first);
    open(&root);
}

#[test]
fn opening_removes_orphaned_gateway_files_only() {
    let (temp, root) = private_root();
    open(&root);
    fs::write(root.join("hub-orphan-published"), b"old").unwrap();
    fs::write(root.join(".incoming").join("hub-orphan-partial"), b"old").unwrap();
    fs::write(root.join("operator-note"), b"keep").unwrap();
    let victim = temp.path().join("victim");
    fs::write(&victim, b"keep").unwrap();
    symlink(&victim, root.join("hub-planted-link")).unwrap();

    open(&root);

    assert!(!root.join("hub-orphan-published").exists());
    assert!(!root.join(".incoming").join("hub-orphan-partial").exists());
    assert_eq!(fs::read(root.join("operator-note")).unwrap(), b"keep");
    assert!(root.join(LOCK_FILE).exists());
    assert_eq!(
        fs::read(&victim).unwrap(),
        b"keep",
        "cleanup must not follow a planted symlink"
    );
}
