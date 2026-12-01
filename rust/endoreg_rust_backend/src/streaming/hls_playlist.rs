use crate::runtime::python_text::python_splitlines;
use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

const KEY_TAG: &str = "#EXT-X-KEY:";
const LOCAL_KEY_REFERENCE: &str = "URI=\"./.profile-validation.key\"";

fn segment_references(playlist: &str) -> Vec<String> {
    python_splitlines(playlist)
        .filter(|line| !line.starts_with('#'))
        .map(|line| {
            // Python's str.strip also recognizes the four ASCII information separators.
            line.trim_matches(|character: char| {
                character.is_whitespace() || matches!(character, '\x1c'..='\x1f')
            })
        })
        .filter(|line| !line.is_empty())
        .map(str::to_owned)
        .collect()
}

fn rewrite_key_reference(line: &str) -> Option<String> {
    for (index, prefix) in line.match_indices("URI=\"") {
        let value_start = index + prefix.len();
        if let Some(length) = line[value_start..].find('"') {
            if length > 0 {
                let value_end = value_start + length + 1;
                return Some(format!(
                    "{}{LOCAL_KEY_REFERENCE}{}",
                    &line[..index],
                    &line[value_end..]
                ));
            }
        }
    }
    None
}

fn validation_playlist_plan(playlist: &str) -> (Vec<String>, Vec<usize>, Option<&'static str>) {
    let mut lines = Vec::new();
    let mut segment_indices = Vec::new();
    let mut key_rewritten = false;
    for line in python_splitlines(playlist) {
        if line.starts_with(KEY_TAG) {
            let Some(rewritten) = rewrite_key_reference(line) else {
                return (
                    lines,
                    segment_indices,
                    Some("HLS playlist key URI is missing"),
                );
            };
            lines.push(rewritten);
            key_rewritten = true;
        } else {
            if !line.is_empty() && !line.starts_with('#') {
                segment_indices.push(lines.len());
            }
            lines.push(line.to_owned());
        }
    }
    let error = (!key_rewritten).then_some("HLS playlist has no encryption key declaration");
    (lines, segment_indices, error)
}

/// Collect segment references for HTTP Live Streaming readiness checks.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn hls_playlist_segment_references(py: Python<'_>, playlist: &str) -> Vec<String> {
    py.allow_threads(|| segment_references(playlist))
}

/// Plan local HTTP Live Streaming validation: ordered lines, segment line indices,
/// and an optional error after the processed prefix's storage checks.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn hls_validation_playlist_plan(
    py: Python<'_>,
    playlist: &str,
) -> (Vec<String>, Vec<usize>, Option<&'static str>) {
    py.allow_threads(|| validation_playlist_plan(playlist))
}

#[cfg(test)]
mod tests {
    use super::{segment_references, validation_playlist_plan};

    #[test]
    fn preserves_timing_tags_and_only_rewrites_first_nonempty_key_attribute() {
        let (lines, indices, error) = validation_playlist_plan(concat!(
            "#EXTM3U\r\n#EXT-X-KEY:METHOD=AES-128,URI=\"\",URI=\"/key\",URI=\"other\",IV=0x01\r\n",
            "#EXTINF:4.250,\u{85}/api/segments/seg_000.ts?revision=1\r\n\r\n#EXT-X-ENDLIST\n",
        ));
        assert_eq!(
            lines,
            [
                "#EXTM3U",
                "#EXT-X-KEY:METHOD=AES-128,URI=\"\",URI=\"./.profile-validation.key\",URI=\"other\",IV=0x01",
                "#EXTINF:4.250,",
                "/api/segments/seg_000.ts?revision=1",
                "",
                "#EXT-X-ENDLIST",
            ]
        );
        assert_eq!(indices, [3]);
        assert_eq!(error, None);
    }

    #[test]
    fn preserves_prefix_storage_validation_order_for_key_errors() {
        for (invalid_tail, expected_error) in [
            ("", "HLS playlist has no encryption key declaration"),
            (
                "#EXT-X-KEY:URI=\"\"\nseg_001.ts",
                "HLS playlist key URI is missing",
            ),
        ] {
            let (lines, indices, error) =
                validation_playlist_plan(&format!("#EXTM3U\nseg_000.ts\n{invalid_tail}"));
            assert_eq!(lines, ["#EXTM3U", "seg_000.ts"]);
            assert_eq!(indices, [1]);
            assert_eq!(error, Some(expected_error));
        }
    }

    #[test]
    fn readiness_preserves_reference_order_and_python_whitespace_rules() {
        assert_eq!(
            segment_references(
                "#EXTM3U\r\n  seg_001.ts?x=1\t\u{2028}\n\u{a0}\x1f\rseg_000.ts\x0b #legacy\r\n"
            ),
            ["seg_001.ts?x=1", "seg_000.ts", "#legacy"]
        );
    }
}
