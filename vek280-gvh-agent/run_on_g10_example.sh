#!/usr/bin/env bash
set -euo pipefail

# Launch script for AMD Versal VEK280 on g10 (pure USB-JTAG + DeepSeek V4.1).
# Self-contained VEK280 layout: uses local ./data/ metadata without any legacy path.
# Do NOT hardcode your API key in this file; export GVH_API_BASE_URL and GVH_API_KEY
# in your shell session before running.

: "${GVH_API_BASE_URL:?Please export GVH_API_BASE_URL (third-party OpenAI-compatible /v1 endpoint)}"
: "${GVH_API_KEY:?Please export GVH_API_KEY}"

export GVH_MODEL="${GVH_MODEL:-deepseek-v4.1-flash}"
export GVH_EVOLVER_MODEL="${GVH_EVOLVER_MODEL:-deepseek-v4.1}"
export LD_LIBRARY_PATH="${HOME}/my_libs:${LD_LIBRARY_PATH:-}"

PYTHON_BIN="${PYTHON_BIN:-${HOME}/.local/bin/python3.15}"
if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  PYTHON_BIN="python3"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_JTAG_REPO="${VEK280_NATIVE_JTAG_DIR:-${SCRIPT_DIR}/../vek280-native-jtag}"
DATA_DIR="${VEK280_PCOV_DATA_DIR:-${SCRIPT_DIR}/data}"
OUT_DIR="${OUT_DIR:-${SCRIPT_DIR}/out/vek280-gvh-run-$(date +%Y%m%d-%H%M%S)}"

"${PYTHON_BIN}" -m gvh \
  --out-dir "${OUT_DIR}" \
  --rounds "${ROUNDS:-50}" \
  --stimuli-per-round "${STIMULI_PER_ROUND:-4}" \
  --epsilon-probe "${EPSILON_PROBE:-0.1}" \
  --transport "${TRANSPORT:-jtag}" \
  --xsdb "${XSDB_BIN:-/tools/Xilinx/Vitis/2024.2/bin/xsdb}" \
  --base-jtag-repo "${BASE_JTAG_REPO}" \
  --bitmap-map "${DATA_DIR}/pcov_bitmap_map.json" \
  --pcov-build-dir "${DATA_DIR}" \
  --gcc "${RISCV_GCC:-/opt/xpack-riscv-none-elf-gcc-15.2.0-1/bin/riscv-none-elf-gcc}" \
  --objcopy "${RISCV_OBJCOPY:-/opt/xpack-riscv-none-elf-gcc-15.2.0-1/bin/riscv-none-elf-objcopy}"
