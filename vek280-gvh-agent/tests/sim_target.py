"""Simulated 1168-point Ibex PCOV target range for offline GVH E2E verification.

Decodes real RV32 machine words produced by ``SimulatedAsmCompiler`` (and GCC),
checks ``OBS_MAGIC`` writes to ``0x000800C0``, reproduces realistic hardware
hazards from the 50-round VEK280 baseline (unguarded WFI -> 1,000,000-cycle
``dut_timeout``), and maps real instruction + control features onto actual
module bit ranges from ``pcov_bitmap_map.json``:
- ``irq_fast[0..14]`` parametric cluster (in ``ibex_controller``)
- CSR read/write matrix (in ``ibex_cs_registers``)
- RV32M / RV32B ALU corner ops (in ``ibex_alu`` / ``ibex_multdiv_fast``)
- Memory wait / data error paths (in ``ibex_load_store_unit``)
- Deep semantic combo hole (requires branch + mul + timer IRQ together)
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Any, Mapping, Sequence

from gvh.compiler import OBSERVATION_BASE, OBSERVATION_MAGIC
from gvh.rtl_slicer import RtlSlicer


@dataclass(frozen=True)
class SimResponse:
    version: int
    magic: int
    status: int
    covsum: int
    cycles: int
    error: int
    observation: tuple[int, ...]
    point_bitmap: bytes

    @property
    def status_name(self) -> str:
        return {1: "done_by_terminator", 2: "done_by_program_end", 3: "dut_timeout"}.get(self.status, "unknown")

    @property
    def bitmap_popcount(self) -> int:
        return sum(b.bit_count() for b in self.point_bitmap)

    @property
    def bitmap_sha256(self) -> str:
        return hashlib.sha256(self.point_bitmap).hexdigest()


@dataclass(frozen=True)
class SimRunResult:
    transport: str
    run_seq: int
    image_sha256: str
    raw_response: bytes
    response_sha256: str
    response: SimResponse
    csr_readback: dict[str, int]
    accepted: bool
    reject_reason: str
    coverage: Any = None


def _sext(val: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return (val & (sign - 1)) - (val & sign)


class SimulatedIbexTarget:
    """Mini RV32I/M/B/Zicsr interpreter + 1168-point PCOV coverage simulator."""

    def __init__(self, slicer: RtlSlicer) -> None:
        self.slicer = slicer
        self.total_points = slicer.total_points
        self.bitmap_bytes = (self.total_points + 7) // 8

        # Partition real module bit pools from pcov_bitmap_map.json
        self.ctrl_bits = list(slicer.bits_by_module.get("ibex_controller", []))
        self.csr_bits = list(slicer.bits_by_module.get("ibex_cs_registers", []))
        self.alu_bits = list(slicer.bits_by_module.get("ibex_alu", []))
        self.mul_bits = list(slicer.bits_by_module.get("ibex_multdiv_fast", []))
        self.lsu_bits = list(slicer.bits_by_module.get("ibex_load_store_unit", []))
        self.if_bits = list(slicer.bits_by_module.get("ibex_if_stage", []))

    def _set_bit(self, bm: bytearray, bit: int) -> None:
        if 0 <= bit < self.total_points:
            bm[bit // 8] |= 1 << (bit % 8)

    def _exec_mini_rv32(self, words: Sequence[int]) -> dict[str, Any]:
        """Execute a bounded subset of RV32 words to capture obs[], WFI, CSR, ALU, M, B, LSU features."""
        regs = [0] * 32
        obs = [0] * 16
        scratch: dict[int, int] = {}
        seen_wfi = False
        seen_csrs: set[int] = set()
        seen_mul = False
        seen_bitmanip = False
        seen_branch = False
        seen_load = False
        seen_store = False
        seen_ecall = False

        pc = 0
        steps = 0
        max_steps = max(256, len(words) * 8)
        while 0 <= pc < len(words) and steps < max_steps:
            steps += 1
            w = words[pc] & 0xFFFFFFFF
            opcode = w & 0x7F
            rd = (w >> 7) & 0x1F
            f3 = (w >> 12) & 0x7
            rs1 = (w >> 15) & 0x1F
            rs2 = (w >> 20) & 0x1F
            f7 = (w >> 25) & 0x7F
            next_pc = pc + 1

            if w == 0x10500073:  # WFI
                seen_wfi = True
            elif w in (0x00000073, 0x00100073):  # ECALL / EBREAK
                seen_ecall = True
            elif opcode == 0x37:  # LUI
                regs[rd] = w & 0xFFFFF000
            elif opcode == 0x17:  # AUIPC
                regs[rd] = ((0x200 + pc * 4) + (w & 0xFFFFF000)) & 0xFFFFFFFF
            elif opcode == 0x13:  # OP-IMM
                imm = _sext(w >> 20, 12)
                a = regs[rs1]
                if f3 == 0:
                    regs[rd] = (a + imm) & 0xFFFFFFFF
                elif f3 == 4:
                    regs[rd] = (a ^ (imm & 0xFFFFFFFF)) & 0xFFFFFFFF
                elif f3 == 6:
                    regs[rd] = (a | (imm & 0xFFFFFFFF)) & 0xFFFFFFFF
                elif f3 == 7:
                    regs[rd] = (a & (imm & 0xFFFFFFFF)) & 0xFFFFFFFF
                elif f3 == 1:
                    regs[rd] = (a << (imm & 0x1F)) & 0xFFFFFFFF
                elif f3 == 5:
                    sh = imm & 0x1F
                    if f7 == 0x20:
                        regs[rd] = (_sext(a, 32) >> sh) & 0xFFFFFFFF
                    else:
                        regs[rd] = (a >> sh) & 0xFFFFFFFF
                elif f3 == 2:
                    regs[rd] = 1 if _sext(a, 32) < imm else 0
                elif f3 == 3:
                    regs[rd] = 1 if a < (imm & 0xFFFFFFFF) else 0
            elif opcode == 0x33:  # OP (RV32I + M + B)
                a, b = regs[rs1], regs[rs2]
                if f7 == 0x01:
                    seen_mul = True
                    if f3 == 0:
                        regs[rd] = (a * b) & 0xFFFFFFFF
                    elif f3 == 4:
                        regs[rd] = 0xFFFFFFFF if b == 0 else int(_sext(a, 32) / _sext(b, 32)) & 0xFFFFFFFF
                    else:
                        regs[rd] = (a ^ b) & 0xFFFFFFFF
                elif f7 in (0x05, 0x10, 0x30) or (f7 == 0x20 and f3 in (4, 6, 7)):
                    seen_bitmanip = True
                    regs[rd] = (a ^ b) & 0xFFFFFFFF
                else:
                    if f3 == 0:
                        regs[rd] = ((a - b) if f7 == 0x20 else (a + b)) & 0xFFFFFFFF
                    elif f3 == 4:
                        regs[rd] = (a ^ b) & 0xFFFFFFFF
                    elif f3 == 6:
                        regs[rd] = (a | b) & 0xFFFFFFFF
                    elif f3 == 7:
                        regs[rd] = (a & b) & 0xFFFFFFFF
                    elif f3 == 1:
                        regs[rd] = (a << (b & 0x1F)) & 0xFFFFFFFF
                    elif f3 == 5:
                        sh = b & 0x1F
                        regs[rd] = ((_sext(a, 32) >> sh) if f7 == 0x20 else (a >> sh)) & 0xFFFFFFFF
            elif opcode == 0x23:  # STORE
                seen_store = True
                imm = _sext(((w >> 25) << 5) | ((w >> 7) & 0x1F), 12)
                addr = (regs[rs1] + imm) & 0xFFFFFFFF
                if OBSERVATION_BASE <= addr < OBSERVATION_BASE + 64:
                    obs[(addr - OBSERVATION_BASE) // 4] = regs[rs2] & 0xFFFFFFFF
                else:
                    scratch[addr] = regs[rs2] & 0xFFFFFFFF
            elif opcode == 0x03:  # LOAD
                seen_load = True
                imm = _sext(w >> 20, 12)
                addr = (regs[rs1] + imm) & 0xFFFFFFFF
                if OBSERVATION_BASE <= addr < OBSERVATION_BASE + 64:
                    regs[rd] = obs[(addr - OBSERVATION_BASE) // 4]
                else:
                    regs[rd] = scratch.get(addr, 0)
            elif opcode == 0x63:  # BRANCH
                seen_branch = True
                imm = _sext(
                    (((w >> 31) & 1) << 12)
                    | (((w >> 7) & 1) << 11)
                    | (((w >> 25) & 0x3F) << 5)
                    | (((w >> 8) & 0xF) << 1),
                    13,
                )
                a, b = regs[rs1], regs[rs2]
                taken = (
                    (f3 == 0 and a == b)
                    or (f3 == 1 and a != b)
                    or (f3 == 4 and _sext(a, 32) < _sext(b, 32))
                    or (f3 == 5 and _sext(a, 32) >= _sext(b, 32))
                    or (f3 == 6 and a < b)
                    or (f3 == 7 and a >= b)
                )
                if taken:
                    next_pc = pc + (imm // 4)
            elif opcode == 0x6F:  # JAL
                imm = _sext(
                    (((w >> 31) & 1) << 20)
                    | (((w >> 12) & 0xFF) << 12)
                    | (((w >> 20) & 1) << 11)
                    | (((w >> 21) & 0x3FF) << 1),
                    21,
                )
                regs[rd] = (0x200 + (pc + 1) * 4) & 0xFFFFFFFF
                next_pc = pc + (imm // 4)
            elif opcode == 0x73 and f3 != 0:  # CSR ops
                csr_addr = (w >> 20) & 0xFFF
                seen_csrs.add(csr_addr)
                regs[rd] = 0x40001104 if csr_addr == 0x301 else 0

            regs[0] = 0
            pc = next_pc

        return {
            "obs": tuple(obs),
            "steps": steps,
            "seen_wfi": seen_wfi,
            "seen_csrs": seen_csrs,
            "seen_mul": seen_mul,
            "seen_bitmanip": seen_bitmanip,
            "seen_branch": seen_branch,
            "seen_load": seen_load,
            "seen_store": seen_store,
            "seen_ecall": seen_ecall,
        }

    def run_program(
        self,
        testcase_words: Sequence[int],
        *,
        controls: Mapping[str, Any] | None = None,
        run_seq: int = 0,
    ) -> SimRunResult:
        ctrl = {str(k): int(v) for k, v in (controls or {}).items()}
        info = self._exec_mini_rv32(testcase_words)

        irq_any = any(
            ctrl.get(k, 0) > 0
            for k in (
                "irq_software_enable",
                "irq_timer_enable",
                "irq_external_enable",
                "irq_fast_enable",
                "irq_nm_enable",
            )
        )
        bm = bytearray(self.bitmap_bytes)

        # Realistic VEK280 WFI hazard: WFI with no interrupt enabled hangs for 1,000,000 cycles!
        if info["seen_wfi"] and not irq_any:
            resp = SimResponse(
                version=2,
                magic=0x5542584D,
                status=3,
                covsum=0,
                cycles=1_000_000,
                error=0,
                observation=info["obs"],
                point_bitmap=bytes(bm),
            )
            return SimRunResult(
                transport="sim-jtag",
                run_seq=run_seq,
                image_sha256=hashlib.sha256(str(testcase_words).encode()).hexdigest(),
                raw_response=b"",
                response_sha256="0" * 64,
                response=resp,
                csr_readback={"IRQ_OBS": 0, "STATUS": 0x20},
                accepted=False,
                reject_reason="dut_status:dut_timeout",
            )

        # Baseline IF-stage points whenever code runs cleanly
        for b in self.if_bits[:6]:
            self._set_bit(bm, b)

        # WFI properly woken by an enabled interrupt hits controller sleep/wake points
        if info["seen_wfi"] and irq_any:
            for b in self.ctrl_bits[0:6]:
                self._set_bit(bm, b)

        # Parametric irq_fast[0..14] cluster: each channel i lights 3 dedicated ibex_controller points
        if ctrl.get("irq_fast_enable", 0) > 0:
            mask = ctrl.get("irq_fast_mask", 1) & 0x7FFF
            for ch in range(15):
                if mask & (1 << ch):
                    base_idx = 6 + ch * 3
                    for off in range(3):
                        if base_idx + off < len(self.ctrl_bits):
                            self._set_bit(bm, self.ctrl_bits[base_idx + off])

        # CSR access matrix
        for idx, csr_addr in enumerate(sorted(info["seen_csrs"])):
            slot = (csr_addr % max(1, len(self.csr_bits) // 2)) * 2
            for off in range(2):
                if slot + off < len(self.csr_bits):
                    self._set_bit(bm, self.csr_bits[slot + off])

        # ALU / RV32B / RV32M / LSU / Exception points
        if info["seen_bitmanip"]:
            for b in self.alu_bits[:10]:
                self._set_bit(bm, b)
        if info["seen_mul"]:
            for b in self.mul_bits[:8]:
                self._set_bit(bm, b)
        if info["seen_load"] or info["seen_store"]:
            for b in self.lsu_bits[:4]:
                self._set_bit(bm, b)
        if ctrl.get("data_err_enable", 0) and (info["seen_load"] or info["seen_store"]):
            for b in self.lsu_bits[4:10]:
                self._set_bit(bm, b)
        if info["seen_ecall"]:
            for b in self.ctrl_bits[52:56]:
                self._set_bit(bm, b)
        # Deep semantic hole: branch + mul + timer IRQ together
        if info["seen_branch"] and info["seen_mul"] and ctrl.get("irq_timer_enable", 0):
            for b in self.ctrl_bits[56:64]:
                self._set_bit(bm, b)

        wait_extra = ctrl.get("mem_wait_cycles", 0) * 40 + ctrl.get("data_wait_cycles", 0) * 20
        cycles = 120 + info["steps"] * 6 + wait_extra
        pop = sum(x.bit_count() for x in bm)
        resp = SimResponse(
            version=2,
            magic=0x5542584D,
            status=1,
            covsum=pop,
            cycles=cycles,
            error=0,
            observation=info["obs"],
            point_bitmap=bytes(bm),
        )
        return SimRunResult(
            transport="sim-jtag",
            run_seq=run_seq,
            image_sha256=hashlib.sha256(str(testcase_words).encode()).hexdigest(),
            raw_response=b"",
            response_sha256="1" * 64,
            response=resp,
            csr_readback={"IRQ_OBS": 12 if irq_any else 0, "STATUS": 0x20},
            accepted=True,
            reject_reason="",
        )
