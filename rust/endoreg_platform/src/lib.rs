//! Descriptor-based filesystem operations with explicit platform boundaries.

use std::ffi::CStr;
use std::fs::{File, OpenOptions};
use std::io;
use std::mem::MaybeUninit;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

pub fn duplicate_descriptor(fd: i32) -> io::Result<File> {
    // SAFETY: fcntl validates the integer descriptor and returns a fresh
    // close-on-exec descriptor on success.
    let duplicate = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 0) };
    if duplicate < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: This process owns the new descriptor returned by fcntl.
    Ok(unsafe { File::from_raw_fd(duplicate) })
}

pub fn current_effective_uid() -> u32 {
    // SAFETY: geteuid has no arguments or preconditions.
    unsafe { libc::geteuid() }
}

pub fn open_nonblocking_read(path: &Path, follow_links: bool) -> io::Result<File> {
    let nofollow = if follow_links { 0 } else { libc::O_NOFOLLOW };
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | nofollow)
        .open(path)
}

pub fn open_directory(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY)
        .open(path)
}

pub fn dir_entry_is_directory(directory: &File, name: &CStr) -> io::Result<bool> {
    let mut metadata = MaybeUninit::<libc::stat>::uninit();
    // SAFETY: The directory descriptor and name live through the call.
    let status = unsafe {
        libc::fstatat(
            directory.as_raw_fd(),
            name.as_ptr(),
            metadata.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    if status < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: A successful fstatat initialized the buffer.
    Ok(unsafe { metadata.assume_init() }.st_mode & libc::S_IFMT == libc::S_IFDIR)
}

pub fn open_child_directory(directory: &File, name: &CStr) -> io::Result<File> {
    // SAFETY: The descriptor and name live through the call.
    let fd = unsafe {
        libc::openat(
            directory.as_raw_fd(),
            name.as_ptr(),
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: This process owns the descriptor returned by openat.
    Ok(unsafe { File::from_raw_fd(fd) })
}

pub fn missing_descriptor_entry(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::ENOENT | libc::ENOTDIR | libc::EBADF | libc::ELOOP)
    )
}

pub fn missing_private_file(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::ENOENT | libc::ENOTDIR | libc::ELOOP | libc::ENXIO)
    )
}

pub fn invalid_path_error() -> io::Error {
    io::Error::from_raw_os_error(libc::EINVAL)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Access {
    Read,
    Write,
    Execute,
}

pub fn path_access(path: &CStr, access: Access) -> bool {
    let mode = match access {
        Access::Read => libc::R_OK,
        Access::Write => libc::W_OK,
        Access::Execute => libc::X_OK,
    };
    // SAFETY: The C string lives through this read-only access check.
    unsafe { libc::access(path.as_ptr(), mode) == 0 }
}

#[derive(Debug)]
pub struct UnsupportedPlatformError;

impl std::fmt::Display for UnsupportedPlatformError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("Linux descriptor-relative recovery paths are unavailable")
    }
}

impl std::error::Error for UnsupportedPlatformError {}

#[cfg(target_os = "linux")]
pub fn open_recovery_directory(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_PATH | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(path)
}

#[cfg(not(target_os = "linux"))]
pub fn open_recovery_directory(_path: &Path) -> io::Result<File> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        UnsupportedPlatformError,
    ))
}

#[cfg(target_os = "linux")]
pub fn descriptor_path(file: &File) -> io::Result<PathBuf> {
    Ok(PathBuf::from("/proc/self/fd").join(file.as_raw_fd().to_string()))
}

#[cfg(not(target_os = "linux"))]
pub fn descriptor_path(_file: &File) -> io::Result<PathBuf> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        UnsupportedPlatformError,
    ))
}

#[cfg(all(test, not(target_os = "linux")))]
#[test]
fn unsupported_operations_fail_closed() {
    let error = open_recovery_directory(Path::new("/")).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::Unsupported);
    assert!(error
        .get_ref()
        .is_some_and(|error| error.is::<UnsupportedPlatformError>()));
}
