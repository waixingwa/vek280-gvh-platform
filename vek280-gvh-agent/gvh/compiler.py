"""Pure standard RISC-V assembly (``.S``) compiler toolchain for VEK280 Ibex-PCOV.

Compiles standard GNU RISC-V assembly directly into a 32-bit machine-code word
sequence ready for ``Vek280Runner.run_program()`` (which prepends the 128-word
boot/trap ``direct_prefix`` at ``0x000..0x1ff`` and appends 3 ``TERMINATOR``
words). C compilation is intentionally omitted by design.

Two backends implement the same :class:`RiscvAsmCompiler` protocol:
1. :class:`GccRiscvAsmCompiler` — invokes real ``riscv-none-elf-gcc`` +
   ``riscv-none-elf-objcopy`` (used on ``g10`` / Linux hosts with xPack GCC).
2. :class:`SimulatedAsmCompiler` — lightweight pure-Python RV32I + ``.word`` +
   macro assembler used ONLY for offline unit/E2E testing on hosts without GCC.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Protocol, Sequence

from .types import CompileResult


# Hardware image constants mirrored from avp_ibex_pcov_mvp.sv / host/protocol.py
ENTRY_ADDRESS = 0x00000200
MAX_IMAGE_BYTES = 8192
PREFIX_BYTES = 0x200
TERMINATOR_BYTES = 12  # 3 * 4-byte TERMINATOR words
LINE_BYTES = 32
MAX_TESTCASE_BYTES = MAX_IMAGE_BYTES - PREFIX_BYTES - TERMINATOR_BYTES  # 7668
MAX_TESTCASE_WORDS = MAX_TESTCASE_BYTES // 4  # 1917
C_NOP_HALFWORD = 0x0001  # 16-bit RVC c.nop used to pad odd halfword tails

SCRATCH_BASE = 0x00080000
OBSERVATION_BASE = 0x000800C0
OBSERVATION_MAGIC = 0x50434F56  # ASCII "PCOV"

DEFAULT_MARCH = "rv32imc_zicsr_zifencei_zba_zbb_zbc_zbs"
DEFAULT_MABI = "ilp32"

LINKER_SCRIPT_TEMPLATE = """\
OUTPUT_ARCH(riscv)
ENTRY(_start)
SECTIONS {
  . = 0x00000200;
  .text : {
    *(.text.entry)
    *(.text*)
    *(.rodata*)
    *(.srodata*)
    *(.data*)
    *(.sdata*)
  }
  /DISCARD/ : {
    *(.comment)
    *(.riscv.attributes)
    *(.eh_frame*)
    *(.note*)
  }
}
"""

# Minimal assembly prologue prepended to every stimulus .S file.
# Uses x31 (t6) / x30 (t5) as scratch inside OBS_PUT / OBS_MAGIC so a0..a7,
# s0..s11, and t0..t4 remain untouched.
ASM_PREAMBLE = """\
# Auto-generated VEK280 Ibex-PCOV assembly prologue
.equ SCRATCH_BASE,      0x00080000
.equ OBS_BASE,          0x000800C0
.equ OBS_MAGIC_VAL,     0x50434F56

.macro OBS_PUT reg, slot
    li   t6, (OBS_BASE + (\\slot) * 4)
    sw   \\reg, 0(t6)
.endm

.macro OBS_MAGIC
    li   t5, OBS_MAGIC_VAL
    li   t6, OBS_BASE
    sw   t5, 0(t6)
.endm

.macro WAIT_NOPS count=16
    .rept \\count
    nop
    .endr
.endm

