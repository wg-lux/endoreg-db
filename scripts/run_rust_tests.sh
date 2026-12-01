#!/usr/bin/env bash
# Run the native crate's Rust unit tests; extra arguments are passed to cargo test.
#
# PyO3's extension-module feature is opt-in (enabled by maturin only), so test
# binaries link libpython through PyO3's default linkage without extra flags.
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_root"

cargo test --manifest-path rust/endoreg_rust_backend/Cargo.toml "$@"
