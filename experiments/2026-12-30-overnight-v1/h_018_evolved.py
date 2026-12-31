"""Living VEK280 RISC-V assembly verification harness (seed h_0)."""

from __future__ import annotations

import json
import re
from typing import Any

from gvh.types import CoverageFrontier, Stimulus

SYSTEM_PROMPT = (
    "You are a RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr + Zifencei) hardware verification "
    "engineer targeting an Ibex core on AMD Versal VEK280. "
    "Emit ONLY a JSON object with keys: tag (str), controls (dict of int), "
    "and asm (standard RISC-V assembly string, NOT C code). "
    "Hardware ABI rules: (1) Always include `OBS_MAGIC` near the start of asm; `OBS_PUT reg, slot` MUST use slot>=1 (slot 0 is OBS_MAGIC). "
    "(2) Do NOT redefine `_start:` or `.global _start`. "
    "(3) Program terminates by falling through to hardware-appended TERMINATOR at the end: NEVER write infinite loops (`j .`, `end: j end`) "
    "and NEVER put `.section .data`/`.word` after executable code (use `SCRATCH_BASE` = 0x00080000 for loads/stores). "
    "(4) In `controls`, ONLY use keys from `allowed_controls` (or empty `{}`); never enable debug_req_enable. "
    "(5) Keep asm concise (30-120 lines) and escape newlines as `\\n` inside the JSON string so the JSON is always valid and complete. "
    "(6) TRAP SAFETY: if you install mtvec (0x305) and execute an illegal instruction, the handler MUST advance mepc (0x341) by 4 "
    "and `mret`; ALWAYS restore mtvec to 0 before falling through. Never leave mtvec pointing at a handler that does not mret. "
    "(7) CSR SAFETY: NEVER write to read-only CSRs (0x103 is a read-only CSR and writing it raises csr_error -> timeout). "
    "Only write to writable CSRs (0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x7c0, 0x7c1). "
    "(8) NEVER install mtvec pointing at a label that is not a real handler in your asm; if you do not define a handler, do not write 0x305. "
    "(9) NEVER write mstatus MPRV/MPP bits that change privilege mode while executing; keep mstatus writes to MIE/MPIE only."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    """Extract JSON {tag, controls, asm} from an LLM reply into a pure-assembly Stimulus.

    Root-cause repair for compile_error "could not extract asm from LLM reply":
    the LLM sometimes emits bare assembly (no JSON wrapper) or a truncated JSON
    object. We try strict JSON, then a tolerant repair pass, then a regex
    salvage, and finally fall back to treating the whole reply as raw assembly
    so exploration never starves.
    """
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S)
    blob = fence.group(1) if fence else cleaned
    start = blob.find("{")
    end = blob.rfind("}")
    if start != -1 and end != -1 and end > start:
        blob = blob[start : end + 1]

    data: dict[str, Any] | None = None
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        try:
            data = json.loads(blob, strict=False)
        except json.JSONDecodeError:
            data = None

    if data is None:
        repaired = blob.replace("\r\n", "\n").replace("\r", "\n")
        repaired = repaired.replace("\n", "\\n").replace("\t", "\\t")
        repaired = re.sub(r'(?<!\\)"(?=[^,:{}\[\]\s])', '\\"', repaired)
        try:
            data = json.loads(repaired, strict=False)
        except json.JSONDecodeError:
            data = None

    if data is None:
        tag_m = re.search(r'"tag"\s*:\s*"([^"]+)"', blob)
        ctrl_m = re.search(r'"controls"\s*:\s*(\{[^}]*\})', blob, flags=re.S)
        asm_m = re.search(r'"asm"\s*:\s*"(.*)', blob, flags=re.S)
        if asm_m:
            raw_asm = asm_m.group(1)
            raw_asm = re.sub(r'"\s*\}?\s*$', "", raw_asm)
            raw_asm = raw_asm.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
            ctrl_obj: dict[str, Any] = {}
            if ctrl_m:
                try:
                    ctrl_obj = json.loads(ctrl_m.group(1))
                except Exception:
                    ctrl_obj = {}
            data = {
                "tag": tag_m.group(1) if tag_m else "llm_asm_salvaged",
                "controls": ctrl_obj,
                "asm": raw_asm,
            }
        else:
            # Final fallback: treat the whole reply as raw assembly.
            raw_asm = cleaned
            raw_asm = re.sub(r"^```(?:asm|s|assembly)?\s*", "", raw_asm)
            raw_asm = re.sub(r"\s*```$", "", raw_asm)
            if not raw_asm.strip():
                raise ValueError("parse_llm_stimulus: could not extract asm from LLM reply")
            data = {
                "tag": tag_m.group(1) if tag_m else "llm_asm_raw",
                "controls": {},
                "asm": raw_asm,
            }

    raw_ctrl = data.get("controls") or {}
    controls: dict[str, int] = {}
    if isinstance(raw_ctrl, dict):
        for k, v in raw_ctrl.items():
            try:
                controls[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
    asm_code = str(data.get("asm") or "")
    tag = str(data.get("tag") or "llm_asm")
    return Stimulus(
        asm_code=asm_code,
        controls=controls,
        tag=tag,
        generator_name="llm_propose_asm",
        target_bits=target_bits,
        target_module=target_module,
        used_llm=True,
    )


def llm_propose_asm(frontier: CoverageFrontier, history: list[dict[str, Any]], llm: Any) -> Stimulus:
    """Strategy-free single-call LLM RISC-V assembly proposer."""
    focus = frontier.focus_points[0] if frontier.focus_points else None
    target_mod = focus.module_name if focus else ""
    target_bits = tuple(p.bit_index for p in frontier.focus_points[:4])
    user_payload = {
        "frontier": frontier.to_prompt_summary(max_modules=5, max_points=6),
        "recent_outcomes": history[-5:],
        "constraints": {
            "language": "standard RISC-V assembly (.S) only, NO C",
            "entry_address": "0x200 (_start: already provided by prologue; do NOT emit _start:)",
            "macros": ["OBS_MAGIC (writes slot 0)", "OBS_PUT reg, slot (slot 1..15 ONLY; never slot 0)", "WAIT_NOPS count"],
            "memory_and_termination": "Use SCRATCH_BASE (0x00080000..0x000800BF) for load/store data. Fall through cleanly at end (hardware appends TERMINATOR). NEVER write infinite loops (j end) and NEVER append .section .data after code.",
            "rv32_isa_facts": "Strict RV32 only (NO RV64 *.uw ops like add.uw/slli.uw). For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use x8..x15 (s0-s1, a0-a5). Use numeric addresses (e.g. 0x7c0) for Ibex-custom CSRs.",
            "trap_safety": "If you install mtvec (0x305) and execute an illegal instruction, the handler MUST advance mepc (0x341) by 4 and `mret`; ALWAYS restore mtvec to 0 before falling through. Never leave mtvec pointing at a handler that does not mret. NEVER write 0x305 unless you define a real handler label in the same asm.",
            "csr_safety": "NEVER write to read-only CSRs (e.g. 0x103 raises csr_error -> dut_timeout). Only write to writable CSRs: 0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x7c0, 0x7c1. NEVER write mstatus MPRV/MPP bits (0x00020000/0x00001800) while executing; keep mstatus writes to MIE/MPIE only (0x00000008/0x00000080).",
            "allowed_controls": frontier.control_schema_hints,
            "forbidden_controls": ["debug_req_enable"],
            "control_rules": "Only use keys from allowed_controls (or {}); event_trigger_count must be 0 unless event_trigger_mode == 3.",
        },
    }
    resp = llm.chat(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        role="stimulus",
    )
    return parse_llm_stimulus(resp.content, target_module=target_mod, target_bits=target_bits)


def gen_alu_bitmanip_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep RV32I ALU + Zba/Zbb/Zbc/Zbs bitmanip ops."""
    out: list[Stimulus] = []
    groups = [
        (
            "alu_rtype_sweep",
            [
                "li x5, 0x12345678",
                "li x6, 0x9abcdef0",
                "add x7, x5, x6",
                "OBS_PUT x7, 1",
                "sub x8, x5, x6",
                "OBS_PUT x8, 2",
                "sll x9, x5, x6",
                "OBS_PUT x9, 3",
                "slt x10, x5, x6",
                "OBS_PUT x10, 4",
                "sltu x11, x5, x6",
                "OBS_PUT x11, 5",
                "xor x12, x5, x6",
                "OBS_PUT x12, 6",
                "srl x13, x5, x6",
                "OBS_PUT x13, 7",
                "sra x14, x5, x6",
                "OBS_PUT x14, 8",
                "or x15, x5, x6",
                "OBS_PUT x15, 9",
                "and x7, x5, x6",
                "OBS_PUT x7, 10",
            ],
        ),
        (
            "alu_itype_sweep",
            [
                "li x5, 0x80000001",
                "addi x6, x5, -1",
                "OBS_PUT x6, 1",
                "slti x7, x5, 0",
                "OBS_PUT x7, 2",
                "sltiu x8, x5, 1",
                "OBS_PUT x8, 3",
                "xori x9, x5, 0x555",
                "OBS_PUT x9, 4",
                "ori x10, x5, 0x0f0",
                "OBS_PUT x10, 5",
                "andi x11, x5, 0x0ff",
                "OBS_PUT x11, 6",
                "slli x12, x5, 7",
                "OBS_PUT x12, 7",
                "srli x13, x5, 7",
                "OBS_PUT x13, 8",
                "srai x14, x5, 7",
                "OBS_PUT x14, 9",
            ],
        ),
        (
            "bitmanip_zba_zbb_sweep",
            [
                "li x5, 0x12345678",
                "li x6, 0x9abcdef0",
                "sh1add x7, x5, x6",
                "OBS_PUT x7, 1",
                "sh2add x8, x5, x6",
                "OBS_PUT x8, 2",
                "sh3add x9, x5, x6",
                "OBS_PUT x9, 3",
                "andn x10, x5, x6",
                "OBS_PUT x10, 4",
                "orn x11, x5, x6",
                "OBS_PUT x11, 5",
                "xnor x12, x5, x6",
                "OBS_PUT x12, 6",
                "clz x13, x5",
                "OBS_PUT x13, 7",
                "ctz x14, x5",
                "OBS_PUT x14, 8",
                "cpop x15, x5",
                "OBS_PUT x15, 9",
                "min x7, x5, x6",
                "OBS_PUT x7, 10",
                "max x8, x5, x6",
                "OBS_PUT x8, 11",
                "minu x9, x5, x6",
                "OBS_PUT x9, 12",
                "maxu x10, x5, x6",
                "OBS_PUT x10, 13",
                "rol x11, x5, x6",
                "OBS_PUT x11, 14",
                "ror x12, x5, x6",
                "OBS_PUT x12, 15",
            ],
        ),
        (
            "bitmanip_zbc_zbs_sweep",
            [
                "li x5, 0x12345678",
                "li x6, 0x9abcdef0",
                "clmul x7, x5, x6",
                "OBS_PUT x7, 1",
                "clmulh x8, x5, x6",
                "OBS_PUT x8, 2",
                "clmulr x9, x5, x6",
                "OBS_PUT x9, 3",
                "bclr x10, x5, x6",
                "OBS_PUT x10, 4",
                "bext x11, x5, x6",
                "OBS_PUT x11, 5",
                "binv x12, x5, x6",
                "OBS_PUT x12, 6",
                "bset x13, x5, x6",
                "OBS_PUT x13, 7",
                "bclri x14, x5, 5",
                "OBS_PUT x14, 8",
                "bexti x15, x5, 5",
                "OBS_PUT x15, 9",
                "binvi x7, x5, 5",
                "OBS_PUT x7, 10",
                "bseti x8, x5, 5",
                "OBS_PUT x8, 11",
            ],
        ),
    ]
    for tag, body in groups:
        asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=tag,
                generator_name="gen_alu_bitmanip_sweep",
                target_bits=(),
                target_module="ibex_alu",
                used_llm=False,
            )
        )
    return out


def gen_lsu_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep load/store widths, offsets, sign extension."""
    body = [
        "li x5, 0x00080000",
        "li x6, 0x12345678",
        "sw x6, 0(x5)",
        "lw x7, 0(x5)",
        "OBS_PUT x7, 1",
        "lb x8, 0(x5)",
        "OBS_PUT x8, 2",
        "lbu x9, 0(x5)",
        "OBS_PUT x9, 3",
        "lh x10, 0(x5)",
        "OBS_PUT x10, 4",
        "lhu x11, 0(x5)",
        "OBS_PUT x11, 5",
        "sb x6, 4(x5)",
        "sh x6, 8(x5)",
        "sw x6, 12(x5)",
        "lw x12, 12(x5)",
        "OBS_PUT x12, 6",
        "li x13, 0x00080040",
        "sw x6, 0(x13)",
        "lw x14, 0(x13)",
        "OBS_PUT x14, 7",
        "li x15, 0x00080080",
        "sw x6, 0(x15)",
        "lw x7, 0(x15)",
        "OBS_PUT x7, 8",
        "lb x8, 1(x5)",
        "OBS_PUT x8, 9",
        "lbu x9, 2(x5)",
        "OBS_PUT x9, 10",
        "lh x10, 2(x5)",
        "OBS_PUT x10, 11",
        "lhu x11, 2(x5)",
        "OBS_PUT x11, 12",
    ]
    asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
    return [
        Stimulus(
            asm_code=asm,
            controls={},
            tag="lsu_width_offset_sweep",
            generator_name="gen_lsu_sweep",
            target_bits=(),
            target_module="ibex_load_store_unit",
            used_llm=False,
        )
    ]


def gen_branch_jump_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep branch/jump/compressed control flow."""
    body = [
        "li x5, 1",
        "li x6, 2",
        "beq x5, x6, 1f",
        "addi x7, x0, 1",
        "OBS_PUT x7, 1",
        "1:",
        "bne x5, x6, 2f",
        "addi x8, x0, 2",
        "OBS_PUT x8, 2",
        "2:",
        "blt x5, x6, 3f",
        "addi x9, x0, 3",
        "OBS_PUT x9, 3",
        "3:",
        "bge x5, x6, 4f",
        "addi x10, x0, 4",
        "OBS_PUT x10, 4",
        "4:",
        "bltu x5, x6, 5f",
        "addi x11, x0, 5",
        "OBS_PUT x11, 5",
        "5:",
        "bgeu x5, x6, 6f",
        "addi x12, x0, 6",
        "OBS_PUT x12, 6",
        "6:",
        "jal x13, 7f",
        "addi x14, x0, 7",
        "OBS_PUT x14, 7",
        "7:",
        "auipc x15, 0",
        "OBS_PUT x15, 8",
    ]
    asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
    return [
        Stimulus(
            asm_code=asm,
            controls={},
            tag="branch_jump_sweep",
            generator_name="gen_branch_jump_sweep",
            target_bits=(),
            target_module="ibex_controller",
            used_llm=False,
        )
    ]


def gen_compressed_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep RVC ops using only x8..x15."""
    body = [
        "li x8, 0x00080000",
        "li x9, 0x12345678",
        "c.sw x9, 0(x8)",
        "c.lw x10, 0(x8)",
        "OBS_PUT x10, 1",
        "c.addi x9, 1",
        "OBS_PUT x9, 2",
        "c.li x11, 5",
        "OBS_PUT x11, 3",
        "c.mv x12, x11",
        "OBS_PUT x12, 4",
        "c.add x12, x11",
        "OBS_PUT x12, 5",
        "c.sub x12, x11",
        "OBS_PUT x12, 6",
        "c.and x12, x11",
        "OBS_PUT x12, 7",
        "c.or x12, x11",
        "OBS_PUT x12, 8",
        "c.xor x12, x11",
        "OBS_PUT x12, 9",
        "c.srli x12, 1",
        "OBS_PUT x12, 10",
        "c.srai x12, 1",
        "OBS_PUT x12, 11",
        "c.andi x12, 0x0f",
        "OBS_PUT x12, 12",
        "c.beqz x11, 1f",
        "c.addi x11, 1",
        "1:",
        "c.bnez x11, 2f",
        "c.addi x11, 1",
        "2:",
        "OBS_PUT x11, 13",
    ]
    asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
    return [
        Stimulus(
            asm_code=asm,
            controls={},
            tag="compressed_rvc_sweep",
            generator_name="gen_compressed_sweep",
            target_bits=(),
            target_module="ibex_compressed_decoder",
            used_llm=False,
        )
    ]


def gen_multdiv_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep M-extension multiply/divide ops."""
    body = [
        "li x5, 0x12345678",
        "li x6, 0x00000007",
        "mul x7, x5, x6",
        "OBS_PUT x7, 1",
        "mulh x8, x5, x6",
        "OBS_PUT x8, 2",
        "mulhsu x9, x5, x6",
        "OBS_PUT x9, 3",
        "mulhu x10, x5, x6",
        "OBS_PUT x10, 4",
        "div x11, x5, x6",
        "OBS_PUT x11, 5",
        "divu x12, x5, x6",
        "OBS_PUT x12, 6",
        "rem x13, x5, x6",
        "OBS_PUT x13, 7",
        "remu x14, x5, x6",
        "OBS_PUT x14, 8",
    ]
    asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
    return [
        Stimulus(
            asm_code=asm,
            controls={},
            tag="multdiv_sweep",
            generator_name="gen_multdiv_sweep",
            target_bits=(),
            target_module="ibex_multdiv_fast",
            used_llm=False,
        )
    ]


def gen_csr_readonly_probe() -> list[Stimulus]:
    """Zero-LLM generator: read-only CSR read probes (never write 0x103).

    Targets ibex_cs_registers coverage gaps safely: only reads read-only CSRs
    (0x103, 0x301, 0x344, 0x7c2) and writes only writable CSRs. Restores
    mtvec (0x305) to 0 before falling through.
    """
    out: list[Stimulus] = []
    body_ro = [
        "csrr x5, 0x103",
        "OBS_PUT x5, 1",
        "csrr x6, 0x301",
        "OBS_PUT x6, 2",
        "csrr x7, 0x344",
        "OBS_PUT x7, 3",
        "csrr x8, 0x7c2",
        "OBS_PUT x8, 4",
        "csrr x9, 0x300",
        "OBS_PUT x9, 5",
        "csrr x10, 0x304",
        "OBS_PUT x10, 6",
        "csrr x11, 0x340",
        "OBS_PUT x11, 7",
        "csrr x12, 0x341",
        "OBS_PUT x12, 8",
        "csrr x13, 0x342",
        "OBS_PUT x13, 9",
        "csrr x14, 0x343",
        "OBS_PUT x14, 10",
        "csrr x15, 0x305",
        "OBS_PUT x15, 11",
        "csrw 0x305, x0",
    ]
    body_rw = [
        "li x5, 0x00080000",
        "csrw 0x340, x5",
        "csrr x6, 0x340",
        "OBS_PUT x6, 1",
        "csrw 0x340, x0",
        "csrr x7, 0x340",
        "OBS_PUT x7, 2",
        "li x8, 0x00000001",
        "csrw 0x7c0, x8",
        "csrr x9, 0x7c0",
        "OBS_PUT x9, 3",
        "csrw 0x7c0, x0",
        "csrr x10, 0x7c0",
        "OBS_PUT x10, 4",
        "csrw 0x7c1, x0",
        "csrr x11, 0x7c1",
        "OBS_PUT x11, 5",
        "csrw 0x305, x0",
    ]
    for tag, body in (
        ("csr_readonly_probe", body_ro),
        ("csr_writable_readback", body_rw),
    ):
        asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=tag,
                generator_name="gen_csr_readonly_probe",
                target_bits=(),
                target_module="ibex_cs_registers",
                used_llm=False,
            )
        )
    return out


def gen_trap_safe_illegal_sweep() -> list[Stimulus]:
    """Zero-LLM generator: illegal encodings with a guaranteed-mret trap handler.

    Root-cause repair for dut_timeout csr_error:0x103. Handler ALWAYS advances
    mepc (0x341) by 4 and mrets; mtvec (0x305) restored to 0 before fall-through.
    Never writes read-only CSRs (0x103 etc.).
    """
    out: list[Stimulus] = []
    illegal_words = [
        ("trap_illegal_custom0", "0x0000000b"),
        ("trap_illegal_custom1", "0x0000002b"),
        ("trap_illegal_custom2", "0x0000005b"),
        ("trap_illegal_custom3", "0x0000007b"),
        ("trap_illegal_zero", "0x00000000"),
        ("trap_illegal_ones", "0xffffffff"),
    ]
    for tag, word in illegal_words:
        body = [
            "  la x6, 1f",
            "  csrw 0x305, x6",
            "  .word " + word,
            "  csrr x8, 0x342",
            "  OBS_PUT x8, 1",
            "  j 2f",
            "1:",
            "  csrr x5, 0x341",
            "  addi x5, x5, 4",
            "  csrw 0x341, x5",
            "  csrr x6, 0x342",
            "  OBS_PUT x6, 2",
            "  csrr x7, 0x343",
            "  OBS_PUT x7, 3",
            "  mret",
            "2:",
            "  csrw 0x305, x0",
        ]
        asm = "OBS_MAGIC\n" + "\n".join(body) + "\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=tag,
                generator_name="gen_trap_safe_illegal_sweep",
                target_bits=(),
                target_module="ibex_decoder",
                used_llm=False,
            )
        )
    return out


def gen_csr_matrix_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep writable CSR matrix (mstatus/mie/mtvec/mepc/mcause/mtval/mcountinhibit).

    Root-cause repair for dut_timeout csr_error:0x103: only writable CSRs are
    written (0x300, 0x304, 0x305, 0x340, 0x341, 0x342, 0x343, 0x7c0, 0x7c1).
    Read-only CSRs (0x103, 0x301, 0x344, 0x7c2) are only read. mtvec is always
    restored to 0 before fall-through.
    """
    out: list[Stimulus] = []
    body_mstatus = [
        "li x5, 0x00000008",
        "csrw 0x300, x5",
        "csrr x6, 0x300",
        "OBS_PUT x6, 1",
        "csrw 0x300, x0",
        "csrr x7, 0x300",
        "OBS_PUT x7, 2",
        "li x8, 0x00000080",
        "csrw 0x304, x8",
        "csrr x9, 0x304",
        "OBS_PUT x9, 3",
        "csrw 0x304, x0",
        "csrr x10, 0x304",
        "OBS_PUT x10, 4",
        "csrw 0x305, x0",
    ]
    body_trap_csrs = [
        "li x5, 0x00080000",
        "csrw 0x341, x5",
        "csrr x6, 0x341",
        "OBS_PUT x6, 1",
        "li x7, 0x0000000b",
        "csrw 0x342, x7",
        "csrr x8, 0x342",
        "OBS_PUT x8, 2",
        "li x9, 0x00080004",
        "csrw 0x343, x9",
        "csrr x10, 0x343",
        "OBS_PUT x10, 3",
        "csrw 0x341, x0",
        "csrw 0x342, x0",
        "csrw 0x343, x0",
        "csrw 0x305, x0",
    ]
    body_custom = [
        "li x5, 0x00000001",
        "csrw 0x7c0, x5",
        "csrr x6, 0x7c0",
        "OBS_PUT x6, 1",
        "li x7, 0x00000003",
        "csrw 0x7c1, x7",
        "csrr x8, 0x7c1",
        "OBS_PUT x8, 2",
        "csrr x9, 0x7c2",
        "OBS_PUT x9, 3",
        "csrw 0x7c0, x0",
        "csrw 0x7c1, x0",
        "csrw 0x305, x0",
    ]
    for tag, body in (
        ("csr_matrix_mstatus_mie", body_mstatus),
        ("csr_matrix_trap_csrs", body_trap_csrs),
        ("csr_matrix_custom_7c0", body_custom),
    ):
        asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=tag,
                generator_name="gen_csr_matrix_sweep",
                target_bits=(),
                target_module="ibex_cs_registers",
                used_llm=False,
            )
        )
    return out


