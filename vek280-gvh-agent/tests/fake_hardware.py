"""In-memory register-accurate simulator of avp_csr.sv + avp_ibex_pcov_mvp.sv.

Used for Level-1 offline verification and differential testing between the
legacy ``RealJTAG(RealXDMA)`` implementation and the new native ``Vek280Runner``.
"""

from __future__ import annotations

import re
import struct
from typing import Any
import zlib

from host.protocol import (
    AXI_CMD_BASE,
    AXI_CMD_BYTES,
    AXI_CSR_BASE,
    AXI_CSR_BYTES,
    AXI_RESP_BASE,
    AXI_RESP_BYTES,
    CAPS1_BITMAP_V2,
    CAPS1_CONTROL_ABI,
    CONTROL_ABI_VERSION_WIRE,
    CONTROL_REGISTER_NAMES,
    CSR_CAPS0,
    CSR_CAPS1,
    CSR_CMD_CRC,
    CSR_CMD_HI,
    CSR_CMD_LEN,
    CSR_CMD_LO,
    CSR_CTRL_COMMIT,
    CSR_CTRL_COMMON_WAIT,
    CSR_CTRL_DATA_WAIT,
    CSR_CTRL_ECHO_CRC,
    CSR_CTRL_ERROR,
    CSR_CTRL_EVENT_COUNT,
    CSR_CTRL_EVENT_CYCLE,
    CSR_CTRL_EVENT_LENGTH,
    CSR_CTRL_EVENT_MODE,
    CSR_CTRL_INSTR_LATENCY,
    CSR_CTRL_INSTR_WAIT,
    CSR_CTRL_IRQ_ENABLE,
    CSR_CTRL_IRQ_MASK,
    CSR_CTRL_MISC,
    CSR_CTRL_STATUS,
    CSR_CTRL_VERSION,
    CSR_DNA_HI,
    CSR_DNA_LO,
    CSR_DNA_MID,
    CSR_DOORBELL,
    CSR_DUT_CYCLE,
    CSR_ERROR,
    CSR_ID,
    CSR_IDENTITY_FLAGS,
    CSR_IMAGE_BUILD,
    CSR_IMAGE_PROFILE,
    CSR_IMAGE_TAG,
    CSR_IRQ_OBS,
    CSR_PROTOCOL,
    CSR_RESP_COUNT,
    CSR_RESP_CRC,
    CSR_RESP_LEN,
    CSR_RUN_HI,
    CSR_RUN_LO,
    CSR_SOFT_RESET,
    CSR_STATUS,
    CSR_STATUS_DONE,
    CSR_STATUS_DUMP,
    CSR_STATUS_ERROR,
    EXPECTED_ID,
    EXPECTED_IMAGE_BUILD,
    EXPECTED_IMAGE_PROFILE,
    EXPECTED_IMAGE_TAG,
    EXPECTED_PROTOCOL,
    MvpResponse,
    RESPONSE_BITMAP_BYTES,
    RESPONSE_BITMAP_VERSION,
    RESPONSE_MAGIC,
    RESPONSE_V2_BYTES,
)