.section .text.entry, "ax", @progbits
.globl _start
.align 2
_start:
"""

ASM_PREAMBLE_LINE_COUNT = len(ASM_PREAMBLE.splitlines())


_DUP_GLOBL_START_RE = re.compile(r"^[ \t]*\.glob(?:a)?l[ \t]+_start[ \t]*(?:[#;].*)?$")
_DUP_START_LABEL_RE = re.compile(r"^([ \t]*)_start[ \t]*:(.*)$")


def wrap_assembly_source(user_asm: str) -> str:
    """Wrap user/LLM-generated RISC-V assembly with the minimal VEK280 prologue.

    Strips redundant ``.global _start`` / ``_start:`` re-definitions that LLMs
    often emit even though ``ASM_PREAMBLE`` already opens ``_start:``.
    """
    cleaned_lines: list[str] = []
    for line in user_asm.replace("\r\n", "\n").replace("\r", "\n").strip("\n").splitlines():
        if _DUP_GLOBL_START_RE.match(line):
            cleaned_lines.append(f"# stripped duplicate: {line}")
            continue
        m_lbl = _DUP_START_LABEL_RE.match(line)
        if m_lbl:
            rest = m_lbl.group(2).strip()
            cleaned_lines.append(f"{m_lbl.group(1)}{rest}" if rest else "# stripped duplicate _start:")
            continue
        cleaned_lines.append(line)
    body = "\n".join(cleaned_lines)
    return f"{ASM_PREAMBLE}{body}\n"


def binary_to_rv32_words(raw: bytes) -> tuple[int, ...]:
    """Pack raw little-endian instruction bytes into uint32 words.

    If RVC (16-bit compressed) instructions leave a 2-byte tail, pad with one
    16-bit ``c.nop`` (``0x0001``) before the trailing 32-bit hardware
    ``TERMINATOR`` sequence.
    """
    if not raw:
        return ()
    if len(raw) % 2 != 0:
        raise ValueError(f"assembled binary length {len(raw)} is not 2-byte aligned")
    buf = bytearray(raw)
    if len(buf) % 4 == 2:
        buf.extend(struct.pack("<H", C_NOP_HALFWORD))
    count = len(buf) // 4
    return struct.unpack(f"<{count}I", buf)


def check_program_size(words: Sequence[int]) -> str | None:
    """Verify assembled words fit inside the 8 KiB hardware command BRAM."""
    if len(words) == 0:
        return "assembled program is empty (0 words)"
    raw_len = PREFIX_BYTES + len(words) * 4 + TERMINATOR_BYTES
    padded_len = ((raw_len + LINE_BYTES - 1) // LINE_BYTES) * LINE_BYTES
    if padded_len > MAX_IMAGE_BYTES or len(words) > MAX_TESTCASE_WORDS:
        return (
            f"assembled program is {len(words)} words ({padded_len}B padded image); "
            f"hardware limit is {MAX_TESTCASE_WORDS} words ({MAX_IMAGE_BYTES}B)"
        )
    return None


_GCC_LINE_RE = re.compile(r"stimulus\.S:(\d+):")


def _parse_gcc_error_line(stderr: str) -> int | None:
    match = _GCC_LINE_RE.search(stderr)
    if not match:
        return None
    raw_line = int(match.group(1))
    user_line = raw_line - ASM_PREAMBLE_LINE_COUNT
    return user_line if user_line >= 1 else 1


class RiscvAsmCompiler(Protocol):
    """Protocol implemented by real GCC and offline simulated assemblers."""

    def compile(self, asm_code: str) -> CompileResult: ...


class GccRiscvAsmCompiler:
    """Real GNU RISC-V assembly compiler using ``riscv-none-elf-gcc`` + ``objcopy``."""

    def __init__(
        self,
        *,
        gcc_bin: str = "riscv-none-elf-gcc",
        objcopy_bin: str = "riscv-none-elf-objcopy",
        march: str = DEFAULT_MARCH,
        mabi: str = DEFAULT_MABI,
        timeout_s: float = 20.0,
    ) -> None:
        self.gcc_bin = gcc_bin
        self.objcopy_bin = objcopy_bin
        self.march = march
        self.mabi = mabi
        self.timeout_s = max(1.0, float(timeout_s))

    def is_available(self) -> bool:
        return bool(shutil.which(self.gcc_bin) and shutil.which(self.objcopy_bin))

    def build_gcc_command(self, src_path: Path, ld_path: Path, elf_path: Path) -> tuple[str, ...]:
        return (
            self.gcc_bin,
            f"-march={self.march}",
            f"-mabi={self.mabi}",
            "-nostdlib",
            "-nostartfiles",
            "-ffreestanding",
            "-Wl,--build-id=none",
            f"-Wl,-T,{ld_path}",
            str(src_path),
            "-o",
            str(elf_path),
        )

    def build_objcopy_command(self, elf_path: Path, bin_path: Path) -> tuple[str, ...]:
        return (
            self.objcopy_bin,
            "-O",
            "binary",
            str(elf_path),
            str(bin_path),
        )

    def compile(self, asm_code: str) -> CompileResult:
        if not asm_code or not asm_code.strip():
            return CompileResult(
                ok=False,
                error_kind="empty_assembly",
                error_message="assembly source is empty",
                backend="gcc",
            )
        # Guard against C source accidentally emitted instead of RISC-V assembly
        if _looks_like_c_code(asm_code):
            return CompileResult(
                ok=False,
                error_kind="non_assembly_source",
                error_message="source appears to be C code rather than standard RISC-V assembly (.S)",
                error_line=1,
                backend="gcc",
            )

        wrapped = wrap_assembly_source(asm_code)
        with tempfile.TemporaryDirectory(prefix="gvh_asm_") as tmp:
            tmp_dir = Path(tmp)
            src_path = tmp_dir / "stimulus.S"
            ld_path = tmp_dir / "link.ld"
            elf_path = tmp_dir / "stimulus.elf"
            bin_path = tmp_dir / "stimulus.bin"
            src_path.write_text(wrapped, encoding="utf-8", newline="\n")
            ld_path.write_text(LINKER_SCRIPT_TEMPLATE, encoding="utf-8", newline="\n")

            gcc_cmd = self.build_gcc_command(src_path, ld_path, elf_path)
            try:
                proc = subprocess.run(
                    gcc_cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    check=False,
                )
            except FileNotFoundError:
                return CompileResult(
                    ok=False,
                    error_kind="toolchain_missing",
                    error_message=f"RISC-V compiler not found: {self.gcc_bin}",
                    backend="gcc",
                    command=gcc_cmd,
                )
            except subprocess.TimeoutExpired:
                return CompileResult(
                    ok=False,
                    error_kind="compile_timeout",
                    error_message=f"GCC timed out after {self.timeout_s:g}s",
                    backend="gcc",
                    command=gcc_cmd,
                )

            if proc.returncode != 0:
                stderr = (proc.stderr or proc.stdout or "").strip()
                return CompileResult(
                    ok=False,
                    error_kind="asm_syntax_error",
                    error_message=stderr[:600] or f"gcc exited with code {proc.returncode}",
                    error_line=_parse_gcc_error_line(stderr),
                    backend="gcc",
                    command=gcc_cmd,
                    raw_stderr=stderr,
                )

            obj_cmd = self.build_objcopy_command(elf_path, bin_path)
            try:
                obj_proc = subprocess.run(
                    obj_cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    check=False,
                )
            except FileNotFoundError:
                return CompileResult(
                    ok=False,
                    error_kind="toolchain_missing",
                    error_message=f"RISC-V objcopy not found: {self.objcopy_bin}",
                    backend="gcc",
                    command=obj_cmd,
                )
            if obj_proc.returncode != 0:
                stderr = (obj_proc.stderr or obj_proc.stdout or "").strip()
                return CompileResult(
                    ok=False,
                    error_kind="objcopy_error",
                    error_message=stderr[:600] or f"objcopy exited with code {obj_proc.returncode}",
                    backend="gcc",
                    command=obj_cmd,
                    raw_stderr=stderr,
                )

            raw = bin_path.read_bytes()
            try:
                words = binary_to_rv32_words(raw)
            except ValueError as exc:
                return CompileResult(
                    ok=False,
                    error_kind="alignment_error",
                    error_message=str(exc),
                    backend="gcc",
                    command=gcc_cmd,
                )
            size_err = check_program_size(words)
            if size_err:
                return CompileResult(
                    ok=False,
                    error_kind="image_too_large",
                    error_message=size_err,
                    backend="gcc",
                    command=gcc_cmd,
                )
            return CompileResult(
                ok=True,
                words=words,
                backend="gcc",
                command=gcc_cmd,
            )


def _looks_like_c_code(src: str) -> bool:
    for raw_line in src.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            if re.match(r"#\s*include\s*[<\"].+[>\"]", line):
                return True
            continue
        if re.match(r"^(?:int|void|uint32_t|static|unsigned|struct)\s+[A-Za-z_]\w*\s*\(", line):
            return True
    return False


# ---------------------------------------------------------------------------
# Lightweight offline RV32I+CSR+Macro assembler for Windows/no-GCC unit tests
# ---------------------------------------------------------------------------

_REG_MAP: dict[str, int] = {
    **{f"x{i}": i for i in range(32)},
    "zero": 0, "ra": 1, "sp": 2, "gp": 3, "tp": 4,
    "t0": 5, "t1": 6, "t2": 7,
    "s0": 8, "fp": 8, "s1": 9,
    "a0": 10, "a1": 11, "a2": 12, "a3": 13, "a4": 14, "a5": 15, "a6": 16, "a7": 17,
    "s2": 18, "s3": 19, "s4": 20, "s5": 21, "s6": 22, "s7": 23, "s8": 24, "s9": 25, "s10": 26, "s11": 27,
    "t3": 28, "t4": 29, "t5": 30, "t6": 31,
}

_CSR_MAP: dict[str, int] = {
    "mstatus": 0x300, "misa": 0x301, "mie": 0x304, "mtvec": 0x305,
    "mcounteren": 0x306, "mstatush": 0x310, "mcountinhibit": 0x320,
    "mhpmevent3": 0x323, "mscratch": 0x340, "mepc": 0x341, "mcause": 0x342,
    "mtval": 0x343, "mip": 0x344, "mcycle": 0xB00, "minstret": 0xB02,
    "mhpmcounter3": 0xB03, "mvendorid": 0xF11, "marchid": 0xF12,
    "mimpid": 0xF13, "mhartid": 0xF14, "mconfigptr": 0xF15,
}

_R_OPS: dict[str, tuple[int, int]] = {
    "add": (0x00, 0x0), "sub": (0x20, 0x0), "sll": (0x00, 0x1),
    "slt": (0x00, 0x2), "sltu": (0x00, 0x3), "xor": (0x00, 0x4),
    "srl": (0x00, 0x5), "sra": (0x20, 0x5), "or": (0x00, 0x6), "and": (0x00, 0x7),
    # RV32M
    "mul": (0x01, 0x0), "mulh": (0x01, 0x1), "mulhsu": (0x01, 0x2), "mulhu": (0x01, 0x3),
    "div": (0x01, 0x4), "divu": (0x01, 0x5), "rem": (0x01, 0x6), "remu": (0x01, 0x7),
    # RV32B (Zbb/Zba subset)
    "sh1add": (0x10, 0x2), "sh2add": (0x10, 0x4), "sh3add": (0x10, 0x6),
    "andn": (0x20, 0x7), "orn": (0x20, 0x6), "xnor": (0x20, 0x4),
    "min": (0x05, 0x4), "minu": (0x05, 0x5), "max": (0x05, 0x6), "maxu": (0x05, 0x7),
    "rol": (0x30, 0x1), "ror": (0x30, 0x5),
}

_I_OPS: dict[str, int] = {
    "addi": 0x0, "slti": 0x2, "sltiu": 0x3, "xori": 0x4, "ori": 0x6, "andi": 0x7,
}

_SHIFT_I_OPS: dict[str, tuple[int, int]] = {
    "slli": (0x00, 0x1), "srli": (0x00, 0x5), "srai": (0x20, 0x5),
}

_LOAD_OPS: dict[str, int] = {"lb": 0x0, "lh": 0x1, "lw": 0x2, "lbu": 0x4, "lhu": 0x5}
_STORE_OPS: dict[str, int] = {"sb": 0x0, "sh": 0x1, "sw": 0x2}
_BRANCH_OPS: dict[str, int] = {"beq": 0x0, "bne": 0x1, "blt": 0x4, "bge": 0x5, "bltu": 0x6, "bgeu": 0x7}
_CSR_OPS: dict[str, int] = {"csrrw": 0x1, "csrrs": 0x2, "csrrc": 0x3, "csrrwi": 0x5, "csrrsi": 0x6, "csrrci": 0x7}


def _reg(tok: str) -> int:
    key = tok.strip().lower()
    if key not in _REG_MAP:
        raise ValueError(f"unknown register {tok!r}")
    return _REG_MAP[key]


def _imm(tok: str) -> int:
    t = tok.strip()
    if t == "OBS_BASE":
        return OBSERVATION_BASE
    if t == "SCRATCH_BASE":
        return SCRATCH_BASE
    if t == "OBS_MAGIC_VAL":
        return OBSERVATION_MAGIC
    return int(t, 0)


def _csr(tok: str) -> int:
    key = tok.strip().lower()
    if key in _CSR_MAP:
        return _CSR_MAP[key]
    val = int(key, 0)
    if not 0 <= val <= 0xFFF:
        raise ValueError(f"CSR address out of range: {tok!r}")
    return val


def _enc_r(funct7: int, rs2: int, rs1: int, funct3: int, rd: int, opcode: int = 0x33) -> int:
    return ((funct7 & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 7) << 12) | ((rd & 0x1F) << 7) | opcode


def _enc_i(imm: int, rs1: int, funct3: int, rd: int, opcode: int = 0x13) -> int:
    return ((imm & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 7) << 12) | ((rd & 0x1F) << 7) | opcode


def _enc_s(imm: int, rs2: int, rs1: int, funct3: int, opcode: int = 0x23) -> int:
    u = imm & 0xFFF
    return (((u >> 5) & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 7) << 12) | ((u & 0x1F) << 7) | opcode


def _enc_u(imm20: int, rd: int, opcode: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | ((rd & 0x1F) << 7) | opcode


def _enc_b(offset: int, rs2: int, rs1: int, funct3: int) -> int:
    u = offset & 0x1FFF
    return (
        (((u >> 12) & 1) << 31)
        | (((u >> 5) & 0x3F) << 25)
        | ((rs2 & 0x1F) << 20)
        | ((rs1 & 0x1F) << 15)
        | ((funct3 & 7) << 12)
        | (((u >> 1) & 0xF) << 8)
        | (((u >> 11) & 1) << 7)
        | 0x63
    )


def _enc_j(offset: int, rd: int) -> int:
    u = offset & 0x1FFFFF
    return (
        (((u >> 20) & 1) << 31)
        | (((u >> 1) & 0x3FF) << 21)
        | (((u >> 11) & 1) << 20)
        | (((u >> 12) & 0xFF) << 12)
        | ((rd & 0x1F) << 7)
        | 0x6F
    )


def _enc_li(rd: int, value: int) -> list[int]:
    val32 = value & 0xFFFFFFFF
    signed = val32 - 0x100000000 if val32 & 0x80000000 else val32
    if -2048 <= signed <= 2047:
        return [_enc_i(signed, 0, 0, rd)]
    lo = signed & 0xFFF
    if lo >= 0x800:
        lo -= 0x1000
    hi = ((signed - lo) >> 12) & 0xFFFFF
    out = [_enc_u(hi, rd, 0x37)]
    if lo != 0:
        out.append(_enc_i(lo, rd, 0, rd))
    return out


_MEM_OP_RE = re.compile(r"^\s*([^\(\s]+)\s*\(\s*([^\)\s]+)\s*\)\s*$")


def _parse_mem_operand(tok: str) -> tuple[int, int]:
    m = _MEM_OP_RE.match(tok)
    if not m:
        raise ValueError(f"malformed memory operand {tok!r}")
    return _imm(m.group(1)), _reg(m.group(2))


class SimulatedAsmCompiler:
    """Pure-Python RV32I/M/B/Zicsr + VEK280 macro assembler for offline tests.

    Emits authentic RV32 machine words (including real ``OBS_MAGIC`` and
    ``OBS_PUT`` encodings) so stimuli can run directly against ``FakeAvpHardware``
    or the offline 1168-point simulator without needing ``riscv-none-elf-gcc``.
    """

    def compile(self, asm_code: str) -> CompileResult:
        if not asm_code or not asm_code.strip():
            return CompileResult(
                ok=False,
                error_kind="empty_assembly",
                error_message="assembly source is empty",
                backend="simulated",
            )
        if _looks_like_c_code(asm_code):
            return CompileResult(
                ok=False,
                error_kind="non_assembly_source",
                error_message="source appears to be C code rather than standard RISC-V assembly (.S)",
                error_line=1,
                backend="simulated",
            )

        # Pass 1: strip comments, expand macros & .rept, collect labels and instruction items
        items: list[tuple[int, str, list[str]]] = []  # (line_no, mnemonic, operands)
        labels: dict[str, int] = {}
        pc = 0
        raw_lines = asm_code.replace("\r\n", "\n").splitlines()
        idx = 0
        try:
            while idx < len(raw_lines):
                line_no = idx + 1
                line = raw_lines[idx]
                idx += 1
                # Strip # and // comments
                for marker in ("//", "#"):
                    if marker in line:
                        line = line.split(marker, 1)[0]
                line = line.strip()
                if not line:
                    continue

                # Handle labels on the line
                while ":" in line:
                    lbl, rest = line.split(":", 1)
                    lbl = lbl.strip()
                    if not re.fullmatch(r"[A-Za-z_.\d][A-Za-z0-9_.$]*", lbl):
                        raise ValueError(f"invalid label {lbl!r}")
                    labels[lbl] = pc
                    line = rest.strip()
                if not line:
                    continue

                parts = line.split(None, 1)
                op = parts[0].lower()
                arg_str = parts[1].strip() if len(parts) > 1 else ""
                args = [a.strip() for a in arg_str.split(",") if a.strip()] if arg_str else []

                if op in {".text", ".section", ".globl", ".global", ".align", ".balign", ".option"}:
                    continue
                if op == ".rept":
                    count = _imm(args[0]) if args else 0
                    body: list[str] = []
                    while idx < len(raw_lines):
                        inner = raw_lines[idx].split("#", 1)[0].split("//", 1)[0].strip()
                        idx += 1
                        if inner.lower() == ".endr":
                            break
                        if inner:
                            body.append(inner)
                    for _ in range(count):
                        for b in body:
                            bp = b.split(None, 1)
                            bop = bp[0].lower()
                            bargs = [a.strip() for a in bp[1].split(",") if a.strip()] if len(bp) > 1 else []
                            items.append((line_no, bop, bargs))
                            pc += self._estimate_bytes(bop, bargs)
                    continue

                if op == "obs_magic":
                    expanded = [
                        ("li", ["t5", f"0x{OBSERVATION_MAGIC:08x}"]),
                        ("li", ["t6", f"0x{OBSERVATION_BASE:08x}"]),
                        ("sw", ["t5", "0(t6)"]),
                    ]
                    for eop, eargs in expanded:
                        items.append((line_no, eop, eargs))
                        pc += self._estimate_bytes(eop, eargs)
                    continue

                if op == "obs_put":
                    if len(args) != 2:
                        raise ValueError("OBS_PUT expects 2 operands: reg, slot")
                    slot = _imm(args[1])
                    if not 0 <= slot < 16:
                        raise ValueError(f"OBS_PUT slot out of range [0, 15]: {slot}")
                    addr = OBSERVATION_BASE + slot * 4
                    expanded = [
                        ("li", ["t6", f"0x{addr:08x}"]),
                        ("sw", [args[0], "0(t6)"]),
                    ]
                    for eop, eargs in expanded:
                        items.append((line_no, eop, eargs))
                        pc += self._estimate_bytes(eop, eargs)
                    continue

                if op == "wait_nops":
                    cnt = _imm(args[0]) if args else 16
                    for _ in range(cnt):
                        items.append((line_no, "nop", []))
                        pc += 4
                    continue

                items.append((line_no, op, args))
                pc += self._estimate_bytes(op, args)

            # Pass 2: encode words
            words: list[int] = []
            cur_pc = 0
            for line_no, op, args in items:
                encoded = self._encode(op, args, cur_pc, labels)
                words.extend(encoded)
                cur_pc += 4 * len(encoded)
        except Exception as exc:
            err_line = line_no if "line_no" in locals() else 1
            return CompileResult(
                ok=False,
                error_kind="asm_syntax_error",
                error_message=f"line {err_line}: {exc}",
                error_line=err_line,
                backend="simulated",
            )

        size_err = check_program_size(words)
        if size_err:
            return CompileResult(
                ok=False,
                error_kind="image_too_large",
                error_message=size_err,
                backend="simulated",
            )
        return CompileResult(ok=True, words=tuple(words), backend="simulated")

    def _estimate_bytes(self, op: str, args: list[str]) -> int:
        if op == "li":
            return 4 * len(_enc_li(_reg(args[0]), _imm(args[1])))
        if op == ".word":
            return 4 * len(args)
        return 4

    def _resolve_target(self, tok: str, cur_pc: int, labels: dict[str, int]) -> int:
        if tok in labels:
            return labels[tok] - cur_pc
        return _imm(tok)

    def _encode(self, op: str, args: list[str], cur_pc: int, labels: dict[str, int]) -> list[int]:
        if op == "nop":
            return [0x00000013]
        if op == "wfi":
            return [0x10500073]
        if op == "ecall":
            return [0x00000073]
        if op == "ebreak":
            return [0x00100073]
        if op == "mret":
            return [0x30200073]
        if op == "fence":
            return [0x0FF0000F]
        if op == "fence.i":
            return [0x0000100F]
        if op == ".word":
            return [_imm(a) & 0xFFFFFFFF for a in args]
        if op == "mv":
            return [_enc_i(0, _reg(args[1]), 0, _reg(args[0]))]
        if op == "not":
            return [_enc_i(-1, _reg(args[1]), 4, _reg(args[0]))]
        if op == "neg":
            return [_enc_r(0x20, _reg(args[1]), 0, 0, _reg(args[0]))]
        if op == "li":
            return _enc_li(_reg(args[0]), _imm(args[1]))
        if op == "lui":
            return [_enc_u(_imm(args[1]), _reg(args[0]), 0x37)]
        if op == "auipc":
            return [_enc_u(_imm(args[1]), _reg(args[0]), 0x17)]
        if op in _R_OPS:
            f7, f3 = _R_OPS[op]
            return [_enc_r(f7, _reg(args[2]), _reg(args[1]), f3, _reg(args[0]))]
        if op in _I_OPS:
            return [_enc_i(_imm(args[2]), _reg(args[1]), _I_OPS[op], _reg(args[0]))]
        if op in _SHIFT_I_OPS:
            f7, f3 = _SHIFT_I_OPS[op]
            shamt = _imm(args[2]) & 0x1F
            return [_enc_i((f7 << 5) | shamt, _reg(args[1]), f3, _reg(args[0]))]
        if op in _LOAD_OPS:
            off, base = _parse_mem_operand(args[1])
            return [_enc_i(off, base, _LOAD_OPS[op], _reg(args[0]), opcode=0x03)]
        if op in _STORE_OPS:
            off, base = _parse_mem_operand(args[1])
            return [_enc_s(off, _reg(args[0]), base, _STORE_OPS[op])]
        if op in _BRANCH_OPS:
            off = self._resolve_target(args[2], cur_pc, labels)
            return [_enc_b(off, _reg(args[1]), _reg(args[0]), _BRANCH_OPS[op])]
        if op == "j":
            return [_enc_j(self._resolve_target(args[0], cur_pc, labels), 0)]
        if op == "jal":
            if len(args) == 1:
                return [_enc_j(self._resolve_target(args[0], cur_pc, labels), 1)]
            return [_enc_j(self._resolve_target(args[1], cur_pc, labels), _reg(args[0]))]
        if op == "jalr":
            if len(args) == 1:
                return [_enc_i(0, _reg(args[0]), 0, 1, opcode=0x67)]
            if len(args) == 2 and "(" in args[1]:
                off, base = _parse_mem_operand(args[1])
                return [_enc_i(off, base, 0, _reg(args[0]), opcode=0x67)]
            return [_enc_i(_imm(args[2]), _reg(args[1]), 0, _reg(args[0]), opcode=0x67)]
        if op in _CSR_OPS:
            f3 = _CSR_OPS[op]
            src = (_imm(args[2]) & 0x1F) if op.endswith("i") else _reg(args[2])
            return [_enc_i(_csr(args[1]), src, f3, _reg(args[0]), opcode=0x73)]
        # Standard CSR pseudo-instructions
        if op == "csrr":
            return [_enc_i(_csr(args[1]), 0, 0x2, _reg(args[0]), opcode=0x73)]
        if op == "csrw":
            return [_enc_i(_csr(args[0]), _reg(args[1]), 0x1, 0, opcode=0x73)]
        if op == "csrs":
            return [_enc_i(_csr(args[0]), _reg(args[1]), 0x2, 0, opcode=0x73)]
        if op == "csrc":
            return [_enc_i(_csr(args[0]), _reg(args[1]), 0x3, 0, opcode=0x73)]
        if op == "csrwi":
            return [_enc_i(_csr(args[0]), _imm(args[1]) & 0x1F, 0x5, 0, opcode=0x73)]
        if op == "csrsi":
            return [_enc_i(_csr(args[0]), _imm(args[1]) & 0x1F, 0x6, 0, opcode=0x73)]
        if op == "csrci":
            return [_enc_i(_csr(args[0]), _imm(args[1]) & 0x1F, 0x7, 0, opcode=0x73)]
        raise ValueError(f"unsupported or invalid RISC-V instruction: {op!r}")
