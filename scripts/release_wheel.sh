#!/usr/bin/env bash
# Build, smoke-test and check EndoReg release distributions.
# Single recipe for local release work and .github/workflows/publish.yml.
#
#   scripts/release_wheel.sh build <target> <out_dir>
#       target: linux-x86_64 | linux-aarch64 | macos-x86_64 | macos-aarch64 | sdist
#   scripts/release_wheel.sh smoke <wheel>
#   scripts/release_wheel.sh check <out_dir>
#   scripts/release_wheel.sh rehearse <wheel> [clinical]
#   scripts/release_wheel.sh matrix <out_dir>
#
# Linux wheels build in a pinned manylinux2014 container (podman or docker;
# override with CONTAINER_ENGINE). ARM64 cross-compiles with Zig. Linux smokes
# install the wheel in a pinned, network-less Python container of the wheel's
# architecture; ARM64 smokes on an x86-64 host need QEMU user emulation.
# macOS wheels build and smoke on a macOS host of the matching architecture.
set -euo pipefail

readonly MATURIN_IMAGE="ghcr.io/pyo3/maturin:v1.15.0@sha256:1c897d72a79c083cdea8829662f7b28e7657cf5b0d7f44fb4231e55998cf52ed"
readonly PYTHON_IMAGE="docker.io/library/python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64"
readonly ZIGLANG_VERSION="0.15.1"
readonly CARGO_CACHE_VOLUME="endoreg-wheel-cargo-registry"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly REPO_ROOT
readonly SMOKE_SCRIPT="$REPO_ROOT/scripts/smoke_native_wheel.py"
readonly API_SURFACE="$REPO_ROOT/tests/rust_backend/native_api_surface.json"
readonly HOST_PYTHON="${PYTHON:-python3.12}"

die() {
	echo "release_wheel: $*" >&2
	exit 1
}

usage() {
	sed -n '2,14p' "${BASH_SOURCE[0]}" >&2
	exit 2
}

engine() {
	if [ -n "${CONTAINER_ENGINE:-}" ]; then
		echo "$CONTAINER_ENGINE"
	elif command -v podman >/dev/null 2>&1; then
		echo podman
	elif command -v docker >/dev/null 2>&1; then
		echo docker
	else
		die "Linux wheels need podman or docker (or set CONTAINER_ENGINE)"
	fi
}

absolute_dir() {
	mkdir -p "$1"
	(cd "$1" && pwd)
}

require_macos() {
	local arch="$1"
	[ "$(uname -s)" = Darwin ] || die "macOS wheels must be built and smoked on a macOS host"
	local host_arch
	host_arch="$(uname -m)"
	if [ "$host_arch" = arm64 ]; then host_arch=aarch64; fi
	[ "$host_arch" = "$arch" ] || die "macOS $arch wheel needs a $arch macOS host (this host is $host_arch)"
}

build_linux() {
	local arch="$1" out="$2" zig=""
	if [ "$arch" = aarch64 ]; then zig="--zig"; fi
	"$(engine)" run --rm --platform linux/amd64 \
		-v "$REPO_ROOT:/io:ro" -v "$out:/out" \
		-v "$CARGO_CACHE_VOLUME:/root/.cargo/registry" \
		-e ARCH="$arch" -e ZIG="$zig" -e ZIGLANG_VERSION="$ZIGLANG_VERSION" \
		-w /io --entrypoint bash "$MATURIN_IMAGE" -c '
			set -euo pipefail
			export PATH="/opt/python/cp312-cp312/bin:$PATH"
			if [ -n "$ZIG" ]; then
				rustup target add "$ARCH-unknown-linux-gnu"
				python3.12 -m pip install --quiet --root-user-action=ignore "ziglang==$ZIGLANG_VERSION"
			fi
			maturin build --release --locked --interpreter python3.12 \
				--compatibility manylinux2014 $ZIG --target "$ARCH-unknown-linux-gnu" \
				--target-dir /tmp/target --out /out'
}

build_macos() {
	local arch="$1" out="$2"
	require_macos "$arch"
	(cd "$REPO_ROOT" && maturin build --release --locked --interpreter "$HOST_PYTHON" \
		--target "$arch-apple-darwin" --out "$out")
}

build() {
	[ $# -eq 2 ] || usage
	local out
	out="$(absolute_dir "$2")"
	case "$1" in
	linux-x86_64 | linux-aarch64) build_linux "${1#linux-}" "$out" ;;
	macos-x86_64 | macos-aarch64) build_macos "${1#macos-}" "$out" ;;
	sdist) (cd "$REPO_ROOT" && maturin sdist --out "$out") ;;
	*) usage ;;
	esac
}

