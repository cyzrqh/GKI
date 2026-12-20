#!/usr/bin/env bash
# Build every Android daemon ABI declared by this fixed official source.
set -euo pipefail
source_dir="$1"
tools_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
source_dir="$(cd "$source_dir" && pwd -P)"
cd "$source_dir"
abis=$(python3 "$tools_dir/manager_full_native.py" abis --source "$source_dir")
app_module=app
if [ "$KSU_VARIANT" = BakaSU ]; then
  app_module=$(python3 "$tools_dir/bakasu_layout.py" "$source_dir")
fi
export CARGO_TARGET_DIR="$source_dir/target"
export CARGO_NET_RETRY="${CARGO_NET_RETRY:-5}"
retry_cmd() {
  local max_attempts="$1"
  local base_delay="$2"
  shift 2
  local attempt=1
  while true; do
    if "$@"; then
      return 0
    fi
    if [ "$attempt" -ge "$max_attempts" ]; then
      return 1
    fi
    local delay=$((base_delay * attempt))
    echo "::warning::Command failed on attempt ${attempt}/${max_attempts}; retrying in ${delay}s: $1" >&2
    attempt=$((attempt + 1))
    sleep "$delay"
  done
}
if [ "$KSU_VARIANT" = SukiSU ]; then
  # Restore the upstream lock before the separate source integrity check.
  original_lock=$(mktemp)
  cp "$source_dir/Cargo.lock" "$original_lock"
  restore_sukisu_lock() {
    cp "$original_lock" "$source_dir/Cargo.lock"
    rm -f -- "$original_lock"
  }
  trap restore_sukisu_lock EXIT
  python3 "$tools_dir/sukisu_cargo_lock.py" "$source_dir" aarch64-linux-android
