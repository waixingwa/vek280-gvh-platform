#!/usr/bin/env python3
"""Static audit tests for VEK280 hardware BD Tcl & build helper.

Ensures:
  1. Default mode is pure ``jtag`` (no QDMA/PCIe IP).
  2. Optional ``dual-qdma`` mode remains preserved and explicitly selectable.
  3. All four Versal hardware guardrails (CIPS 50 MHz, vek280_pl_reset,
     vek280_mb_lmb_rom, BRAM byte-address width check) are intact.
  4. All three frozen AXI windows (0xC0000000 / 2000 / 4000) are preserved.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

NATIVE_ROOT = Path(__file__).resolve().parents[1]
BD_TCL = NATIVE_ROOT / "hw" / "scripts" / "create_vek280_bd.tcl"
BUILD_PY = NATIVE_ROOT / "hw" / "scripts" / "build_vek280_pdi.py"


class HardwareTclStaticAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tcl = BD_TCL.read_text(encoding="utf-8")

    def test_required_rtl_files_present_locally(self) -> None:
        for rel in (
            "hw/rtl/avp_device_identity.sv",
            "hw/rtl/vek280_dual_port_bram.v",
            "hw/rtl/vek280_mb_lmb_rom.v",
            "hw/rtl/vek280_pl_reset.v",
            "hw/rtl/ibex_mvp/avp_csr.sv",
            "hw/rtl/ibex_mvp/avp_ibex_pcov_mvp.sv",
            "hw/rtl/ibex_mvp/avp_ibex_bd_wrapper.v",
            "hw/rtl/ibex_mvp/ibex_top_pcov_bitmap.sv",
            "hw/rtl/ibex_mvp/ibex_core_pcov_bitmap.sv",
            "hw/constraints/vek280_pcie.xdc",
            "data/pcov_bitmap_map.json",
        ):
            self.assertTrue((NATIVE_ROOT / rel).is_file(), f"missing {rel}")

    def test_vek280_build_scripts_have_no_legacy_board_paths(self) -> None:
        for rel in (
            "hw/scripts/create_vek280_bd.tcl",
            "hw/scripts/build_vek280_pdi.py",
            "tests/verify_on_g10.sh",
        ):
            raw = (NATIVE_ROOT / rel).read_bytes()
            if rel.endswith(".sh"):
                self.assertNotIn(b"\r\n", raw, f"{rel} must use Unix LF newlines")
            self.assertNotIn("u200", raw.decode("utf-8").lower(), f"{rel} still references legacy board path")

    def test_default_mode_is_jtag_and_dual_qdma_preserved(self) -> None:
        self.assertIn('set mode "jtag"', self.tcl)
        self.assertIn("dual-qdma", self.tcl)
        self.assertIn("xilinx.com:ip:versal_cips:3.4", self.tcl)
        self.assertIn("xilinx.com:ip:qdma:5.0", self.tcl)
        # Ensure qdma_0 only exists inside the else branch (not jtag_only)
        jtag_block = self.tcl.split("if {$jtag_only} {", 1)[1].split("} else {", 1)[0]
        self.assertNotIn("qdma_0", jtag_block)
        self.assertIn("PMC_CRP_PL0_REF_CTRL_FREQMHZ {50}", jtag_block)
        self.assertIn("set num_si 1", jtag_block)

    def test_four_versal_guardrails_present(self) -> None:
        # 1. CIPS pl0_ref_clk
        self.assertIn("cips/pl0_ref_clk", self.tcl)
        # 2. Self-clearing PL reset (never CIPS pl0_resetn)
        self.assertIn("vek280_pl_reset", self.tcl)
        self.assertNotIn("cips/pl0_resetn", self.tcl)
        # 3. Level-ready I-LMB ROM (never lmb_bram_if_cntlr)
        self.assertIn("vek280_mb_lmb_rom", self.tcl)
        self.assertNotIn("create_bd_cell -type ip -vlnv xilinx.com:ip:lmb_bram_if_cntlr", self.tcl)
        # 4. Byte-address width assertion + frozen 3 AXI windows
        self.assertIn("if {$slave_w < $master_w}", self.tcl)
        for offset in ("0xC0000000", "0xC0002000", "0xC0004000"):
            self.assertIn(offset, self.tcl)

    def test_build_helper_dry_run_modes(self) -> None:
        for mode in ("jtag", "dual-qdma"):
            proc = subprocess.run(
                [sys.executable, str(BUILD_PY), "--mode", mode, "--dry-run"],
                capture_output=True,
                text=True,
                check=True,
            )
            plan = json.loads(proc.stdout)
            self.assertEqual(plan["mode"], mode)
            self.assertEqual(plan["environment"]["AVP_VEK280_MODE"], mode)
            self.assertFalse(plan["hardware_operations"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
