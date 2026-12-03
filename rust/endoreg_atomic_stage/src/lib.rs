#![forbid(unsafe_code)]

use endoreg_crypto::StreamingSha256;
use serde_json::json;
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use tempfile::{Builder, NamedTempFile};
use tokio::io::{AsyncWriteExt, BufWriter};

const FILE_PREFIX: &str = "hub-";

pub struct StageDirectory {
    root: PathBuf,
    incoming: PathBuf,
    mode: u32,
    _lock: File,
}

impl StageDirectory {
    pub fn open(root: PathBuf) -> io::Result<Self> {
        let metadata = root.symlink_metadata()?;
        let mode = metadata.permissions().mode() & 0o7777;
        let file_mode = match mode {
            0o700 => 0o600,
            0o2750 => 0o640,
            _ => return Err(io::Error::other("staging directory has unsafe permissions")),
        };
        if !root.is_absolute() || !metadata.is_dir() {
            return Err(io::Error::other(
                "staging root must be an absolute directory",
            ));
        }
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(root.join(".gateway.lock"))?;
        lock.try_lock().map_err(io::Error::other)?;

        let incoming = root.join(".incoming");
        match fs::DirBuilder::new().mode(0o700).create(&incoming) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error),
        }
        let private = incoming.symlink_metadata()?;
        if !private.is_dir() || private.permissions().mode() & 0o777 != 0o700 {
            return Err(io::Error::other("incoming directory is not private"));
        }
        // The exclusive directory lock rules out another gateway with live attempts.
        for directory in [&root, &incoming] {
            for entry in fs::read_dir(directory)? {
                let entry = entry?;
                if entry.file_type()?.is_file()
                    && entry.file_name().to_string_lossy().starts_with(FILE_PREFIX)
                {
                    if !remove(&entry.path()) {
                        return Err(io::Error::other(
                            "could not remove orphaned gateway staging",
                        ));
                    }
                }
            }
        }
        Ok(Self {
            root,
            incoming,
            mode: file_mode,
            _lock: lock,
        })
    }

    pub fn writer(&self, size: u64) -> io::Result<StageWriter<'_>> {
        let temporary = Builder::new()
            .prefix(FILE_PREFIX)
            .rand_bytes(24)
            .tempfile_in(&self.incoming)?;
        let file = tokio::fs::File::from_std(temporary.as_file().try_clone()?);
        Ok(StageWriter {
            directory: self,
            temporary,
            file: BufWriter::with_capacity(1024 * 1024, file),
            remaining: size,
            size,
            digest: StreamingSha256::new(),
        })
    }
}

pub struct StageWriter<'a> {
    directory: &'a StageDirectory,
    temporary: NamedTempFile,
    file: BufWriter<tokio::fs::File>,
    remaining: u64,
    size: u64,
    digest: StreamingSha256,
}

#[derive(Debug)]
pub enum StageError {
    LengthMismatch,
    DigestMismatch,
    Io(io::Error),
}

impl From<io::Error> for StageError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl StageWriter<'_> {
    pub async fn write(&mut self, data: &[u8]) -> Result<(), StageError> {
        self.remaining = self
            .remaining
            .checked_sub(data.len() as u64)
            .ok_or(StageError::LengthMismatch)?;
        self.file.write_all(data).await?;
        self.digest.update(data);
        Ok(())
    }

    pub async fn publish(mut self, expected: &str) -> Result<StagedFile, StageError> {
        if self.remaining != 0 {
            return Err(StageError::LengthMismatch);
        }
        let digest = self.digest.hexdigest();
        if digest != expected {
            return Err(StageError::DigestMismatch);
        }
        self.file.flush().await?;
        self.file
            .get_ref()
            .set_permissions(fs::Permissions::from_mode(self.directory.mode))
            .await?;
        self.file.get_ref().sync_all().await?;
        let name = self
            .temporary
            .path()
            .file_name()
            .and_then(|value| value.to_str())
            .ok_or_else(|| io::Error::other("tempfile did not provide a staging name"))?
            .to_owned();
        let path = self.directory.root.join(&name);
        // Persist without replacing any pre-existing name.
        self.temporary
            .persist_noclobber(&path)
            .map_err(|e| e.error)?;
        let staged = StagedFile {
            name,
            path,
            size: self.size,
            digest,
        };
        tokio::fs::File::open(&self.directory.root)
            .await?
            .sync_all()
            .await?;
        Ok(staged)
    }
}

pub struct StagedFile {
    pub name: String,
    path: PathBuf,
    pub size: u64,
    pub digest: String,
}

fn remove(path: &Path) -> bool {
    let removed = fs::remove_file(path);
    let ok = removed.is_ok();
    println!(
        "{}",
        json!({
            "event": "hub_gateway.staging_cleanup",
            "removed": ok,
            "error_kind": removed.err().map(|error| format!("{:?}", error.kind()))
        })
    );
    ok
}

impl Drop for StagedFile {
    fn drop(&mut self) {
        remove(&self.path);
    }
}