fi
for abi in $abis; do
  (
    # Keep NDK/compiler variables local to this architecture and away from AGP.
    if [ "$KSU_VARIANT" = BakaSU ] || [ "$KSU_VARIANT" = KernelSU-Next ]; then
      export ANDROID_NDK_HOME="$ANDROID_HOME/ndk/29.0.14206865"
      export ANDROID_NDK_ROOT="$ANDROID_NDK_HOME"
    fi
    llvm="$ANDROID_NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64"
    case "$abi" in
      arm64-v8a) arch=aarch64; triple=aarch64-linux-android; compiler_triple=$triple; api=26; machine=183 ;;
      armeabi-v7a) arch=arm; triple=armv7-linux-androideabi; compiler_triple=armv7a-linux-androideabi; api=26; machine=40 ;;
      x86_64) arch=x86_64; triple=x86_64-linux-android; compiler_triple=$triple; api=26; machine=62 ;;
      riscv64) arch=riscv64; triple=riscv64-linux-android; compiler_triple=$triple; api=35; machine=243 ;;
      *) echo 'Unknown official APK architecture; review required.' >&2; exit 1 ;;
    esac
    compiler="$llvm/bin/${compiler_triple}${api}-clang"
    test -x "$compiler"
    export "CC_${arch}_linux_android=$compiler"
    export "CXX_${arch}_linux_android=${compiler}++"
    export "AR_${arch}_linux_android=$llvm/bin/llvm-ar"
    if [ "$arch" = arm ]; then
      export CC_armv7_linux_androideabi="$compiler"
      export CXX_armv7_linux_androideabi="${compiler}++"
      export AR_armv7_linux_androideabi="$llvm/bin/llvm-ar"
    fi
    upper="$(echo "$triple" | tr 'a-z-' 'A-Z_')"
    export "CARGO_TARGET_${upper}_LINKER=$compiler"
    ndk_headers="$triple"
    if [ "$arch" = arm ]; then ndk_headers=arm-linux-androideabi; fi
    export "BINDGEN_EXTRA_CLANG_ARGS_${arch}_linux_android=--sysroot=$llvm/sysroot -I$llvm/sysroot/usr/include/$ndk_headers"
    if [ "$arch" = arm ]; then
      export BINDGEN_EXTRA_CLANG_ARGS_armv7_linux_androideabi="--sysroot=$llvm/sysroot -I$llvm/sysroot/usr/include/$ndk_headers"
    fi
    cargo_cmd=(cargo)
    extra=()
    locked=(--locked)
    crates=userspace
    if [ "$KSU_VARIANT" = BakaSU ]; then
      cargo_cmd=(cargo +nightly)
      # A resolver-wide lock override also redirects build-std's own workspace.
      # Build sibling copies instead. Keep their depth for bindgen's -I../../
      # and their relative paths for ksud's dependency on ../ksuinit.
      unset CARGO_RESOLVER_LOCKFILE_PATH
      crates=$(python3 - <<'PY'
from pathlib import Path
import shutil, subprocess, tempfile

folder = Path(tempfile.mkdtemp(prefix='.bakasu-crates-', dir=Path.cwd()))
for crate in ('ksuinit', 'ksud'):
    root = Path('userspace') / crate
    lock = root / 'Cargo.lock'
    original = subprocess.check_output(['git', 'show', 'HEAD:' + lock.as_posix()])
    if lock.is_symlink() or not lock.is_file() or lock.read_bytes() != original:
        raise SystemExit('BakaSU dependency lock differs from the selected source: ' + str(lock))
    # Only the top-level bin directory contains shared, staged Android assets.
    shutil.copytree(root, folder / crate, symlinks=True,
                    ignore=lambda path, names: {'bin', 'target'} if Path(path) == root else set())
    if (folder / crate / 'Cargo.lock').read_bytes() != original:
        raise SystemExit('BakaSU dependency lock changed while copying ' + crate)
print(folder)
PY
)
      ln -s "$source_dir/userspace/ksud/bin" "$crates/ksud/bin"
    fi
    if [ "$arch" = riscv64 ]; then
      # Same pinned toolchain/standard-library build used by upstream Next.
      retry_cmd 3 5 rustup toolchain install nightly-2026-09-23 --profile minimal --component rust-src
      cargo_cmd=(cargo +nightly-2026-09-23)
      if [ -f .github/riscv64-cargo.toml ]; then extra+=(--config .github/riscv64-cargo.toml); fi
      extra+=(-Z build-std=std,panic_abort)
      # Upstream's build-std adds the pinned Rust standard-library packages to
      # this crate's lockfile. Cargo --locked rejects that native operation.
      locked=()
    else
      retry_cmd 3 5 rustup target add "$triple"
    fi
    builtins="$($compiler --print-resource-dir)/lib/linux/libclang_rt.builtins-${arch}-android.a"
    test -f "$builtins"
    if [ -f "$crates/ksuinit/Cargo.toml" ]; then
      echo "Building official $abi ksuinit with all original features."
      retry_cmd 2 10 env RUSTFLAGS="-C target-feature=+crt-static -C link-arg=-Wl,-z,max-page-size=16384 -C link-arg=-Wno-unused-command-line-argument -C link-arg=$builtins" \
        "${cargo_cmd[@]}" build "${locked[@]}" "${extra[@]}" --manifest-path "$crates/ksuinit/Cargo.toml" --target "$triple" --release
      mkdir -p "userspace/ksud/bin/$arch"
      cp "$CARGO_TARGET_DIR/$triple/release/ksuinit" "userspace/ksud/bin/$arch/ksuinit"
    fi
    echo "Building official $abi ksud with its full native asset set."
    "${cargo_cmd[@]}" clean --manifest-path "$crates/ksud/Cargo.toml" -p ksud --target "$triple" --release
    retry_cmd 2 10 env RUSTFLAGS="-C link-arg=-Wl,-z,max-page-size=16384 -C link-arg=-Wno-unused-command-line-argument -C link-arg=$builtins" \
      "${cargo_cmd[@]}" build "${locked[@]}" "${extra[@]}" --target "$triple" --release --manifest-path "$crates/ksud/Cargo.toml"
    daemon="$CARGO_TARGET_DIR/$triple/release/ksud"
    python3 - "$daemon" "$source_dir/userspace/ksud/bin/$arch" "$machine" <<'PY'
from pathlib import Path
import struct, sys
daemon, assets = map(Path, sys.argv[1:3])
raw = daemon.read_bytes()
elf_class = 1 if int(sys.argv[3]) == 40 else 2
if (len(raw) < (52 if elf_class == 1 else 64)
        or raw[:7] != b'\x7fELF' + bytes((elf_class, 1, 1))
        or struct.unpack_from('<H', raw, 16)[0] not in (2, 3)
        or struct.unpack_from('<H', raw, 18)[0] != int(sys.argv[3])):
    raise SystemExit('Official daemon has the wrong architecture')
for path in assets.rglob('*'):
    if path.is_file() and not path.name.startswith('.') and path.name.encode() not in raw:
        raise SystemExit('The daemon omitted an original or paired asset: ' + path.name)
PY
    mkdir -p "$source_dir/manager/$app_module/src/main/jniLibs/$abi"
    cp "$daemon" "$source_dir/manager/$app_module/src/main/jniLibs/$abi/libksud.so"
  )
done
