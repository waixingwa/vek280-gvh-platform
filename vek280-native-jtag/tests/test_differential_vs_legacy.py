#!/usr/bin/env python3
"""Level-1 offline verification & differential tests against legacy RealJTAG.

Proves bit-for-bit protocol equivalence between:
  1. Legacy ``u200-pcov-platform`` ``RealJTAG(RealXDMA)`` (loaded read-only from snapshot)
  2. New native ``Vek280Runner(JtagTransport)`` (default, no XDMA inheritance)
  3. New preserved ``Vek280Runner(XdmaTransport)`` (peer PCIe transport interface)

Also verifies 1168-point bitmap decoding, union merging, polling transitions,
and fault-injection guardrails.
"""

from __future__ import annotations

import os
from pathlib import Path
import os
import queue
import sys
import threading
import unittest
from unittest import mock

NATIVE_ROOT = Path(__file__).resolve().parents[1]
if str(NATIVE_ROOT) not in sys.path:
    sys.path.insert(0, str(NATIVE_ROOT))

from host import (  # noqa: E402
    AXI_CMD_BASE,
    AXI_CSR_BASE,
    AXI_RESP_BASE,
    ControlABIError,
    JtagError,
    JtagTransport,
    UnsupportedControlError,
    Vek280Runner,
    XSDBSession,
    XdmaTransport,
    build_image,
    control_vector_crc32,
    create_transport,
    decode_bitmap,
    load_bitmap_map,
    merge_bitmaps,
)
from host.coverage import default_bitmap_map_path  # noqa: E402
from host.protocol import CSR_ID  # noqa: E402
from host.vek280_runner import BUILTIN_SMOKE_PROGRAM, run_builtin_smoke  # noqa: E402
from tests.fake_hardware import FakeAvpHardware, FakeXSDBSession  # noqa: E402

_LEGACY_ENV = os.environ.get("VEK280_LEGACY_PCOV_ROOT", "").strip()
SNAPSHOT_PCOV_ROOT = Path(_LEGACY_ENV) if _LEGACY_ENV else None


def _load_legacy_modules():
    if SNAPSHOT_PCOV_ROOT is None or not SNAPSHOT_PCOV_ROOT.is_dir():
        return None, None
    if str(SNAPSHOT_PCOV_ROOT) not in sys.path:
        sys.path.insert(0, str(SNAPSHOT_PCOV_ROOT))
    from sim.fpga import fpga_jtag_backend, fpga_runner  # type: ignore[import-not-found]

    return fpga_runner, fpga_jtag_backend


SAMPLE_PROGRAM = (
    0x00100093,  # addi x1, x0, 1
    0x00200113,  # addi x2, x0, 2
    0x002081B3,  # add  x3, x1, x2
    0x00080237,  # lui  x4, 0x80
    0x0C322023,  # sw   x3, 0xc0(x4)
)


class ArchitectureSeparationTests(unittest.TestCase):
    """Confirm JTAG no longer inherits from XDMA while XDMA remains preserved."""

    def test_jtag_and_xdma_are_independent_peers(self) -> None:
        self.assertFalse(issubclass(JtagTransport, XdmaTransport))
        self.assertFalse(issubclass(XdmaTransport, JtagTransport))
        t_default = create_transport()
        t_jtag = create_transport("jtag")
        t_xdma = create_transport("xdma")
        self.assertIsInstance(t_default, JtagTransport)
        self.assertIsInstance(t_jtag, JtagTransport)
        self.assertIsInstance(t_xdma, XdmaTransport)
        self.assertEqual(t_jtag.transport_name, "jtag")
        self.assertEqual(t_xdma.transport_name, "xdma")


