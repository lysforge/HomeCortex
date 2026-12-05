#!/usr/bin/env bash
# Cross-compile homecortex-oh2p for Xiaomi Smart Speaker Pro (OH2P, ARMv7, glibc 2.25)
# Uses cross-rs armv7-unknown-linux-gnueabihf:0.2.5 (glibc 2.23) for full ABI compatibility.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OH2P_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
IMAGE="${CROSS_IMAGE:-ghcr.io/cross-rs/armv7-unknown-linux-gnueabihf:0.2.5}"
CACHE_DIR="${RUST_CACHE_DIR:-$HOME/.cache/homecortex-rust-cross}"

mkdir -p "$CACHE_DIR/cargo" "$CACHE_DIR/rustup"

echo "[build] Compiling homecortex-oh2p with $IMAGE ..."
docker run --rm \
  -v "$OH2P_DIR:/src" \
  -v "$CACHE_DIR/cargo:/root/.cargo" \
  -v "$CACHE_DIR/rustup:/root/.rustup" \
  -w /src \
  -e CARGO_TARGET_ARMV7_UNKNOWN_LINUX_GNUEABIHF_LINKER=arm-linux-gnueabihf-gcc \
  -e CC_armv7_unknown_linux_gnueabihf=arm-linux-gnueabihf-gcc \
  -e AR_armv7_unknown_linux_gnueabihf=arm-linux-gnueabihf-ar \
  "$IMAGE" \
  cargo build --release --target armv7-unknown-linux-gnueabihf

BIN="$OH2P_DIR/target/armv7-unknown-linux-gnueabihf/release/homecortex-oh2p"
ls -lh "$BIN"
file "$BIN" || true
echo "[build] Done: $BIN"