def gen_alu_shift_edge_sweep() -> list[Stimulus]:
    """Zero-LLM generator: ALU shift/compare edge cases (shift by 0/31, signed overflow).

    Targets ibex_alu uncovered decision points (bit 552 etc.) with shift-amount
    extremes and signed/unsigned compare boundaries.
    """
    out: list[Stimulus] = []
    body = [
        "li x5, 0x80000000",
        "li x6, 0x7fffffff",
        "slli x7, x5, 0",
        "OBS_PUT x7, 1",
        "slli x8, x5, 31",
        "OBS_PUT x8, 2",
        "srli x9, x5, 31",
        "OBS_PUT x9, 3",
        "srai x10, x5, 31",
        "OBS_PUT x10, 4",
        "srai x11, x6, 31",
        "OBS_PUT x11, 5",
        "slt x12, x5, x6",
        "OBS_PUT x12, 6",
        "sltu x13, x5, x6",
        "OBS_PUT x13, 7",
        "slt x14, x6, x5",
        "OBS_PUT x14, 8",
        "sltu x15, x6, x5",
        "OBS_PUT x15, 9",
        "add x7, x6, x6",
        "OBS_PUT x7, 10",
        "sub x8, x5, x6",
        "OBS_PUT x8, 11",
        "addi x9, x6, 1",
        "OBS_PUT x9, 12",
    ]
    asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
    out.append(
        Stimulus(
            asm_code=asm,
            controls={},
            tag="alu_shift_edge_sweep",
            generator_name="gen_alu_shift_edge_sweep",
            target_bits=(),
            target_module="ibex_alu",
            used_llm=False,
        )
    )
    return out