class DifferentialAgainstLegacyTests(unittest.TestCase):
    """Bit-for-bit AXI wire equivalence against upstream RealJTAG(RealXDMA)."""

    def _run_differential(self, controls: dict[str, int] | None, *, run_seq: int) -> None:
        legacy_runner, legacy_jtag = _load_legacy_modules()
        if legacy_runner is None or legacy_jtag is None:
            self.skipTest(
                "Optional legacy snapshot not configured; set VEK280_LEGACY_PCOV_ROOT to run bit-for-bit differential checks."
            )

        # 1. Image bytes & control CRC32 must match identically
        new_built = build_image(SAMPLE_PROGRAM, controls=controls)
        old_built = legacy_runner.build_image(SAMPLE_PROGRAM, controls=controls)
        self.assertEqual(new_built.image, old_built.image)
        self.assertEqual(
            control_vector_crc32(controls),
            legacy_runner.control_vector_crc32(controls),
        )

        # 2. Execute both against identical register-level hardware simulators
        hw_old = FakeAvpHardware()
        sess_old = FakeXSDBSession(hw_old)
        old_backend = legacy_jtag.RealJTAG(xsdb="xsdb", timeout_s=2.0, poll_interval_s=0.001)
        old_backend.session = sess_old  # type: ignore[assignment]
        old_backend.open()
        old_resp, old_bm = old_backend.run_image(old_built.image, run_seq=run_seq, controls=controls)

        hw_new = FakeAvpHardware()
        sess_new = FakeXSDBSession(hw_new)
        new_transport = JtagTransport(session=sess_new)  # type: ignore[arg-type]
        new_runner = Vek280Runner(new_transport, timeout_s=2.0, poll_interval_s=0.001, reset_delay_s=0.0)
        new_runner.open()
        new_res = new_runner.run_image(new_built.image, run_seq=run_seq, controls=controls)

        # 3. Exact AXI write sequence equivalence (every address & byte identical)
        self.assertEqual(hw_new.axi_write_log, hw_old.axi_write_log)
        self.assertEqual(hw_new.doorbell_count, 1)

        # 4. Exact response & bitmap equivalence
        self.assertTrue(new_res.accepted)
        self.assertEqual(new_res.raw_response, old_backend.last_raw_response)
        self.assertEqual(new_res.response.point_bitmap, old_bm)
        self.assertEqual(new_res.response.cycles, old_resp.cycles)
        self.assertEqual(new_res.response.observation, old_resp.observation)
        self.assertEqual(new_res.response.status, old_resp.status)

    def test_baseline_zero_controls_matches_legacy(self) -> None:
        self._run_differential(None, run_seq=1)

    def test_wait2_controls_matches_legacy(self) -> None:
        self._run_differential(
            {"mem_wait_cycles": 2, "instr_wait_cycles": 2, "data_wait_cycles": 2},
            run_seq=2,
        )

    def test_irq_and_bus_error_controls_matches_legacy(self) -> None:
        self._run_differential(
            {
                "irq_fast_enable": 1,
                "irq_fast_mask": 0x15,
                "data_err_enable": 1,
                "event_cycle": 64,
                "event_length": 12,
                "instr_latency_cycles": 3,
            },
            run_seq=7,
        )


class PeerXdmaEquivalenceTests(unittest.TestCase):
    """Prove preserved XdmaTransport drives the exact same AXI sequence as JTAG."""

    def test_xdma_and_jtag_transports_produce_identical_results(self) -> None:
        controls = {"mem_wait_cycles": 2, "irq_timer_enable": 1, "event_cycle": 48, "event_length": 8}
        built = build_image(SAMPLE_PROGRAM, controls=controls)

        hw_jtag = FakeAvpHardware()
        jtag_runner = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw_jtag)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
        )
        res_jtag = jtag_runner.run_image(built.image, run_seq=42, controls=controls)

        hw_xdma = FakeAvpHardware()
        xdma = XdmaTransport(h2c_path="/dev/fake_h2c", c2h_path="/dev/fake_c2h")
        xdma._h2c_fd = 101
        xdma._c2h_fd = 102

        def fake_pwrite(fd: int, data: bytes, offset: int) -> int:
            assert fd == 101
            hw_xdma.write(offset, data)
            return len(data)

        def fake_pread(fd: int, size: int, offset: int) -> bytes:
            assert fd == 102
            return hw_xdma.read(offset, size)

        with mock.patch.object(os, "pwrite", fake_pwrite, create=True), mock.patch.object(
            os, "pread", fake_pread, create=True
        ):
            xdma_runner = Vek280Runner(xdma, reset_delay_s=0.0, poll_interval_s=0.001)
            res_xdma = xdma_runner.run_image(built.image, run_seq=42, controls=controls)

        self.assertEqual(res_xdma.transport, "xdma")
        self.assertEqual(res_jtag.transport, "jtag")
        # XDMA writes the command image in one burst while JTAG chunks in 256B mwr ops;
        # verify identical final BRAM image bytes AND identical CSR write sequence.
        self.assertEqual(hw_xdma.cmd_mem, hw_jtag.cmd_mem)
        xdma_csr_writes = [(a, b) for a, b in hw_xdma.axi_write_log if a >= AXI_CSR_BASE]
        jtag_csr_writes = [(a, b) for a, b in hw_jtag.axi_write_log if a >= AXI_CSR_BASE]
        self.assertEqual(xdma_csr_writes, jtag_csr_writes)
        self.assertEqual(res_xdma.raw_response, res_jtag.raw_response)
        self.assertEqual(res_xdma.response.bitmap_sha256, res_jtag.response.bitmap_sha256)


