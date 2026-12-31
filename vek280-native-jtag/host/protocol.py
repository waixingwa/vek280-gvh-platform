"""Wire protocol, image packing, control ABI, and CSR map for VEK280 Ibex-PCOV.

This module is transport-agnostic: it contains zero XDMA, PCIe, or XSDB code.
Constants and packing rules match ``avp_csr.sv`` and ``avp_ibex_pcov_mvp.sv``
bit-for-bit so that both JTAG and XDMA transports remain 100% compatible with
the validated hardware ABI and golden SHA-256 smoke fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
from typing import Any, Mapping, Sequence
import zlib


# ---------------------------------------------------------------------------
# AXI Window Layout (frozen across JTAG and XDMA/QDMA)
# ---------------------------------------------------------------------------
AXI_CMD_BASE = 0xC0000000
AXI_RESP_BASE = 0xC0002000
AXI_CSR_BASE = 0xC0004000
AXI_CMD_BYTES = 0x2000
AXI_RESP_BYTES = 0x2000
AXI_CSR_BYTES = 0x1000

# ---------------------------------------------------------------------------
# Image & Response Wire Constants
# ---------------------------------------------------------------------------
MAX_IMAGE_BYTES = 8192
LINE_BYTES = 32
PREFIX_WORDS = 0x200 // 4  # 128 words
TERMINATOR = 0x00000033
NOP = 0x00000013
OBSERVATION_BASE = 0x000800C0
OBSERVATION_MAGIC = 0x50434F56  # "PCOV"
RESPONSE_MAGIC = 0x5542584D  # "UBXM"
RESPONSE_VERSION = 1
RESPONSE_BITMAP_VERSION = 2
RESPONSE_HEADER_BYTES = 96
PCOV_TOTAL_POINTS = 1168
RESPONSE_BITMAP_BYTES = (PCOV_TOTAL_POINTS + 7) // 8  # 146 bytes
RESPONSE_BITMAP_PADDED_BYTES = ((RESPONSE_BITMAP_BYTES + LINE_BYTES - 1) // LINE_BYTES) * LINE_BYTES  # 160 bytes
RESPONSE_V2_BYTES = RESPONSE_HEADER_BYTES + RESPONSE_BITMAP_PADDED_BYTES  # 256 bytes

# ---------------------------------------------------------------------------
# avp_csr.sv Register Offsets
# ---------------------------------------------------------------------------
CSR_ID = 0x000
CSR_PROTOCOL = 0x004
CSR_CAPS0 = 0x008
CSR_CAPS1 = 0x00C
CSR_IMAGE_TAG = 0x010
CSR_IMAGE_PROFILE = 0x014
CSR_IMAGE_BUILD = 0x018
CSR_IDENTITY_FLAGS = 0x01C
CSR_STATUS = 0x020
CSR_ERROR = 0x024
CSR_RUN_LO = 0x028
CSR_RUN_HI = 0x02C
CSR_CMD_LO = 0x030
CSR_CMD_HI = 0x034
CSR_CMD_LEN = 0x038
CSR_CMD_CRC = 0x03C
CSR_DOORBELL = 0x040
CSR_RESP_LEN = 0x04C
CSR_RESP_CRC = 0x050
CSR_RESP_COUNT = 0x054
CSR_FIRST_FAIL = 0x058
CSR_DUT_CYCLE = 0x05C
CSR_DNA_LO = 0x060
CSR_DNA_MID = 0x064
CSR_DNA_HI = 0x068
CSR_CTRL_COMMON_WAIT = 0x070
CSR_CTRL_INSTR_WAIT = 0x074
CSR_CTRL_DATA_WAIT = 0x078
CSR_CTRL_INSTR_LATENCY = 0x07C
CSR_CTRL_IRQ_ENABLE = 0x080
CSR_CTRL_IRQ_MASK = 0x084
CSR_CTRL_MISC = 0x088
CSR_CTRL_EVENT_MODE = 0x08C
CSR_CTRL_EVENT_COUNT = 0x090
CSR_CTRL_EVENT_CYCLE = 0x094
CSR_CTRL_EVENT_LENGTH = 0x098
CSR_CTRL_STATUS = 0x0A0
CSR_IRQ_OBS = 0x0A4
CSR_DEBUG_OBS = 0x0A8
CSR_INSTR_ERR_OBS = 0x0AC
CSR_DATA_ERR_OBS = 0x0B0
CSR_FETCH_OFF_OBS = 0x0B4
CSR_INSTR_WAIT_OBS = 0x0B8
CSR_DATA_WAIT_OBS = 0x0BC
CSR_INSTR_LAT_OBS = 0x0C0
CSR_CTRL_COMMIT = 0x0C4
CSR_CTRL_ERROR = 0x0C8
CSR_CTRL_ECHO_CRC = 0x0CC
CSR_CTRL_VERSION = 0x0D0
CSR_SOFT_RESET = 0x100

CSR_STATUS_DONE = 1 << 5
CSR_STATUS_DUMP = 1 << 6
CSR_STATUS_ERROR = 1 << 7

EXPECTED_ID = 0x41565031  # ASCII "AVP1"
EXPECTED_PROTOCOL = 1
EXPECTED_IMAGE_TAG = 0x55323030  # ASCII "U200" (frozen RTL tag)
EXPECTED_IMAGE_PROFILE = 0x00010001
EXPECTED_IMAGE_BUILD = int(os.environ.get("FPGA_EXPECTED_IMAGE_BUILD", "0x20260919"), 0)

CAPS1_BITMAP_V2 = 1 << 9
CAPS1_CONTROL_ABI = 1 << 10
IDENTITY_FINGERPRINT_VALID = 1 << 0
IDENTITY_DNA_VALID = 1 << 1
IDENTITY_SIMULATION = 1 << 2

CONTROL_ABI_VERSION = "ibex-direct-control-v1"
CONTROL_ABI_VERSION_WIRE = 1

CONTROL_SCHEMA: dict[str, dict[str, int | str]] = {
    "irq_software_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "irq_timer_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "irq_external_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "irq_fast_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "irq_fast_mask": {"min": 0, "max": 32767, "default": 1, "kind": "uint15"},
    "irq_nm_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "debug_req_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "instr_err_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "data_err_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "fetch_disable_enable": {"min": 0, "max": 1, "default": 0, "kind": "bool"},
    "mem_wait_cycles": {"min": 0, "max": 64, "default": 0, "kind": "uint7"},
    "instr_wait_cycles": {"min": 0, "max": 64, "default": 0, "kind": "uint7"},
    "data_wait_cycles": {"min": 0, "max": 64, "default": 0, "kind": "uint7"},
    "instr_latency_cycles": {"min": 0, "max": 64, "default": 0, "kind": "uint7"},
    "event_trigger_mode": {"min": 0, "max": 3, "default": 0, "kind": "uint2"},
    "event_trigger_count": {"min": 0, "max": 1024, "default": 0, "kind": "uint11"},
    "event_cycle": {"min": 1, "max": 100000, "default": 120, "kind": "uint17"},
    "event_length": {"min": 1, "max": 10000, "default": 12, "kind": "uint14"},
}
CONTROL_DEFAULTS = {name: int(spec["default"]) for name, spec in CONTROL_SCHEMA.items()}
CONTROL_CANONICAL_FIELDS = tuple(sorted(CONTROL_SCHEMA))
CONTROL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(
        {"version": CONTROL_ABI_VERSION, "fields": CONTROL_SCHEMA},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
).hexdigest()

CONTROL_REGISTER_NAMES: dict[int, str] = {
    CSR_CTRL_COMMON_WAIT: "CTRL_COMMON_WAIT",
    CSR_CTRL_INSTR_WAIT: "CTRL_INSTR_WAIT",
    CSR_CTRL_DATA_WAIT: "CTRL_DATA_WAIT",
    CSR_CTRL_INSTR_LATENCY: "CTRL_INSTR_LATENCY",
    CSR_CTRL_IRQ_ENABLE: "CTRL_IRQ_ENABLE",
    CSR_CTRL_IRQ_MASK: "CTRL_IRQ_MASK",
    CSR_CTRL_MISC: "CTRL_MISC",
    CSR_CTRL_EVENT_MODE: "CTRL_EVENT_MODE",
    CSR_CTRL_EVENT_COUNT: "CTRL_EVENT_COUNT",
    CSR_CTRL_EVENT_CYCLE: "CTRL_EVENT_CYCLE",
    CSR_CTRL_EVENT_LENGTH: "CTRL_EVENT_LENGTH",
}

WRITABLE_CSR_OFFSETS = frozenset(
    {
        CSR_SOFT_RESET,
        CSR_RUN_LO,
        CSR_RUN_HI,
        CSR_CMD_LO,
        CSR_CMD_HI,
        CSR_CMD_LEN,
        CSR_CMD_CRC,
        CSR_DOORBELL,
        CSR_CTRL_COMMIT,
        CSR_CTRL_ECHO_CRC,
        CSR_CTRL_VERSION,
        *CONTROL_REGISTER_NAMES.keys(),
    }
)


class ProtocolError(ValueError):
    """Malformed image, control dictionary, or response wire payload."""


class ControlABIError(ProtocolError):
    """A control dictionary violates the versioned control ABI."""

    def __init__(self, code: str, message: str, *, field: str = "") -> None:
        self.code = str(code)
        self.field = str(field)
        super().__init__(f"{self.code}: {message}")


class UnsupportedControlError(ProtocolError):
    """One or more requested non-zero controls are unsupported by the image."""

    def __init__(self, controls: Mapping[str, int]) -> None:
        self.controls = dict(controls)
        details = ", ".join(f"{k}={v}" for k, v in sorted(self.controls.items()))
        super().__init__(f"unsupported_control: {details}")


def _parse_int(text: str, *, field: str) -> int:
    value_text = text.strip().lower()
    if value_text in {"true", "yes", "on"}:
        return 1
    if value_text in {"false", "no", "off"}:
        return 0
    try:
        return int(value_text, 0)
    except ValueError:
        try:
            return int(value_text, 16)
        except ValueError as exc:
            raise ProtocolError(f"invalid integer for {field}: {text!r}") from exc


def normalize_controls(controls: Mapping[str, Any] | None) -> dict[str, int]:
    """Validate and normalize control fields into sorted canonical key order."""
    if controls is None:
        return {}
    if not isinstance(controls, Mapping):
        raise ControlABIError("invalid_controls", f"controls must be a mapping, got {type(controls).__name__}")
    out: dict[str, int] = {}
    for key, raw_val in controls.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ControlABIError("invalid_control_name", f"invalid control name {key!r}", field=str(key))
        if key not in CONTROL_SCHEMA:
            raise ControlABIError("unknown_control", f"unknown control {key!r}", field=key)
        if isinstance(raw_val, bool):
            val = int(raw_val)
        elif isinstance(raw_val, int):
            val = raw_val
        elif isinstance(raw_val, str):
            val = _parse_int(raw_val, field=key)
        else:
            raise ControlABIError(
                "invalid_control_value",
                f"{key} must be an integer, got {type(raw_val).__name__}",
                field=key,
            )
        spec = CONTROL_SCHEMA[key]
        if val < int(spec["min"]) or val > int(spec["max"]):
            raise ControlABIError(
                "control_out_of_range",
                f"{key}={val} outside [{spec['min']}, {spec['max']}]",
                field=key,
            )
        out[key] = val
    mode = out.get("event_trigger_mode", CONTROL_DEFAULTS["event_trigger_mode"])
    count = out.get("event_trigger_count", CONTROL_DEFAULTS["event_trigger_count"])
    if mode != 3 and count != 0:
        raise ControlABIError(
            "control_combination_invalid",
            f"event_trigger_mode={mode}, event_trigger_count={count}: count must be 0 unless mode == 3",
            field="event_trigger_count",
        )
    return {k: out[k] for k in sorted(out)}


def effective_controls(controls: Mapping[str, Any] | None) -> dict[str, int]:
    norm = normalize_controls(controls)
    return {name: int(norm.get(name, CONTROL_DEFAULTS[name])) for name in CONTROL_CANONICAL_FIELDS}


def non_default_controls(controls: Mapping[str, Any] | None) -> dict[str, int]:
    norm = normalize_controls(controls)
    return {k: v for k, v in norm.items() if v != CONTROL_DEFAULTS[k]}


def validate_backend_capabilities(controls: Mapping[str, Any] | None) -> None:
    """Reject controls unsupported by the current frozen Ibex bitstream."""
    norm = normalize_controls(controls)
    if norm.get("debug_req_enable", 0):
        raise UnsupportedControlError({"debug_req_enable": norm["debug_req_enable"]})


def control_vector_crc32(controls: Mapping[str, Any] | None) -> int:
    """Compute reflected CRC-32 over the 18 canonical uint32 control words."""
    eff = effective_controls(controls)
    payload = b"".join(struct.pack("<I", eff[name] & 0xFFFFFFFF) for name in CONTROL_CANONICAL_FIELDS)
    return zlib.crc32(payload) & 0xFFFFFFFF


def control_register_values(controls: Mapping[str, Any] | None) -> dict[int, int]:
    """Pack canonical controls into the 11 avp_csr.sv staging registers."""
    values = effective_controls(controls)
    irq_enable = (
        values["irq_software_enable"]
        | (values["irq_timer_enable"] << 1)
        | (values["irq_external_enable"] << 2)
        | (values["irq_fast_enable"] << 3)
        | (values["irq_nm_enable"] << 4)
    )
    misc_enable = (
        values["instr_err_enable"]
        | (values["data_err_enable"] << 1)
        | (values["debug_req_enable"] << 2)
        | (values["fetch_disable_enable"] << 3)
    )
    return {
        CSR_CTRL_COMMON_WAIT: values["mem_wait_cycles"],
        CSR_CTRL_INSTR_WAIT: values["instr_wait_cycles"],
        CSR_CTRL_DATA_WAIT: values["data_wait_cycles"],
        CSR_CTRL_INSTR_LATENCY: values["instr_latency_cycles"],
        CSR_CTRL_IRQ_ENABLE: irq_enable,
        CSR_CTRL_IRQ_MASK: values["irq_fast_mask"],
        CSR_CTRL_MISC: misc_enable,
        CSR_CTRL_EVENT_MODE: values["event_trigger_mode"],
        CSR_CTRL_EVENT_COUNT: values["event_trigger_count"],
        CSR_CTRL_EVENT_CYCLE: values["event_cycle"],
        CSR_CTRL_EVENT_LENGTH: values["event_length"],
    }


def _encode_jal_x0(offset: int) -> int:
    if offset % 2 or offset < -(1 << 20) or offset >= (1 << 20):
        raise ProtocolError(f"jal offset out of signed 21-bit range: {offset}")
    imm = offset & ((1 << 21) - 1)
    return (
        (((imm >> 20) & 1) << 31)
        | (((imm >> 1) & 0x3FF) << 21)
        | (((imm >> 11) & 1) << 20)
        | (((imm >> 12) & 0xFF) << 12)
        | 0x6F
    )


def direct_prefix() -> list[int]:
    """Return the exact 128-word direct-Ibex boot & trap-vector prefix."""
    words = [NOP] * PREFIX_WORDS
    words[32:41] = [
        0x00000297,  # auipc t0,0
        0x08028293,  # addi t0,t0,0x80
        0x30529073,  # csrw mtvec,t0
        0xFFF00293,  # addi t0,x0,-1
        0x30429073,  # csrw mie,t0
        0x30046073,  # csrsi mstatus,8
        0x000002B7,  # lui t0,0
        0x20028293,  # addi t0,t0,0x200
        0x00028067,  # jalr x0,0(t0)
    ]
    words[64] = _encode_jal_x0((96 - 64) * 4)
    for index in range(1, 32):
        words[64 + index] = _encode_jal_x0((100 - (64 + index)) * 4)
    words[96:101] = [
        0x341022F3,  # csrr t0,mepc
        0x00428293,  # addi t0,t0,4
        0x34129073,  # csrw mepc,t0
        0x30200073,  # mret
        0x30200073,  # interrupt handler: mret
    ]
    return words


@dataclass(frozen=True)
class BuiltImage:
    image: bytes
    words: tuple[int, ...]
    testcase_words: tuple[int, ...]
    controls: dict[str, int]

    @property
    def image_bytes(self) -> int:
        return len(self.image)

    @property
    def image_crc32(self) -> int:
        return zlib.crc32(self.image) & 0xFFFFFFFF

    @property
    def image_sha256(self) -> str:
        return hashlib.sha256(self.image).hexdigest()


def build_image(testcase_words: Sequence[int], controls: Mapping[str, Any] | None = None) -> BuiltImage:
    """Assemble prefix + testcase + 3 terminators, padded to a 32-byte line."""
    normalized = tuple(int(v) for v in testcase_words)
    for idx, val in enumerate(normalized):
        if not 0 <= val <= 0xFFFFFFFF:
            raise ProtocolError(f"testcase word {idx} out of uint32 range: {val}")
    parsed_controls = normalize_controls(controls)
    all_words = tuple(direct_prefix()) + normalized + (TERMINATOR, TERMINATOR, TERMINATOR)
    raw = b"".join(struct.pack("<I", w) for w in all_words)
    padded_len = ((len(raw) + LINE_BYTES - 1) // LINE_BYTES) * LINE_BYTES
    if padded_len > MAX_IMAGE_BYTES:
        raise ProtocolError(f"image is {padded_len} bytes; max is {MAX_IMAGE_BYTES} bytes")
    padded = raw + bytes(padded_len - len(raw))
    return BuiltImage(padded, all_words, normalized, parsed_controls)


def parse_hex_words(path: str | Path) -> list[int]:
    words: list[int] = []
    for line_no, raw_line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        clean = raw_line.split("#", 1)[0].split("//", 1)[0].strip()
        if not clean:
            continue
        for token in clean.split():
            if token.startswith("@"):
                continue
            val = int(token, 16)
            if not 0 <= val <= 0xFFFFFFFF:
                raise ProtocolError(f"{path}:{line_no}: word out of range: {token}")
            words.append(val)
    return words


def parse_ctrl(path: str | Path | None) -> dict[str, int]:
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    raw: dict[str, Any] = {}
    for line_no, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        clean = raw_line.split("#", 1)[0].strip()
        if not clean:
            continue
        if "=" in clean:
            k, v = clean.split("=", 1)
        else:
            parts = clean.split()
            if len(parts) != 2:
                raise ProtocolError(f"{p}:{line_no}: malformed ctrl line {raw_line!r}")
            k, v = parts
        key = k.strip()
        if key in raw:
            raise ControlABIError("duplicate_control", f"duplicate control {key!r} in {p}", field=key)
        raw[key] = _parse_int(v, field=f"{p}:{line_no}:{key}")
    return normalize_controls(raw)


def build_image_from_files(hex_path: str | Path, ctrl_path: str | Path | None = None) -> BuiltImage:
    return build_image(parse_hex_words(hex_path), parse_ctrl(ctrl_path))


@dataclass(frozen=True)
class MvpResponse:
    version: int
    magic: int
    status: int
    covsum: int
    cycles: int
    error: int
    observation: tuple[int, ...]
    point_bitmap: bytes = b""

    @property
    def status_name(self) -> str:
        return {
            1: "done_by_terminator",
            2: "done_by_program_end",
            3: "dut_timeout",
        }.get(self.status, "unknown")

    @property
    def bitmap_popcount(self) -> int:
        return sum(b.bit_count() for b in self.point_bitmap)

    @property
    def bitmap_sha256(self) -> str:
        return hashlib.sha256(self.point_bitmap).hexdigest()

    @classmethod
    def from_bytes(cls, raw: bytes, *, allow_invalid_status: bool = False) -> "MvpResponse":
        if len(raw) < RESPONSE_HEADER_BYTES:
            raise ProtocolError(f"response must be >= {RESPONSE_HEADER_BYTES} bytes, got {len(raw)}")
        words = struct.unpack("<24I", raw[:RESPONSE_HEADER_BYTES])
        version = int(words[0])
        bitmap = b""
        if version == RESPONSE_BITMAP_VERSION:
            if len(raw) < RESPONSE_V2_BYTES:
                raise ProtocolError(f"response v2 must be >= {RESPONSE_V2_BYTES} bytes, got {len(raw)}")
            bitmap = bytes(raw[RESPONSE_HEADER_BYTES : RESPONSE_HEADER_BYTES + RESPONSE_BITMAP_BYTES])
        resp = cls(
            version=version,
            magic=int(words[1]),
            status=int(words[2]),
            covsum=int(words[3]),
            cycles=int(words[4]),
            error=int(words[5]),
            observation=tuple(int(w) for w in words[8:24]),
            point_bitmap=bitmap,
        )
        if resp.version not in {RESPONSE_VERSION, RESPONSE_BITMAP_VERSION}:
            raise ProtocolError(f"unsupported response version: {resp.version}")
        if resp.magic != RESPONSE_MAGIC:
            raise ProtocolError(f"response magic mismatch: 0x{resp.magic:08x}")
        if resp.status not in {1, 2, 3} and not allow_invalid_status:
            raise ProtocolError(f"unsupported response status: {resp.status}")
        return resp

    def to_bytes(self) -> bytes:
        obs = tuple(self.observation[:16]) + (0,) * max(0, 16 - len(self.observation))
        header = struct.pack(
            "<24I",
            self.version,
            self.magic,
            self.status,
            self.covsum,
            self.cycles,
            self.error,
            0,
            0,
            *obs[:16],
        )
        if self.version == RESPONSE_BITMAP_VERSION:
            bm = bytes(self.point_bitmap[:RESPONSE_BITMAP_BYTES])
            bm += bytes(RESPONSE_BITMAP_PADDED_BYTES - len(bm))
            return header + bm
        return header
