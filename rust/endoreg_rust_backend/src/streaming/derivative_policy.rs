use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

#[derive(Debug, PartialEq, Eq)]
enum StreamableDisposition {
    Sync,
    ClearStalePath,
    Ignore,
}

impl StreamableDisposition {
    fn as_str(&self) -> &'static str {
        match self {
            Self::Sync => "sync",
            Self::ClearStalePath => "clear_stale_path",
            Self::Ignore => "ignore",
        }
    }
}

fn streamable_disposition(
    include: bool,
    streamable_storage: bool,
    named_source: bool,
    has_legacy_path: bool,
) -> StreamableDisposition {
    match (include && named_source, streamable_storage, has_legacy_path) {
        (true, true, _) => StreamableDisposition::Sync,
        (true, false, true) => StreamableDisposition::ClearStalePath,
        _ => StreamableDisposition::Ignore,
    }
}

/// Decide the legacy streamable artifact disposition from resolved metadata.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_streamable_artifact_disposition(
    include: bool,
    streamable_storage: bool,
    named_source: bool,
    has_legacy_path: bool,
) -> &'static str {
    streamable_disposition(include, streamable_storage, named_source, has_legacy_path).as_str()
}

fn valid_segment_name(name: &str, allow_backslash: bool) -> bool {
    name.starts_with("seg_")
        && name.ends_with(".ts")
        && !name.contains('/')
        && (allow_backslash || !name.contains('\\'))
}

/// Validate an HTTP Live Streaming segment basename after boundary normalization.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn is_hls_segment_name(name: &Bound<'_, PyString>, allow_backslash: bool) -> bool {
    valid_segment_name(&name.to_string_lossy(), allow_backslash)
}

/// Assemble the HTTP Live Streaming (HLS) FFmpeg command from resolved options.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn hls_ffmpeg_command<'py>(
    executable: Bound<'py, PyString>,
    input: Bound<'py, PyString>,
    encoder_args: Vec<Bound<'py, PyString>>,
    profile_and_rate: (
        Bound<'py, PyString>,
        Bound<'py, PyString>,
        Bound<'py, PyString>,
    ),
    video_format: (
        Bound<'py, PyString>,
        Bound<'py, PyString>,
        Bound<'py, PyString>,
    ),
    output_options: (
        Bound<'py, PyString>,
        Bound<'py, PyString>,
        Bound<'py, PyString>,
        Bound<'py, PyString>,
    ),
) -> Vec<Bound<'py, PyString>> {
    let py = executable.py();
    let arg = |value: &str| PyString::new_bound(py, value);
    let (profile, max_rate, buffer_size) = profile_and_rate;
    let (pixel_format, video_filter, color_range) = video_format;
    let (key_info, segment_base_url, segment_pattern, playlist) = output_options;
    let mut command = vec![
        executable,
        arg("-hide_banner"),
        arg("-y"),
        arg("-i"),
        input,
        arg("-map"),
        arg("0:v:0"),
    ];
    command.extend(encoder_args);
    command.extend([
        arg("-profile:v"),
        profile,
        arg("-maxrate"),
        max_rate,
        arg("-bufsize"),
        buffer_size,
        arg("-pix_fmt"),
        pixel_format,
        arg("-vf"),
        video_filter,
        arg("-color_range"),
        color_range,
        arg("-fps_mode"),
        arg("passthrough"),
        arg("-enc_time_base"),
        arg("demux"),
        arg("-an"),
        arg("-f"),
        arg("hls"),
        arg("-hls_time"),
        arg("4"),
        arg("-hls_playlist_type"),
        arg("vod"),
        arg("-hls_key_info_file"),
        key_info,
        arg("-hls_base_url"),
        segment_base_url,
        arg("-hls_segment_filename"),
        segment_pattern,
        playlist,
    ]);
    command
}

#[cfg(test)]
mod tests {
    use super::{streamable_disposition, valid_segment_name, StreamableDisposition};

    #[test]
    fn disposition_requires_inclusion_and_a_named_source() {
        for (include, named_source) in [(false, false), (false, true), (true, false)] {
            assert_eq!(
                streamable_disposition(include, true, named_source, true),
                StreamableDisposition::Ignore
            );
        }
        assert_eq!(
            streamable_disposition(true, true, true, true),
            StreamableDisposition::Sync
        );
        assert_eq!(
            streamable_disposition(true, true, true, false),
            StreamableDisposition::Sync
        );
        assert_eq!(
            streamable_disposition(true, false, true, true),
            StreamableDisposition::ClearStalePath
        );
        assert_eq!(
            streamable_disposition(true, false, true, false),
            StreamableDisposition::Ignore
        );
    }

    #[test]
    fn direct_requests_reject_backslashes_in_existing_segment_basenames() {
        for name in ["seg_000.ts", "seg_ß..ts"] {
            assert!(valid_segment_name(name, false));
        }
        for name in ["seg_000.TS", "seg_000.ts/", "seg_a/seg_b.ts", "a.ts", ""] {
            assert!(!valid_segment_name(name, true));
        }
        assert!(valid_segment_name(r"seg_a\b.ts", true));
        assert!(!valid_segment_name(r"seg_a\b.ts", false));
    }
}
