#!/usr/bin/env bash
# Build the UV-K5 firmware with an auto-detected arm-none-eabi toolchain.
# Extra arguments are passed to make, e.g.:
#   emulator/build.sh ENABLE_FEAT_F4HWN=0
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

find_toolchain() {
    local candidates=()
    if [[ -n "${ARM_GCC:-}" ]]; then
        candidates+=("$ARM_GCC")
    fi
    if command -v arm-none-eabi-gcc >/dev/null 2>&1; then
        candidates+=("$(command -v arm-none-eabi-gcc)")
    fi

    shopt -s nullglob
    candidates+=(
        "$HOME"/.config/Code/User/globalStorage/bmd.stm32-for-vscode/@xpack-dev-tools/arm-none-eabi-gcc/*/.content/bin/arm-none-eabi-gcc
        "$HOME"/.platformio/packages/toolchain-gccarmnoneeabi*/bin/arm-none-eabi-gcc
        /tmp/toolchain/root/usr/bin/arm-none-eabi-gcc
        /opt/gcc-arm-none-eabi/bin/arm-none-eabi-gcc
        /usr/bin/arm-none-eabi-gcc
    )
    shopt -u nullglob

    for gcc in "${candidates[@]}"; do
        [[ -x "$gcc" ]] || continue
        # Verify the compiler has a usable C library/headers and understands
        # the C2x flag used by the firmware Makefile.
        if printf '#include <string.h>\nint test(void){return 0;}\n' |
            "$gcc" -std=c2x -mcpu=cortex-m0 -fshort-enums -x c -c -o /dev/null - >/dev/null 2>&1; then
            echo "$gcc"
            return 0
        fi
    done
    return 1
}

GCC="$(find_toolchain || true)"
if [[ -z "$GCC" ]]; then
    cat >&2 <<'EOF'
No usable arm-none-eabi-gcc found.

Install the GNU Arm Embedded toolchain (with newlib headers), for example:
  sudo apt install gcc-arm-none-eabi
or set ARM_GCC=/path/to/arm-none-eabi-gcc.
The repository's compile-with-docker.sh can also build it in Docker.
EOF
    exit 1
fi

TOOLCHAIN_DIR="$(dirname "$GCC")"
export PATH="$TOOLCHAIN_DIR:$PATH"
echo "Using toolchain: $GCC ($("$GCC" --version | head -1))"

cd "$REPO_ROOT"
make -j"$(nproc)" "$@"

for f in f4hwn.bin firmware.bin; do
    if [[ -f "$f" ]]; then
        echo "Built: $REPO_ROOT/$f"
    fi
done
