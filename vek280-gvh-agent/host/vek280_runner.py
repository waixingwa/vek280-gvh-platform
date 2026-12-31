#!/usr/bin/env python3
"""Transport-agnostic VEK280 Ibex-PCOV runner (Layer-0 Exokernel API).

Defaults to native USB-JTAG (:class:`JtagTransport`) while preserving PCIe XDMA
(:class:`XdmaTransport`) through the peer :class:`AxiTransport` interface.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Mapping, Sequence
import zlib

from .coverage import BitmapMap, CoverageSummary, decode_bitmap, default_bitmap_map_path, load_bitmap_map
from .protocol import (
    AXI_RESP_BYTES,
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
    CSR_CTRL_ECHO_CRC,
    CSR_CTRL_ERROR,
    CSR_CTRL_STATUS,
    CSR_CTRL_VERSION,
    CSR_DATA_ERR_OBS,
    CSR_DATA_WAIT_OBS,
    CSR_DEBUG_OBS,
    CSR_DNA_HI,
    CSR_DNA_LO,
    CSR_DNA_MID,
    CSR_DOORBELL,
    CSR_DUT_CYCLE,
    CSR_ERROR,
    CSR_FETCH_OFF_OBS,
    CSR_FIRST_FAIL,
    CSR_ID,
    CSR_IDENTITY_FLAGS,
    CSR_IMAGE_BUILD,
    CSR_IMAGE_PROFILE,
    CSR_IMAGE_TAG,
    CSR_INSTR_ERR_OBS,
    CSR_INSTR_LAT_OBS,
    CSR_INSTR_WAIT_OBS,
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
    CSR_STATUS_ERROR,
    ControlABIError,
    EXPECTED_ID,
    EXPECTED_IMAGE_BUILD,
    EXPECTED_IMAGE_PROFILE,
    EXPECTED_IMAGE_TAG,
    EXPECTED_PROTOCOL,
    IDENTITY_DNA_VALID,
    IDENTITY_FINGERPRINT_VALID,
    IDENTITY_SIMULATION,
    LINE_BYTES,
    MAX_IMAGE_BYTES,
    MvpResponse,
    OBSERVATION_MAGIC,
    ProtocolError,
    RESPONSE_HEADER_BYTES,
    RESPONSE_V2_BYTES,
    UnsupportedControlError,
    build_image,
    build_image_from_files,
    control_register_values,
    control_vector_crc32,
    non_default_controls,
    normalize_controls,
    validate_backend_capabilities,
)
from .transport import AxiTransport, TransportError, create_transport


@dataclass(frozen=True)
class RunResult:
    """Clean Layer-0 execution verdict suitable for Growing Harness or CLI."""

    transport: str
    run_seq: int
    image_sha256: str
    raw_response: bytes
    response_sha256: str
    response: MvpResponse
    csr_readback: dict[str, int]
    accepted: bool
    reject_reason: str
    coverage: CoverageSummary | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "run_seq": self.run_seq,
            "accepted": self.accepted,
            "reject_reason": self.reject_reason,
            "status": self.response.status,
            "status_name": self.response.status_name,
            "cycles": self.response.cycles,
            "error": self.response.error,
            "bitmap_popcount": self.response.bitmap_popcount,
            "bitmap_sha256": self.response.bitmap_sha256,
            "response_sha256": self.response_sha256,
            "image_sha256": self.image_sha256,
            "observation": [f"0x{w:08x}" for w in self.response.observation],
            "coverage_percent": None if self.coverage is None else self.coverage.coverage_percent,
        }


class Vek280Runner:
    """Executes RISC-V Ibex-PCOV workloads over any :class:`AxiTransport`."""

    def __init__(
        self,
        transport: AxiTransport,
        *,
        timeout_s: float = 15.0,
        poll_interval_s: float = 0.02,
        reset_delay_s: float = 0.02,
        require_identity: bool = True,
        expected_image_tag: int = EXPECTED_IMAGE_TAG,
        expected_image_profile: int = EXPECTED_IMAGE_PROFILE,
        expected_image_build: int | None = EXPECTED_IMAGE_BUILD,
        bitmap_map: BitmapMap | None = None,
    ) -> None:
        self.transport = transport
        self.timeout_s = max(0.1, float(timeout_s))
        self.poll_interval_s = max(0.001, float(poll_interval_s))
        self.reset_delay_s = max(0.0, float(reset_delay_s))
        self.require_identity = bool(require_identity)
        self.expected_image_tag = int(expected_image_tag) & 0xFFFFFFFF
        self.expected_image_profile = int(expected_image_profile) & 0xFFFFFFFF
        self.expected_image_build = None if expected_image_build is None else int(expected_image_build) & 0xFFFFFFFF
        self.bitmap_map = bitmap_map
        self.identity: dict[str, int] = {}
        self.control_abi_supported: bool = False
        self._opened = False

    def __enter__(self) -> "Vek280Runner":
        self.open()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def open(self) -> None:
        if self._opened and self.transport.is_open:
            return
        self.transport.open()
        try:
            self.identity = self.read_identity()
            self.control_abi_supported = bool(int(self.identity.get("CAPS1", 0)) & CAPS1_CONTROL_ABI)
            if self.require_identity:
                self.validate_identity(self.identity)
            self._opened = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self._opened = False
        self.transport.close()

    def read_identity(self) -> dict[str, int]:
        regs = {
            "ID": CSR_ID,
            "PROTOCOL": CSR_PROTOCOL,
            "CAPS0": CSR_CAPS0,
            "CAPS1": CSR_CAPS1,
            "IMAGE_TAG": CSR_IMAGE_TAG,
            "IMAGE_PROFILE": CSR_IMAGE_PROFILE,
            "IMAGE_BUILD": CSR_IMAGE_BUILD,
            "IDENTITY_FLAGS": CSR_IDENTITY_FLAGS,
            "DNA_LO": CSR_DNA_LO,
            "DNA_MID": CSR_DNA_MID,
            "DNA_HI": CSR_DNA_HI,
            "STATUS": CSR_STATUS,
            "ERROR": CSR_ERROR,
        }
        return {name: self.transport.read_csr(offset) for name, offset in regs.items()}

    def validate_identity(self, identity: Mapping[str, int] | None = None) -> None:
        vals = dict(self.identity if identity is None else identity)
        if vals.get("ID") != EXPECTED_ID:
            raise TransportError(f"unexpected FPGA ID 0x{vals.get('ID', 0):08x}")
        if vals.get("PROTOCOL") != EXPECTED_PROTOCOL:
            raise TransportError(f"unsupported FPGA protocol {vals.get('PROTOCOL')}")
        if vals.get("IMAGE_TAG") != self.expected_image_tag:
            raise TransportError(
                f"unexpected IMAGE_TAG 0x{vals.get('IMAGE_TAG', 0):08x} != 0x{self.expected_image_tag:08x}"
            )
        if vals.get("IMAGE_PROFILE") != self.expected_image_profile:
            raise TransportError(
                f"unexpected IMAGE_PROFILE 0x{vals.get('IMAGE_PROFILE', 0):08x} != 0x{self.expected_image_profile:08x}"
            )
        if self.expected_image_build is not None and vals.get("IMAGE_BUILD") != self.expected_image_build:
            raise TransportError(
                f"unexpected IMAGE_BUILD 0x{vals.get('IMAGE_BUILD', 0):08x} != 0x{self.expected_image_build:08x}"
            )
        flags = int(vals.get("IDENTITY_FLAGS", 0))
        req = IDENTITY_FINGERPRINT_VALID | IDENTITY_DNA_VALID
        if (flags & req) != req or (flags & IDENTITY_SIMULATION):
            raise TransportError(f"invalid IDENTITY_FLAGS 0x{flags:08x}")

    def read_csr_readback(self) -> dict[str, int]:
        regs = {
            "STATUS": CSR_STATUS,
            "ERROR": CSR_ERROR,
            "RESP_LEN": CSR_RESP_LEN,
            "RESP_CRC": CSR_RESP_CRC,
            "RESP_COUNT": CSR_RESP_COUNT,
            "FIRST_FAIL": CSR_FIRST_FAIL,
            "DUT_CYCLE": CSR_DUT_CYCLE,
            "CMD_CRC": CSR_CMD_CRC,
            "RUN_LO": CSR_RUN_LO,
            "RUN_HI": CSR_RUN_HI,
            **{name: offset for offset, name in CONTROL_REGISTER_NAMES.items()},
            "CTRL_ERROR": CSR_CTRL_ERROR,
            "CTRL_ECHO_CRC": CSR_CTRL_ECHO_CRC,
            "CTRL_VERSION": CSR_CTRL_VERSION,
            "CTRL_STATUS": CSR_CTRL_STATUS,
            "IRQ_OBS": CSR_IRQ_OBS,
            "DEBUG_OBS": CSR_DEBUG_OBS,
            "INSTR_ERR_OBS": CSR_INSTR_ERR_OBS,
            "DATA_ERR_OBS": CSR_DATA_ERR_OBS,
            "FETCH_OFF_OBS": CSR_FETCH_OFF_OBS,
            "INSTR_WAIT_OBS": CSR_INSTR_WAIT_OBS,
            "DATA_WAIT_OBS": CSR_DATA_WAIT_OBS,
            "INSTR_LAT_OBS": CSR_INSTR_LAT_OBS,
        }
        return {name: self.transport.read_csr(offset) for name, offset in regs.items()}

    def run_image(
        self,
        image: bytes,
        *,
        run_seq: int = 0,
        controls: Mapping[str, Any] | None = None,
    ) -> RunResult:
        """Execute one padded command image using the exact hardware wire sequence."""
        if len(image) == 0 or len(image) > MAX_IMAGE_BYTES or len(image) % LINE_BYTES:
            raise ProtocolError(f"image length must be non-zero 32-byte multiple <= {MAX_IMAGE_BYTES}")
        norm_controls = normalize_controls(controls)
        validate_backend_capabilities(norm_controls)
        if not self._opened or not self.transport.is_open:
            self.open()

        non_default = non_default_controls(norm_controls)
        if non_default and not self.control_abi_supported:
            raise UnsupportedControlError(non_default)

        # 1. Soft reset + upload command image
        self.transport.write_csr(CSR_SOFT_RESET, 1)
        if self.reset_delay_s > 0:
            time.sleep(self.reset_delay_s)
        self.transport.write_cmd(image, offset=0)

        # 2. Write execution metadata CSRs
        image_crc = zlib.crc32(image) & 0xFFFFFFFF
        for offset, value in (
            (CSR_RUN_LO, run_seq & 0xFFFFFFFF),
            (CSR_RUN_HI, (run_seq >> 32) & 0xFFFFFFFF),
            (CSR_CMD_LO, 0),
            (CSR_CMD_HI, 0),
            (CSR_CMD_LEN, len(image)),
            (CSR_CMD_CRC, image_crc),
        ):
            self.transport.write_csr(offset, value)

        # 3. Write all 11 control staging CSRs
        ctrl_regs = control_register_values(norm_controls)
        for offset, value in ctrl_regs.items():
            self.transport.write_csr(offset, value)

        # 4. Readback staging CSRs and commit control ABI when supported
        if self.control_abi_supported:
            for offset, expected_val in ctrl_regs.items():
                actual_val = self.transport.read_csr(offset)
                if actual_val != (expected_val & 0xFFFFFFFF):
                    name = CONTROL_REGISTER_NAMES[offset]
                    raise ControlABIError(
                        "control_readback_mismatch",
                        f"staging readback {name}=0x{actual_val:08x} != 0x{expected_val:08x}",
                        field=name,
                    )
            echo_crc = control_vector_crc32(norm_controls)
            self.transport.write_csr(CSR_CTRL_VERSION, CONTROL_ABI_VERSION_WIRE)
            self.transport.write_csr(CSR_CTRL_ECHO_CRC, echo_crc)
            self.transport.write_csr(CSR_CTRL_COMMIT, 1)
            commit_err = self.transport.read_csr(CSR_CTRL_ERROR)
            if commit_err:
                raise ControlABIError("control_commit", f"FPGA rejected control commit: 0x{commit_err:08x}")

        # 5. Ring doorbell and poll status until DONE or ERROR
        self.transport.write_csr(CSR_DOORBELL, 1)
        deadline = time.monotonic() + self.timeout_s
        terminal_status = 0
        while time.monotonic() < deadline:
            st = self.transport.read_csr(CSR_STATUS)
            if st & (CSR_STATUS_DONE | CSR_STATUS_ERROR):
                terminal_status = st
                break
            time.sleep(self.poll_interval_s)
        if terminal_status == 0:
            raise TimeoutError(f"FPGA status poll timed out after {self.timeout_s:g}s")

        # 6. Read terminal CSRs & response payload
        readback = self.read_csr_readback()
        resp_len = int(readback.get("RESP_LEN", 0))
        if resp_len < RESPONSE_HEADER_BYTES or resp_len > AXI_RESP_BYTES:
            resp_len = RESPONSE_V2_BYTES
        raw_resp = self.transport.read_resp(resp_len, offset=0)
        response = MvpResponse.from_bytes(raw_resp, allow_invalid_status=True)

        # 7. Fail-closed acceptance check
        reject_reason = ""
        if terminal_status & CSR_STATUS_ERROR or readback.get("ERROR", 0) != 0:
            reject_reason = f"csr_error:0x{readback.get('ERROR', 0):x}"
        elif response.status not in {1, 2}:
            reject_reason = f"dut_status:{response.status_name}"
        elif response.error != 0:
            reject_reason = f"response_error:0x{response.error:x}"
        elif readback.get("CMD_CRC", 0) != image_crc:
            reject_reason = "cmd_crc_mismatch"

        cov = decode_bitmap(response.point_bitmap, self.bitmap_map) if self.bitmap_map is not None else None
        return RunResult(
            transport=self.transport.transport_name,
            run_seq=run_seq,
            image_sha256=hashlib.sha256(image).hexdigest(),
            raw_response=raw_resp,
            response_sha256=hashlib.sha256(raw_resp).hexdigest(),
            response=response,
            csr_readback=readback,
            accepted=(reject_reason == ""),
            reject_reason=reject_reason,
            coverage=cov,
        )

    def run_program(
        self,
        testcase_words: Sequence[int],
        *,
        controls: Mapping[str, Any] | None = None,
        run_seq: int = 0,
    ) -> RunResult:
        """High-level entry point for Growing Harness / external agents."""
        built = build_image(testcase_words, controls=controls)
        return self.run_image(built.image, run_seq=run_seq, controls=built.controls)


# Self-contained RV32I smoke program (matches docs/hardware-smoke.md oracle):
#   obs[0] @ 0x800c0 = 0x50434F56 ("PCOV")
#   obs[1] @ 0x800c4 = 0x7fffffff + 1 = 0x80000000
#   obs[2] @ 0x800c8 = 0x80000000 ^ 0x7fffffff = 0xffffffff
BUILTIN_SMOKE_PROGRAM: tuple[int, ...] = (
    0x00080237,  # lui  x4, 0x80          -> x4 = 0x00080000 (obs base high)
    0x504352B7,  # lui  x5, 0x50435       -> x5 = 0x50435000
    0xF5628293,  # addi x5, x5, -170      -> x5 = 0x50434F56 ("PCOV")
    0x0C522023,  # sw   x5, 0x0c0(x4)     -> obs[0] = 0x50434F56
    0x80000337,  # lui  x6, 0x80000       -> x6 = 0x80000000
    0xFFF30313,  # addi x6, x6, -1        -> x6 = 0x7fffffff
    0x00130393,  # addi x7, x6, 1         -> x7 = 0x80000000
    0x0063C433,  # xor  x8, x7, x6        -> x8 = 0xffffffff
    0x0C722223,  # sw   x7, 0x0c4(x4)     -> obs[1] = 0x80000000
    0x0C822423,  # sw   x8, 0x0c8(x4)     -> obs[2] = 0xffffffff
)


def run_builtin_smoke(runner: Vek280Runner) -> dict[str, Any]:
    """Run baseline (wait=0) and wait2 (wait=2) and check oracle + timing + bitmap."""
    res_base = runner.run_program(BUILTIN_SMOKE_PROGRAM, controls={"mem_wait_cycles": 0}, run_seq=1)
    res_wait = runner.run_program(BUILTIN_SMOKE_PROGRAM, controls={"mem_wait_cycles": 2}, run_seq=2)

    checks: dict[str, bool] = {}
    for label, res in (("baseline", res_base), ("wait2", res_wait)):
        checks[f"{label}_accepted"] = res.accepted
        checks[f"{label}_obs_magic"] = res.response.observation[0] == OBSERVATION_MAGIC
        checks[f"{label}_obs_wrapped"] = res.response.observation[1] == 0x80000000
        checks[f"{label}_obs_mixed"] = res.response.observation[2] == 0xFFFFFFFF
        checks[f"{label}_bitmap_nonempty"] = res.response.bitmap_popcount > 0
    checks["wait2_slower_than_baseline"] = res_wait.response.cycles > res_base.response.cycles
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "baseline": res_base.to_summary_dict(),
        "wait2": res_wait.to_summary_dict(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transport",
        choices=("jtag", "xdma"),
        default="jtag",
        help="AXI transport backend (default: jtag; xdma preserved for PCIe hosts)",
    )
    parser.add_argument("--xsdb", default="xsdb", help="path to xsdb executable (jtag)")
    parser.add_argument("--hw-server-url", default=None, help="optional hw_server URL, e.g. TCP:127.0.0.1:3132")
    parser.add_argument("--h2c", default="/dev/xdma0_h2c_0", help="XDMA H2C node (xdma)")
    parser.add_argument("--c2h", default="/dev/xdma0_c2h_0", help="XDMA C2H node (xdma)")
    parser.add_argument("--probe-only", action="store_true", help="only open, read and validate FPGA identity")
    parser.add_argument("--smoke", action="store_true", help="run built-in self-contained baseline + wait2 smoke check")
    parser.add_argument("--hex", type=Path, help="RISC-V .hex testcase file")
    parser.add_argument("--ctrl", type=Path, help="optional .ctrl control file")
    parser.add_argument("--bitmap-map", type=Path, default=default_bitmap_map_path())
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)

    if args.transport == "jtag":
        transport = create_transport("jtag", xsdb=args.xsdb, hw_server_url=args.hw_server_url)
    else:
        transport = create_transport("xdma", h2c_path=args.h2c, c2h_path=args.c2h)

    bmap = load_bitmap_map(args.bitmap_map) if args.bitmap_map and args.bitmap_map.is_file() else None
    with Vek280Runner(transport, timeout_s=args.timeout, bitmap_map=bmap) as runner:
        if args.probe_only:
            print(
                json.dumps(
                    {
                        "transport": transport.transport_name,
                        "identity": {k: f"0x{v:08x}" for k, v in runner.identity.items()},
                        "control_abi_supported": runner.control_abi_supported,
                    },
                    indent=2,
                )
            )
            return 0
        if args.smoke:
            report = run_builtin_smoke(runner)
            print(json.dumps(report, indent=2))
            return 0 if report["passed"] else 1
        if not args.hex:
            parser.error("--hex is required unless --probe-only or --smoke is set")
        built = build_image_from_files(args.hex, args.ctrl)
        result = runner.run_image(built.image, run_seq=1, controls=built.controls)
        print(json.dumps(result.to_summary_dict(), indent=2))
        return 0 if result.accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