smoke_linux() {
	local platform="$1" wheel="$2" eng
	eng="$(engine)"
	"$eng" run --rm --network none --platform "$platform" "$PYTHON_IMAGE" true ||
		die "cannot run $platform containers; enable QEMU user emulation (NixOS: boot.binfmt.emulatedSystems = [ \"aarch64-linux\" ]; Ubuntu: apt-get install qemu-user-static)"
	"$eng" run --rm --network none --platform "$platform" \
		-v "$wheel:/dist/$(basename "$wheel"):ro" \
		-v "$SMOKE_SCRIPT:/smoke/smoke_native_wheel.py:ro" \
		-v "$API_SURFACE:/smoke/native_api_surface.json:ro" \
		-w /tmp "$PYTHON_IMAGE" sh -c '
			set -eu
			python -m venv /tmp/wheel-smoke
			/tmp/wheel-smoke/bin/pip install --quiet --no-deps /dist/*.whl
			/tmp/wheel-smoke/bin/python -I /smoke/smoke_native_wheel.py /smoke/native_api_surface.json'
}

smoke_macos() {
	local arch="$1" wheel="$2" venv
	require_macos "$arch"
	venv="$(mktemp -d)"
	"$HOST_PYTHON" -m venv "$venv"
	"$venv/bin/python" -m pip install --quiet --no-deps "$wheel"
	(cd "$venv" && "$venv/bin/python" -I "$SMOKE_SCRIPT" "$API_SURFACE")
}

smoke() {
	[ $# -eq 1 ] || usage
	[ -f "$1" ] || die "wheel not found: $1"
	local wheel
	wheel="$(absolute_dir "$(dirname "$1")")/$(basename "$1")"
	case "$(basename "$wheel")" in
	*manylinux*_x86_64.whl) smoke_linux linux/amd64 "$wheel" ;;
	*manylinux*_aarch64.whl) smoke_linux linux/arm64 "$wheel" ;;
	*macosx*_x86_64.whl) smoke_macos x86_64 "$wheel" ;;
	*macosx*_arm64.whl) smoke_macos aarch64 "$wheel" ;;
	*) die "unsupported wheel platform: $(basename "$wheel")" ;;
	esac
	echo "release_wheel: smoke passed for $(basename "$wheel")"
}

rehearse() (
	[ "$#" -eq 1 ] || { [ "$#" -eq 2 ] && [ "$2" = clinical ]; } || usage
	[ -f "$1" ] || die "wheel not found: $1"
	local wheel tmp profile="" modes=(fresh upgrade) install_args=()
	wheel="$(realpath "$1")"
	if [ "$#" -eq 2 ]; then
		profile="[cpu]"
		install_args=(--torch-backend cpu)
		modes=(clinical)
	fi
	tmp="$(mktemp -d /tmp/endoreg-wheel.XXXXXXXX)"
	cleanup_rehearsal() {
		if [ -f "$tmp/db/postmaster.pid" ]; then
			pg_ctl -D "$tmp/db" -m fast -w stop || exit 1
		fi
		rm -rf "$tmp"
	}
	trap cleanup_rehearsal EXIT
	cd "$tmp"
	uv venv --python "$HOST_PYTHON" venv
	uv pip install --no-config --python venv/bin/python "${install_args[@]}" "$wheel$profile"
	uv pip check --python venv/bin/python
	unset PGHOSTADDR PGSERVICE PGOPTIONS PGDATABASE
	initdb -D db -U rehearsal --auth-local=trust --auth-host=reject --no-locale -E UTF8 >/dev/null
	pg_ctl -D db -l postgres.log -o "-k $tmp -p 5432 -c listen_addresses=''" -w start
	for mode in "${modes[@]}"; do
		echo "Rehearsing $mode on private PostgreSQL"
		createdb -h "$tmp" -p 5432 -U rehearsal "$mode"
		env -i PATH="$PATH" HOME="$tmp" LANG=C.UTF-8 LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
			venv/bin/python -I "$REPO_ROOT/scripts/rehearse_wheel.py" "$mode" 2>&1 | tee "$mode.log"
		if grep -Fq 'redaction_primary_detection_failed' "$mode.log"; then
			die "Primary PDF redaction failed during rehearsal"
		fi
	done
)

check() {
	[ $# -eq 1 ] || usage
	compgen -G "$1/*" >/dev/null || die "no distributions in $1"
	"${TWINE:-twine}" check --strict "$1"/*
}

[ $# -ge 1 ] || usage
command="$1"
shift
case "$command" in
build) build "$@" ;;
smoke) smoke "$@" ;;
check) check "$@" ;;
rehearse) rehearse "$@" ;;
matrix) "$HOST_PYTHON" -I "$REPO_ROOT/scripts/check_wheel_matrix.py" "$@" ;;
*) usage ;;
esac