class CoverageAndFaultInjectionTests(unittest.TestCase):
    """Verify 1168-point decoding, DUMP polling, and safety guardrails."""

    def test_real_1168_bitmap_map_decode_and_merge(self) -> None:
        bmap = load_bitmap_map(default_bitmap_map_path())
        self.assertEqual(bmap.total_points, 1168)
        self.assertEqual(bmap.bitmap_bytes, 146)

        hw = FakeAvpHardware(hit_bits=(0, 1, 10, 500, 1167), dump_polls_before_done=2)
        runner = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
            bitmap_map=bmap,
        )
        res = runner.run_program(SAMPLE_PROGRAM, controls={"mem_wait_cycles": 2}, run_seq=3)
        self.assertTrue(res.accepted)
        assert res.coverage is not None
        self.assertEqual(res.coverage.covered_points, 5)
        self.assertEqual(res.coverage.hit_bit_indices, (0, 1, 10, 500, 1167))

        # Union merge with partially overlapping bitmap
        bm2 = bytearray(146)
        for bit in (10, 11, 12):
            bm2[bit // 8] |= 1 << (bit % 8)
        union, gained = merge_bitmaps(res.response.point_bitmap, bytes(bm2))
        self.assertEqual(gained, 2)
        decoded = decode_bitmap(union, bmap)
        self.assertEqual(decoded.covered_points, 7)

    def test_window_and_csr_write_guards(self) -> None:
        hw = FakeAvpHardware()
        tr = JtagTransport(session=FakeXSDBSession(hw))  # type: ignore[arg-type]
        tr.open()
        with self.assertRaises(JtagError):
            tr.write_cmd(b"\x00" * 4, offset=0x2000)  # out of CMD window
        with self.assertRaises(JtagError):
            tr.read_resp(4, offset=0x2000)  # out of RESP window
        with self.assertRaises(JtagError):
            tr.write_csr(CSR_ID, 0x12345678)  # read-only CSR

    def test_control_validation_and_commit_rejection(self) -> None:
        hw = FakeAvpHardware()
        runner = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
        )
        with self.assertRaises(UnsupportedControlError):
            runner.run_program(SAMPLE_PROGRAM, controls={"debug_req_enable": 1})
        with self.assertRaises(ControlABIError):
            runner.run_program(SAMPLE_PROGRAM, controls={"mem_wait_cycles": 99})
        with self.assertRaises(ControlABIError):
            runner.run_program(SAMPLE_PROGRAM, controls={"event_trigger_mode": 0, "event_trigger_count": 5})

        hw_reject = FakeAvpHardware(reject_commit_code=0x105)
        runner_reject = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw_reject)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
        )
        with self.assertRaises(ControlABIError):
            runner_reject.run_program(SAMPLE_PROGRAM, controls={"mem_wait_cycles": 2})

    def test_dut_timeout_marked_not_accepted(self) -> None:
        hw = FakeAvpHardware(dut_status=3, dut_error=259, dut_cycles=1_000_000)
        runner = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
        )
        res = runner.run_program(SAMPLE_PROGRAM)
        self.assertFalse(res.accepted)
        self.assertEqual(res.reject_reason, "dut_status:dut_timeout")

    def test_xsdb_halt_stalled_and_timeout_errors(self) -> None:
        session = XSDBSession.__new__(XSDBSession)
        session.timeout_s = 0.05
        session.target_timeout_s = 0.05
        session._lock = threading.Lock()
        session.log = []
        session._proc = mock.MagicMock()
        session._proc.stdin = mock.MagicMock()
        session._lines = queue.Queue()
        with self.assertRaises(JtagError):
            session.send("stuck")

        session.send = mock.MagicMock(  # type: ignore[method-assign]
            return_value="AVP_HALT_ERR Cannot stop MicroBlaze. Stalled on instruction fetch. PC=0x0\n"
        )
        with self.assertRaises(JtagError) as ctx:
            session._halt_target()
        self.assertIn("vek280_mb_lmb_rom", str(ctx.exception))

    def test_builtin_smoke_rv32i_encoding_and_end_to_end(self) -> None:
        # Decode & execute BUILTIN_SMOKE_PROGRAM with a minimal RV32I interpreter
        regs = [0] * 32
        mem: dict[int, int] = {}
        for insn in BUILTIN_SMOKE_PROGRAM:
            opcode = insn & 0x7F
            rd = (insn >> 7) & 0x1F
            funct3 = (insn >> 12) & 0x7
            rs1 = (insn >> 15) & 0x1F
            rs2 = (insn >> 20) & 0x1F
            if opcode == 0x37:  # LUI
                regs[rd] = insn & 0xFFFFF000
            elif opcode == 0x13 and funct3 == 0:  # ADDI
                imm = (insn >> 20)
                if imm & 0x800:
                    imm -= 0x1000
                regs[rd] = (regs[rs1] + imm) & 0xFFFFFFFF
            elif opcode == 0x33 and funct3 == 4:  # XOR
                regs[rd] = (regs[rs1] ^ regs[rs2]) & 0xFFFFFFFF
            elif opcode == 0x23 and funct3 == 2:  # SW
                imm = ((insn >> 25) << 5) | ((insn >> 7) & 0x1F)
                if imm & 0x800:
                    imm -= 0x1000
                mem[(regs[rs1] + imm) & 0xFFFFFFFF] = regs[rs2] & 0xFFFFFFFF
            else:
                self.fail(f"unexpected opcode 0x{opcode:02x} in BUILTIN_SMOKE_PROGRAM")
            regs[0] = 0
        self.assertEqual(mem[0x000800C0], 0x50434F56)
        self.assertEqual(mem[0x000800C4], 0x80000000)
        self.assertEqual(mem[0x000800C8], 0xFFFFFFFF)

        # End-to-end run_builtin_smoke against FakeAvpHardware
        bmap = load_bitmap_map(default_bitmap_map_path())
        hw = FakeAvpHardware(dut_cycles=41)
        runner = Vek280Runner(
            JtagTransport(session=FakeXSDBSession(hw)),  # type: ignore[arg-type]
            reset_delay_s=0.0,
            poll_interval_s=0.001,
            bitmap_map=bmap,
        )
        report = run_builtin_smoke(runner)
        self.assertTrue(report["passed"], report)
        self.assertGreater(report["wait2"]["cycles"], report["baseline"]["cycles"])

    def test_transport_and_xsdb_logs_are_bounded(self) -> None:
        hw = FakeAvpHardware()
        tr = JtagTransport(session=FakeXSDBSession(hw))  # type: ignore[arg-type]
        tr.open()
        for _ in range(400):
            tr.read_csr(CSR_ID)
        self.assertEqual(len(tr.events), 256)

        sess = XSDBSession()
        for i in range(400):
            sess.log.append(f"cmd_{i}")
        self.assertEqual(len(sess.log), 256)


if __name__ == "__main__":
    unittest.main(verbosity=2)