def gen_csr_priv_mode_sweep() -> list[Stimulus]:
    """Zero-LLM generator: sweep mstatus MIE/MPIE bits and mcause/mtval readback.

    Root-cause repair for dut_timeout csr_error:0x103: NEVER write MPRV/MPP
    bits (0x00020000/0x00001800) while executing, as that changes privilege
    mode and can wedge the core. Keep mstatus writes to MIE/MPIE only.
    Only writable CSRs are written; mtvec (0x305) restored to 0 before fall-through.
    """
    out: list[Stimulus] = []
    body_mie = [
        "li x5, 0x00000008",
        "csrw 0x300, x5",
        "csrr x6, 0x300",
        "OBS_PUT x6, 1",
        "li x7, 0x00000080",
        "csrw 0x300, x7",
        "csrr x8, 0x300",
        "OBS_PUT x8, 2",
        "li x9, 0x00000088",
        "csrw 0x300, x9",
        "csrr x10, 0x300",
        "OBS_PUT x10, 3",
        "csrw 0x300, x0",
        "csrr x11, 0x300",
        "OBS_PUT x11, 4",
        "csrw 0x305, x0",
    ]
    body_mcause = [
        "li x5, 0x0000000b",
        "csrw 0x342, x5",
        "csrr x6, 0x342",
        "OBS_PUT x6, 1",
        "li x7, 0x8000000b",
        "csrw 0x342, x7",
        "csrr x8, 0x342",
        "OBS_PUT x8, 2",
        "csrw 0x342, x0",
        "csrr x9, 0x342",
        "OBS_PUT x9, 3",
        "csrw 0x305, x0",
    ]
    body_mtval = [
        "li x5, 0x00080000",
        "csrw 0x343, x5",
        "csrr x6, 0x343",
        "OBS_PUT x6, 1",
        "li x7, 0xffffffff",
        "csrw 0x343, x7",
        "csrr x8, 0x343",
        "OBS_PUT x8, 2",
        "csrw 0x343, x0",
        "csrr x9, 0x343",
        "OBS_PUT x9, 3",
        "csrw 0x305, x0",
    ]
    for tag, body in (
        ("csr_mstatus_mie_sweep", body_mie),
        ("csr_mcause_sweep", body_mcause),
        ("csr_mtval_sweep", body_mtval),
    ):
        asm = "OBS_MAGIC\n" + "\n".join("  " + ln for ln in body) + "\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=tag,
                generator_name="gen_csr_priv_mode_sweep",
                target_bits=(),
                target_module="ibex_cs_registers",
                used_llm=False,
            )
        )
    return out


def propose_stimuli(
    frontier: CoverageFrontier,
    history: list[dict[str, Any]],
    budget: int,
    llm: Any,
    tools: Any,
) -> list[Stimulus]:
    """Entry point invoked every verification round by the GVH campaign engine."""
    del tools
    if budget <= 0:
        return []

    seen_tags = {h.get("tag") for h in history} | set(frontier.recent_tags)

    candidates: list[Stimulus] = []
    for gen in (
        gen_alu_bitmanip_sweep,
        gen_alu_shift_edge_sweep,
        gen_lsu_sweep,
        gen_branch_jump_sweep,
        gen_compressed_sweep,
        gen_multdiv_sweep,
        gen_csr_readonly_probe,
        gen_csr_matrix_sweep,
        gen_csr_priv_mode_sweep,
        gen_trap_safe_illegal_sweep,
    ):
        for stim in gen():
            if stim.tag not in seen_tags:
                candidates.append(stim)

    if candidates:
        return candidates[:budget]

    return [llm_propose_asm(frontier, history, llm)]