class FakeAvpHardware:
    """Register-level model of the VEK280 Ibex-PCOV hardware windows."""

    def __init__(
        self,
        *,
        caps1: int = CAPS1_BITMAP_V2 | CAPS1_CONTROL_ABI,
        dump_polls_before_done: int = 0,
        reject_commit_code: int = 0,
        dut_status: int = 1,
        dut_error: int = 0,
        dut_cycles: int = 88,
        hit_bits: tuple[int, ...] = (0, 1, 7, 42, 259, 1167),
    ) -> None:
        self.cmd_mem = bytearray(AXI_CMD_BYTES)
        self.resp_mem = bytearray(AXI_RESP_BYTES)
        self.regs: dict[int, int] = {
            CSR_ID: EXPECTED_ID,
            CSR_PROTOCOL: EXPECTED_PROTOCOL,
            CSR_CAPS0: 1,
            CSR_CAPS1: caps1,
            CSR_IMAGE_TAG: EXPECTED_IMAGE_TAG,
            CSR_IMAGE_PROFILE: EXPECTED_IMAGE_PROFILE,
            CSR_IMAGE_BUILD: EXPECTED_IMAGE_BUILD,
            CSR_IDENTITY_FLAGS: 0x3,  # fingerprint valid + dna valid, simulation=0
            CSR_DNA_LO: 0xDEADBEEF,
            CSR_DNA_MID: 0x12345678,
            CSR_DNA_HI: 0xCAFEBABE,
            CSR_STATUS: 0,
            CSR_ERROR: 0,
            CSR_CTRL_ERROR: 0,
            CSR_CTRL_STATUS: 0,
            CSR_RESP_LEN: RESPONSE_V2_BYTES,
            CSR_RESP_COUNT: 0,
        }
        self.dump_polls_before_done = dump_polls_before_done
        self.reject_commit_code = reject_commit_code
        self.dut_status = dut_status
        self.dut_error = dut_error
        self.dut_cycles = dut_cycles
        self.hit_bits = hit_bits
        self._remaining_dump_polls = 0
        self._written_ctrl_offsets: set[int] = set()
        self.axi_write_log: list[tuple[int, bytes]] = []
        self.doorbell_count = 0

    def _compute_staged_control_crc32(self) -> int:
        misc = self.regs.get(CSR_CTRL_MISC, 0)
        irq = self.regs.get(CSR_CTRL_IRQ_ENABLE, 0)
        # Canonical sorted order of CONTROL_SCHEMA (18 uint32 words)
        words = [
            (misc >> 1) & 1,                    # data_err_enable
            self.regs.get(CSR_CTRL_DATA_WAIT, 0),
            (misc >> 2) & 1,                    # debug_req_enable
            self.regs.get(CSR_CTRL_EVENT_CYCLE, 120),
            self.regs.get(CSR_CTRL_EVENT_LENGTH, 12),
            self.regs.get(CSR_CTRL_EVENT_COUNT, 0),
            self.regs.get(CSR_CTRL_EVENT_MODE, 0),
            (misc >> 3) & 1,                    # fetch_disable_enable
            misc & 1,                           # instr_err_enable
            self.regs.get(CSR_CTRL_INSTR_LATENCY, 0),
            self.regs.get(CSR_CTRL_INSTR_WAIT, 0),
            (irq >> 2) & 1,                     # irq_external_enable
            (irq >> 3) & 1,                     # irq_fast_enable
            self.regs.get(CSR_CTRL_IRQ_MASK, 1),
            (irq >> 4) & 1,                     # irq_nm_enable
            irq & 1,                            # irq_software_enable
            (irq >> 1) & 1,                     # irq_timer_enable
            self.regs.get(CSR_CTRL_COMMON_WAIT, 0),
        ]
        raw = b"".join(struct.pack("<I", w & 0xFFFFFFFF) for w in words)
        return zlib.crc32(raw) & 0xFFFFFFFF

    def _on_doorbell(self) -> None:
        self.doorbell_count += 1
        cmd_len = self.regs.get(CSR_CMD_LEN, 0)
        img = bytes(self.cmd_mem[:cmd_len])
        crc = zlib.crc32(img) & 0xFFFFFFFF
        self.regs[CSR_CMD_CRC] = crc
        bm = bytearray(RESPONSE_BITMAP_BYTES)
        for bit in self.hit_bits:
            bm[bit // 8] |= 1 << (bit % 8)
        obs = tuple(
            0x50434F56 if i == 0 else (0x80000000 if i == 1 else (0xFFFFFFFF if i == 2 else (0x1000 + i)))
            for i in range(16)
        )
        wait_penalty = self.regs.get(CSR_CTRL_COMMON_WAIT, 0) * 20
        cycles = self.dut_cycles + wait_penalty
        resp = MvpResponse(
            version=RESPONSE_BITMAP_VERSION,
            magic=RESPONSE_MAGIC,
            status=self.dut_status,
            covsum=len(set(self.hit_bits)),
            cycles=cycles,
            error=self.dut_error,
            observation=obs,
            point_bitmap=bytes(bm),
        )
        wire = resp.to_bytes()
        self.resp_mem[: len(wire)] = wire
        self.regs[CSR_RESP_LEN] = len(wire)
        self.regs[CSR_RESP_CRC] = zlib.crc32(wire) & 0xFFFFFFFF
        self.regs[CSR_RESP_COUNT] = 1
        self.regs[CSR_DUT_CYCLE] = cycles
        if self.regs.get(CSR_CTRL_IRQ_ENABLE, 0):
            self.regs[CSR_IRQ_OBS] = self.regs.get(CSR_CTRL_EVENT_LENGTH, 1)
        self._remaining_dump_polls = self.dump_polls_before_done
        self.regs[CSR_STATUS] = CSR_STATUS_DUMP if self._remaining_dump_polls > 0 else CSR_STATUS_DONE

    def write(self, address: int, payload: bytes) -> None:
        self.axi_write_log.append((address, bytes(payload)))
        if AXI_CMD_BASE <= address < AXI_CMD_BASE + AXI_CMD_BYTES:
            off = address - AXI_CMD_BASE
            self.cmd_mem[off : off + len(payload)] = payload
            return
        if AXI_CSR_BASE <= address < AXI_CSR_BASE + AXI_CSR_BYTES:
            off = address - AXI_CSR_BASE
            val = struct.unpack("<I", payload[:4])[0]
            if off == CSR_SOFT_RESET and val:
                self.regs[CSR_STATUS] = 0
                self.regs[CSR_ERROR] = 0
                self.regs[CSR_CTRL_ERROR] = 0
                self._written_ctrl_offsets.clear()
                return
            self.regs[off] = val
            if off in CONTROL_REGISTER_NAMES:
                self._written_ctrl_offsets.add(off)
            elif off == CSR_CTRL_COMMIT and val:
                if self.reject_commit_code:
                    self.regs[CSR_CTRL_ERROR] = self.reject_commit_code
                elif (
                    self.regs.get(CSR_CTRL_VERSION) != CONTROL_ABI_VERSION_WIRE
                    or len(self._written_ctrl_offsets) != len(CONTROL_REGISTER_NAMES)
                    or self.regs.get(CSR_CTRL_ECHO_CRC) != self._compute_staged_control_crc32()
                ):
                    self.regs[CSR_CTRL_ERROR] = 0x105
                else:
                    self.regs[CSR_CTRL_ERROR] = 0
                    self.regs[CSR_CTRL_STATUS] = 1
            elif off == CSR_DOORBELL and val:
                self._on_doorbell()
            return
        raise ValueError(f"write outside simulated windows: 0x{address:x}")

    def read(self, address: int, size: int) -> bytes:
        if AXI_RESP_BASE <= address < AXI_RESP_BASE + AXI_RESP_BYTES:
            off = address - AXI_RESP_BASE
            return bytes(self.resp_mem[off : off + size])
        if AXI_CSR_BASE <= address < AXI_CSR_BASE + AXI_CSR_BYTES:
            off = address - AXI_CSR_BASE
            if off == CSR_STATUS and self._remaining_dump_polls > 0:
                self._remaining_dump_polls -= 1
                if self._remaining_dump_polls == 0:
                    self.regs[CSR_STATUS] = CSR_STATUS_DONE
                    return struct.pack("<I", CSR_STATUS_DUMP)
                return struct.pack("<I", CSR_STATUS_DUMP)
            val = self.regs.get(off, 0)
            return struct.pack("<I", val & 0xFFFFFFFF)
        if AXI_CMD_BASE <= address < AXI_CMD_BASE + AXI_CMD_BYTES:
            off = address - AXI_CMD_BASE
            return bytes(self.cmd_mem[off : off + size])
        raise ValueError(f"read outside simulated windows: 0x{address:x}")


class FakeXSDBSession:
    """Simulates XSDB ``mwr``/``mrd -force -value`` against :class:`FakeAvpHardware`."""

    def __init__(self, hw: FakeAvpHardware) -> None:
        self.hw = hw
        self._open = False
        self.commands: list[str] = []

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def send(self, command: str, *, timeout_s: float | None = None) -> str:
        self.commands.append(command)
        if command.startswith("mwr"):
            addr = int(command.split()[2], 0)
            tokens = command.split("{", 1)[1].split("}", 1)[0].split()
            raw = b"".join(struct.pack("<I", int(t, 16)) for t in tokens)
            self.hw.write(addr, raw)
            return ""
        if "mrd -force -value" in command:
            m = re.search(r"mrd -force -value 0x([0-9a-fA-F]+) (\d+)", command)
            assert m is not None, command
            addr = int(m.group(1), 16)
            count = int(m.group(2))
            raw = self.hw.read(addr, count * 4)
            words = [f"{struct.unpack('<I', raw[i*4:(i+1)*4])[0]:08x}" for i in range(count)]
            return "AVP_MRD " + " ".join(words) + "\n"
        return ""
