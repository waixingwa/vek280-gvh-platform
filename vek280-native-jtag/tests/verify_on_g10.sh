#!/usr/bin/env bash
# Level-2 / Level-3 / Level-4 on-board verification script for g10 (VEK280).
# Usage:
#   bash tests/verify_on_g10.sh level2   # 2-min Vivado BD validate (no synth, no board)
#   bash tests/verify_on_g10.sh level3   # Probe + smoke using EXISTING loaded PDI & NEW JTAG software
#   bash tests/verify_on_g10.sh level4   # Build pure-JTAG PDI (no QDMA) -> manual program -> smoke
set -euo pipefail

STEP="${1:-level2}"
NATIVE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PY:-$HOME/.local/bin/python3.15}"
[ -x "$PY" ] || PY="$(command -v python3)"

# Auto-detect lowRISC Ibex vendor primitives on g10 when AVP_IBEX_SRC_ROOT is unset.
detect_ibex_src_root() {
  if [ -n "${AVP_IBEX_SRC_ROOT:-}" ]; then
    echo "$AVP_IBEX_SRC_ROOT"
    return
  fi
  local marker="ibex/vendor/lowrisc_ip/ip/prim/rtl/prim_util_pkg.sv"
  for cand in "$HOME/vek280-ibex-src" "$HOME"/tmp/*/pcov_project "$HOME"/*/pcov_project; do
    if [ -f "$cand/$marker" ]; then
      echo "$cand"
      return
    fi
  done
  echo "$HOME/vek280-ibex-src"
}

export LD_LIBRARY_PATH="$HOME/my_libs:${LD_LIBRARY_PATH:-}"
if [ -f /tools/Xilinx/Vivado/2024.2/settings64.sh ]; then
  set +u
  # shellcheck disable=SC1091
  source /tools/Xilinx/Vivado/2024.2/settings64.sh >/dev/null
  set -u
fi

case "$STEP" in
  level2)
    echo "=== [Level 2] Vivado BD static validation (mode=jtag, no QDMA) ==="
    IBEX_SRC_ROOT="$(detect_ibex_src_root)"
    OUT_DIR="/tmp/vek280_bd_validate_$(date +%Y%m%d_%H%M%S)"
    "$PY" "$NATIVE_ROOT/hw/scripts/build_vek280_pdi.py" \
      --mode jtag --validate-only --ibex-src-root "$IBEX_SRC_ROOT" --output "$OUT_DIR"
    grep -E "AVP_VEK280_MODE|AVP_VEK280_JTAG_SEG|AVP_BD_VALIDATE_ONLY" "$OUT_DIR/build.console.log"
    ;;
  level3)
    echo "=== [Level 3] Software isolation check: new native JtagTransport against loaded PDI ==="
    echo "--- Step 3.1: Read-only XSDB targets preflight ---"
    xsdb -eval 'connect; puts [targets]; disconnect'
    echo "--- Step 3.2: Identity probe via native vek280_runner (--transport jtag) ---"
    PYTHONPATH="$NATIVE_ROOT" "$PY" -m host.vek280_runner --transport jtag --probe-only
    echo "--- Step 3.3: Built-in self-contained baseline + wait2 smoke (oracle + cycles + bitmap) ---"
    PYTHONPATH="$NATIVE_ROOT" "$PY" -m host.vek280_runner --transport jtag --smoke
    ;;
  level4)
    echo "=== [Level 4] Build pure-JTAG PDI (mode=jtag, no QDMA) ==="
    IBEX_SRC_ROOT="$(detect_ibex_src_root)"
    OUT_DIR="/tmp/vek280_jtag_pdi_$(date +%Y%m%d_%H%M%S)"
    "$PY" "$NATIVE_ROOT/hw/scripts/build_vek280_pdi.py" \
      --mode jtag --bitstream --ibex-src-root "$IBEX_SRC_ROOT" --output "$OUT_DIR"
    echo "PDI built cleanly under $OUT_DIR (never auto-programmed)."
    echo "After checking board idle via xsdb targets, program the .pdi and re-run: bash tests/verify_on_g10.sh level3"
    ;;
  *)
    echo "Usage: $0 {level2|level3|level4}" >&2
    exit 2
    ;;
esac
