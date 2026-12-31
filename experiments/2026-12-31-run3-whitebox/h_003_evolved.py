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
    "(6) NEVER write to machine-mode trap CSRs (0x300 mstatus, 0x305 mtvec, 0x304 mie, 0x303 mideleg, 0x302 medeleg, 0x341 mepc, 0x342 mcause, 0x343 mtval, 0x344 mip) "
    "with values that enable interrupts or redirect traps unless you also provide a valid mtvec handler and a bounded WFI wake path; "
    "prefer read-only CSR probes (csrr) and Ibex-custom CSRs (0x7c0..0x7ff) for coverage. "
    "(7) If you use WFI, first ensure an interrupt source is enabled AND a timer/software interrupt is pending so WFI wakes before timeout; otherwise avoid WFI. "
    "(8) RVC immediate limits: `c.li` only accepts a 6-bit signed immediate (-32..31); use `li` for larger constants. "
    "For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use registers x8..x15 (s0/s1/a0..a5). "
    "CRITICAL RVC ADDRESSING RULE: `c.lw` and `c.sw` require the base register to be x8..x15 AND the offset to be a multiple of 4 in 0..124 "
    "(e.g. `c.lw x12, 0(x8)` is legal; `c.lw x12, 0(x5)` is ILLEGAL because x5 is not in x8..x15). "
    "Always load the base pointer into x8 (e.g. `li x8, 0x00080000`) before using c.lw/c.sw. "
    "(9) STRICT RV32 ISA ONLY: do NOT emit RV64-only ops (*.uw), do NOT emit Zbkb/Zbkx-only ops (packh, pack, packw, brev8, rev8, xperm, shfl, unshfl, cmov, cmix, bcompress, bdecompress, crc32), "
    "and do NOT emit Zicond ops (czero.eqz/czero.nez). Only use RV32I + M + C + Zba/Zbb/Zbc/Zbs + Zicsr + Zifencei. "
    "(10) RVC ALU ops are TWO-OPERAND ONLY: `c.add rd, rs2`, `c.sub rd, rs2`, `c.and rd, rs2`, `c.or rd, rs2`, `c.xor rd, rs2` (NOT three operands like `c.add x10, x10, x9`). "
    "`c.srli rd, shamt`, `c.srai rd, shamt`, `c.andi rd, imm` are also two-operand. "
    "(11) Do NOT write to mhpmcounter high-half CSRs (0xB1F..0xB3F) or other unimplemented CSRs; reading them is fine but writing may trap. "
    "Prefer read-only csrr probes for CSR coverage."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    """Extract JSON {tag, controls, asm} from an LLM reply into a pure-assembly Stimulus."""
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S)
    blob = fence.group(1) if fence else cleaned
    start = blob.find("{")
    end = blob.rfind("}")
    if start != -1 and end != -1 and end > start:
        blob = blob[start : end + 1]
    try:
        data: dict[str, Any] = json.loads(blob)
    except json.JSONDecodeError:
        try:
            data = json.loads(blob, strict=False)
        except json.JSONDecodeError:
            tag_m = re.search(r'"tag"\s*:\s*"([^"]+)"', blob)
            ctrl_m = re.search(r'"controls"\s*:\s*(\{[^}]*\})', blob, flags=re.S)
            asm_m = re.search(r'"asm"\s*:\s*"(.*)', blob, flags=re.S)
            if not asm_m:
                raise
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
            "rv32_isa_facts": "Strict RV32 only (NO RV64 *.uw ops like add.uw/slli.uw). NO Zbkb/Zbkx ops (packh/pack/packw/brev8/rev8/xperm/shfl/unshfl/cmov/cmix/bcompress/bdecompress/crc32). NO Zicond (czero.eqz/czero.nez). Only RV32I+M+C+Zba/Zbb/Zbc/Zbs+Zicsr+Zifencei. For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use x8..x15 (s0-s1, a0-a5). `c.li` immediate must be in -32..31 (6-bit signed); use `li` for larger constants. Use numeric addresses (e.g. 0x7c0) for Ibex-custom CSRs.",
            "rvc_addressing": "c.lw/c.sw REQUIRE base register in x8..x15 AND offset multiple of 4 in 0..124. `c.lw x12, 0(x5)` is ILLEGAL. Load base into x8 first: `li x8, 0x00080000` then `c.sw x9, 0(x8)`.",
            "rvc_alu_arity": "RVC ALU ops are TWO-OPERAND ONLY: `c.add rd, rs2`, `c.sub rd, rs2`, `c.and rd, rs2`, `c.or rd, rs2`, `c.xor rd, rs2`. NEVER write `c.add x10, x10, x9` (three operands is illegal).",
            "csr_safety": "Do NOT write machine-mode trap CSRs (0x300/0x302/0x303/0x304/0x305/0x341/0x342/0x343/0x344) in ways that enable interrupts or redirect traps without a valid mtvec handler. Do NOT write to mhpmcounter high-half CSRs (0xB1F..0xB3F) or other unimplemented CSRs; reading them is fine. Prefer read-only csrr probes and Ibex-custom CSRs 0x7c0..0x7ff. Avoid WFI unless an interrupt is guaranteed pending.",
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
    alu_ops = [
        ("add", "add x15, x13, x14"),
        ("sub", "sub x15, x13, x14"),
        ("sll", "sll x15, x13, x14"),
        ("slt", "slt x15, x13, x14"),
        ("sltu", "sltu x15, x13, x14"),
        ("xor", "xor x15, x13, x14"),
        ("srl", "srl x15, x13, x14"),
        ("sra", "sra x15, x13, x14"),
        ("or", "or x15, x13, x14"),
        ("and", "and x15, x13, x14"),
        ("addi", "addi x15, x13, 7"),
        ("slti", "slti x15, x13, 7"),
        ("sltiu", "sltiu x15, x13, 7"),
        ("xori", "xori x15, x13, 0x55"),
        ("ori", "ori x15, x13, 0x55"),
        ("andi", "andi x15, x13, 0x55"),
        ("slli", "slli x15, x13, 5"),
        ("srli", "srli x15, x13, 5"),
        ("srai", "srai x15, x13, 5"),
    ]
    bitmanip_ops = [
        ("sh1add", "sh1add x15, x13, x14"),
        ("sh2add", "sh2add x15, x13, x14"),
        ("sh3add", "sh3add x15, x13, x14"),
        ("andn", "andn x15, x13, x14"),
        ("orn", "orn x15, x13, x14"),
        ("xnor", "xnor x15, x13, x14"),
        ("clz", "clz x15, x13"),
        ("ctz", "ctz x15, x13"),
        ("cpop", "cpop x15, x13"),
        ("max", "max x15, x13, x14"),
        ("maxu", "maxu x15, x13, x14"),
        ("min", "min x15, x13, x14"),
        ("minu", "minu x15, x13, x14"),
        ("sext.b", "sext.b x15, x13"),
        ("sext.h", "sext.h x15, x13"),
        ("zext.h", "zext.h x15, x13"),
        ("rol", "rol x15, x13, x14"),
        ("ror", "ror x15, x13, x14"),
        ("rori", "rori x15, x13, 5"),
        ("bclr", "bclr x15, x13, x14"),
        ("bclri", "bclri x15, x13, 5"),
        ("bext", "bext x15, x13, x14"),
        ("bexti", "bexti x15, x13, 5"),
        ("binv", "binv x15, x13, x14"),
        ("binvi", "binvi x15, x13, 5"),
        ("bset", "bset x15, x13, x14"),
        ("bseti", "bseti x15, x13, 5"),
        ("clmul", "clmul x15, x13, x14"),
        ("clmulh", "clmulh x15, x13, x14"),
        ("clmulr", "clmulr x15, x13, x14"),
    ]
    for name, insn in alu_ops + bitmanip_ops:
        asm = (
            "OBS_MAGIC\n"
            "  li x13, 0x80000000\n"
            "  li x14, 0x7fffffff\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 1\n"
            "  li x13, 0x00000001\n"
            "  li x14, 0x0000001f\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 2\n"
            "  li x13, 0xffffffff\n"
            "  li x14, 0x00000000\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 3\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=f"alu_sweep_{name}",
                generator_name="gen_alu_bitmanip_sweep",
                target_bits=(),
                target_module="ibex_alu",
                used_llm=False,
            )
        )
    return out


def gen_multdiv_sweep() -> list[Stimulus]:
    """Zero-LLM generator: M-extension multiply/divide sweep."""
    out: list[Stimulus] = []
    ops = [
        ("mul", "mul x15, x13, x14"),
        ("mulh", "mulh x15, x13, x14"),
        ("mulhsu", "mulhsu x15, x13, x14"),
        ("mulhu", "mulhu x15, x13, x14"),
        ("div", "div x15, x13, x14"),
        ("divu", "divu x15, x13, x14"),
        ("rem", "rem x15, x13, x14"),
        ("remu", "remu x15, x13, x14"),
    ]
    for name, insn in ops:
        asm = (
            "OBS_MAGIC\n"
            "  li x13, 0x80000000\n"
            "  li x14, 0x00000003\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 1\n"
            "  li x13, 0x00000064\n"
            "  li x14, 0x00000007\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 2\n"
            "  li x13, 0xffffffff\n"
            "  li x14, 0x00000000\n"
            f"  {insn}\n"
            "  OBS_PUT x15, 3\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=f"multdiv_sweep_{name}",
                generator_name="gen_multdiv_sweep",
                target_bits=(),
                target_module="ibex_multdiv_fast",
                used_llm=False,
            )
        )
    return out


def gen_decoder_illegal_mix_sweep() -> list[Stimulus]:
    """Zero-LLM generator: decoder coverage via mixed legal op classes + fence/ecall-free traps."""
    out: list[Stimulus] = []
    patterns = [
        ("fence_i", "fence.i\n  li x8, 1\n  OBS_PUT x8, 1"),
        ("fence_rw", "fence rw, rw\n  li x8, 2\n  OBS_PUT x8, 1"),
        ("csr_rw_cycle", "csrr x8, 0xc00\n  csrr x9, 0xc01\n  OBS_PUT x8, 1\n  OBS_PUT x9, 2"),
        ("mul_chain", "li x8, 7\n  li x9, 9\n  mul x10, x8, x9\n  div x11, x10, x9\n  OBS_PUT x11, 1"),
        ("load_use_hazard", "li x5, 0x00080000\n  li x6, 0x12345678\n  sw x6, 0(x5)\n  lw x7, 0(x5)\n  addi x8, x7, 1\n  OBS_PUT x8, 1"),
        ("store_load_fwd", "li x5, 0x00080000\n  li x6, 0xdeadbeef\n  sw x6, 4(x5)\n  lw x7, 4(x5)\n  OBS_PUT x7, 1"),
        ("auipc_lui", "auipc x8, 0\n  lui x9, 0x12345\n  OBS_PUT x8, 1\n  OBS_PUT x9, 2"),
        ("jalr_ret", "jal x1, 1f\n  li x8, 1\n  j 2f\n1:\n  li x8, 2\n  jalr x0, 0(x1)\n2:\n  OBS_PUT x8, 1"),
        ("shift_imm_edge", "li x8, 0x80000000\n  slli x9, x8, 31\n  srli x10, x8, 31\n  srai x11, x8, 31\n  OBS_PUT x9, 1\n  OBS_PUT x10, 2\n  OBS_PUT x11, 3"),
        ("bitmanip_chain", "li x8, 0x0f0f0f0f\n  li x9, 0x00ff00ff\n  andn x10, x8, x9\n  orn x11, x8, x9\n  xnor x12, x8, x9\n  OBS_PUT x10, 1\n  OBS_PUT x11, 2\n  OBS_PUT x12, 3"),
    ]
    for name, body in patterns:
        asm = (
            "OBS_MAGIC\n"
            f"  {body}\n"
            "  WAIT_NOPS 2\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=f"dec_mix_{name}",
                generator_name="gen_decoder_illegal_mix_sweep",
                target_bits=(),
                target_module="ibex_decoder",
                used_llm=False,
            )
        )
    return out


def gen_lsu_unaligned_mix_sweep() -> list[Stimulus]:
    """Zero-LLM generator: LSU unaligned/partial-width load-store mixes."""
    out: list[Stimulus] = []
    mixes = [
        ("sw_lw_unaligned_1", "li x8, 0x00080000\n  li x9, 0x12345678\n  sw x9, 0(x8)\n  lw x10, 1(x8)\n  OBS_PUT x10, 1"),
        ("sw_lw_unaligned_2", "li x8, 0x00080000\n  li x9, 0x89abcdef\n  sw x9, 0(x8)\n  lw x10, 2(x8)\n  OBS_PUT x10, 1"),
        ("sw_lw_unaligned_3", "li x8, 0x00080000\n  li x9, 0x0f0f0f0f\n  sw x9, 0(x8)\n  lw x10, 3(x8)\n  OBS_PUT x10, 1"),
        ("sh_lh_unaligned_1", "li x8, 0x00080000\n  li x9, 0x0000abcd\n  sh x9, 0(x8)\n  lh x10, 1(x8)\n  OBS_PUT x10, 1"),
        ("sh_lhu_unaligned_3", "li x8, 0x00080000\n  li x9, 0x0000ffff\n  sh x9, 0(x8)\n  lhu x10, 3(x8)\n  OBS_PUT x10, 1"),
        ("sb_lb_unaligned", "li x8, 0x00080000\n  li x9, 0x00000080\n  sb x9, 0(x8)\n  lb x10, 1(x8)\n  OBS_PUT x10, 1"),
        ("sb_lbu_unaligned", "li x8, 0x00080000\n  li x9, 0x000000ff\n  sb x9, 0(x8)\n  lbu x10, 2(x8)\n  OBS_PUT x10, 1"),
        ("sw_lb_mix", "li x8, 0x00080000\n  li x9, 0xdeadbeef\n  sw x9, 0(x8)\n  lb x10, 0(x8)\n  lbu x11, 1(x8)\n  OBS_PUT x10, 1\n  OBS_PUT x11, 2"),
        ("sw_lh_mix", "li x8, 0x00080000\n  li x9, 0xdeadbeef\n  sw x9, 0(x8)\n  lh x10, 0(x8)\n  lhu x11, 2(x8)\n  OBS_PUT x10, 1\n  OBS_PUT x11, 2"),
        ("sb_sh_sw_chain", "li x8, 0x00080000\n  li x9, 0x000000aa\n  sb x9, 0(x8)\n  li x9, 0x0000bbcc\n  sh x9, 2(x8)\n  li x9, 0x11223344\n  sw x9, 4(x8)\n  lw x10, 0(x8)\n  OBS_PUT x10, 1"),
        ("lw_sw_high_off", "li x8, 0x00080000\n  li x9, 0x55667788\n  sw x9, 124(x8)\n  lw x10, 124(x8)\n  OBS_PUT x10, 1"),
        ("c_lw_sw_unaligned", "li x8, 0x00080000\n  li x9, 0x12345678\n  c.sw x9, 0(x8)\n  c.lw x10, 4(x8)\n  OBS_PUT x10, 1"),
    ]
    for name, body in mixes:
        asm = (
            "OBS_MAGIC\n"
            f"  {body}\n"
            "  WAIT_NOPS 2\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=f"lsu_unaligned_{name}",
                generator_name="gen_lsu_unaligned_mix_sweep",
                target_bits=(),
                target_module="ibex_load_store_unit",
                used_llm=False,
            )
        )
    return out


def gen_csr_matrix_sweep() -> list[Stimulus]:
    """Zero-LLM generator: read-only CSR matrix probes (Ibex-custom + standard RO CSRs)."""
    out: list[Stimulus] = []
    csr_groups = [
        ("ibex_custom_lo", [0x7c0, 0x7c1, 0x7c2, 0x7c3]),
        ("ibex_custom_mid", [0x7c4, 0x7c5, 0x7c6, 0x7c7]),
        ("ibex_custom_hi", [0x7c8, 0x7c9, 0x7ca, 0x7cb]),
        ("ibex_custom_top", [0x7cc, 0x7cd, 0x7ce, 0x7cf]),
        ("perf_counters", [0xb00, 0xb02, 0xb03, 0xb04]),
        ("mhpm_hi", [0xb80, 0xb82, 0xb83, 0xb84]),
        ("misa_mvendor", [0x301, 0xf11, 0xf12, 0xf13]),
        ("mhartid_mstatus", [0xf14, 0x300, 0x310, 0x320]),
        ("cycle_time", [0xc00, 0xc01, 0xc02, 0xc80]),
        ("instret_hpm", [0xc82, 0xc83, 0xc84, 0xc85]),
    ]
    for name, csrs in csr_groups:
        lines = ["OBS_MAGIC"]
        for idx, csr in enumerate(csrs, start=1):
            lines.append(f"  csrr x8, {csr}")
            lines.append(f"  OBS_PUT x8, {idx}")
        lines.append("  WAIT_NOPS 2")
        out.append(
            Stimulus(
                asm_code="\n".join(lines) + "\n",
                controls={},
                tag=f"csr_matrix_{name}",
                generator_name="gen_csr_matrix_sweep",
                target_bits=(),
                target_module="ibex_cs_registers",
                used_llm=False,
            )
        )
    return out


def gen_irq_fast_prio_sweep() -> list[Stimulus]:
    """Zero-LLM generator distilled from LLM win: fast IRQ priority + CSR/decoder/LSU mix."""
    out: list[Stimulus] = []
    variants = [
        (
            "fast_prio_lsu_csr",
            {
                "irq_fast_enable": 1,
                "irq_fast_mask": 32767,
                "irq_software_enable": 1,
                "irq_timer_enable": 1,
                "irq_external_enable": 1,
                "mem_wait_cycles": 8,
                "data_wait_cycles": 4,
                "instr_wait_cycles": 4,
                "instr_latency_cycles": 2,
            },
            "  csrr a0, 0xF11\n  OBS_PUT a0, 1\n"
            "  csrr a0, 0xF12\n  OBS_PUT a0, 2\n"
            "  csrr a0, 0xF13\n  OBS_PUT a0, 3\n"
            "  csrr a0, 0xF14\n  OBS_PUT a0, 4\n"
            "  csrr a0, 0xB84\n  OBS_PUT a0, 5\n"
            "  csrr a0, 0xB85\n  OBS_PUT a0, 6\n"
            "  csrr a0, 0xB9F\n  OBS_PUT a0, 7\n"
            "  csrr a0, 0x320\n  OBS_PUT a0, 8\n"
            "  csrr a0, 0x323\n  OBS_PUT a0, 9\n"
            "  csrr a0, 0x324\n  OBS_PUT a0, 10\n"
            "  jal ra, 1f\n1:\n  la t0, 2f\n  jalr ra, 0(t0)\n2:\n"
            "  li t1, 0\n  beq t1, zero, 3f\n  addi t1, t1, 1\n3:\n"
            "  bne t1, zero, 4f\n  addi t1, t1, 2\n4:\n"
            "  blt t1, zero, 5f\n  bge t1, zero, 5f\n5:\n"
            "  bltu t1, zero, 6f\n  bgeu t1, zero, 6f\n6:\n"
            "  li a1, 0x5A5A5A5A\n  li a2, 0xA5A5A5A5\n"
            "  xor a3, a1, a2\n  xnor a3, a1, a2\n  or a3, a1, a2\n  and a3, a1, a2\n"
            "  slt a3, a1, a2\n  sltu a3, a1, a2\n  OBS_PUT a3, 12\n"
            "  li s0, 0x00080000\n  li t2, 0x11223344\n  sw t2, 0(s0)\n"
            "  lw t3, 0(s0)\n  lh t3, 2(s0)\n  lbu t3, 1(s0)\n"
            "  sh t2, 6(s0)\n  sb t2, 9(s0)\n  lw t3, 4(s0)\n  lw t3, 8(s0)\n  OBS_PUT t3, 13\n"
            "  li t0, 0x800\n  csrs mie, t0\n  csrs mip, t0\n  WAIT_NOPS 8\n"
            "  csrr a0, mip\n  OBS_PUT a0, 14\n"
            "  li t0, 0x888\n  csrs mie, t0\n  li t0, 0x008\n  csrs mip, t0\n  WAIT_NOPS 8\n"
            "  csrr a0, mip\n  OBS_PUT a0, 15\n",
        ),
        (
            "fast_prio_wait_heavy",
            {
                "irq_fast_enable": 1,
                "irq_fast_mask": 0x0F0F,
                "irq_software_enable": 1,
                "irq_timer_enable": 1,
                "mem_wait_cycles": 12,
                "data_wait_cycles": 8,
                "instr_wait_cycles": 8,
                "instr_latency_cycles": 3,
            },
            "  li s0, 0x00080000\n  li t2, 0xA5A5A5A5\n  sw t2, 0(s0)\n"
            "  lw t3, 0(s0)\n  lw t3, 4(s0)\n  lw t3, 8(s0)\n  OBS_PUT t3, 1\n"
            "  li t0, 0x800\n  csrs mie, t0\n  csrs mip, t0\n  WAIT_NOPS 8\n"
            "  csrr a0, mip\n  OBS_PUT a0, 2\n"
            "  li t0, 0x080\n  csrs mie, t0\n  csrs mip, t0\n  WAIT_NOPS 8\n"
            "  csrr a0, mip\n  OBS_PUT a0, 3\n",
        ),
        (
            "fast_prio_alu_branch",
            {
                "irq_fast_enable": 1,
                "irq_fast_mask": 0x00FF,
                "irq_software_enable": 1,
                "mem_wait_cycles": 4,
                "data_wait_cycles": 2,
                "instr_wait_cycles": 2,
            },
            "  li a1, 0x12345678\n  li a2, 0x9ABCDEF0\n"
            "  add a3, a1, a2\n  sub a4, a1, a2\n  xor a5, a1, a2\n"
            "  OBS_PUT a3, 1\n  OBS_PUT a4, 2\n  OBS_PUT a5, 3\n"
            "  li t0, 0x800\n  csrs mie, t0\n  csrs mip, t0\n  WAIT_NOPS 8\n"
            "  csrr a0, mip\n  OBS_PUT a0, 4\n",
        ),
    ]
    for name, controls, body in variants:
        asm = "OBS_MAGIC\n" + body + "  WAIT_NOPS 2\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls=controls,
                tag=f"irq_fast_prio_{name}",
                generator_name="gen_irq_fast_prio_sweep",
                target_bits=(),
                target_module="ibex_controller",
                used_llm=False,
            )
        )
    return out


def gen_hw_control_channel_sweep() -> list[Stimulus]:
    """Zero-LLM generator: exercise unused external hardware control channels."""
    out: list[Stimulus] = []
    variants = [
        (
            "instr_err",
            {"instr_err_enable": 1, "mem_wait_cycles": 4, "instr_wait_cycles": 4},
            "  li x8, 0x00080000\n  li x9, 0x12345678\n  sw x9, 0(x8)\n  lw x10, 0(x8)\n  OBS_PUT x10, 1\n",
        ),
        (
            "data_err",
            {"data_err_enable": 1, "data_wait_cycles": 4, "mem_wait_cycles": 4},
            "  li x8, 0x00080000\n  li x9, 0xdeadbeef\n  sw x9, 0(x8)\n  lw x10, 0(x8)\n  OBS_PUT x10, 1\n",
        ),
        (
            "fetch_disable",
            {"fetch_disable_enable": 1, "instr_wait_cycles": 4},
            "  li x8, 1\n  addi x8, x8, 1\n  OBS_PUT x8, 1\n",
        ),
        (
            "irq_nm",
            {"irq_nm_enable": 1, "irq_software_enable": 1, "mem_wait_cycles": 4},
            "  li t0, 0x800\n  csrs mie, t0\n  csrs mip, t0\n  WAIT_NOPS 8\n  csrr a0, mip\n  OBS_PUT a0, 1\n",
        ),
        (
            "event_trigger",
            {"event_trigger_mode": 3, "event_trigger_count": 4, "event_cycle": 16, "event_length": 8},
            "  li x8, 0x00080000\n  li x9, 0x55aa55aa\n  sw x9, 0(x8)\n  lw x10, 0(x8)\n  OBS_PUT x10, 1\n",
        ),
    ]
    for name, controls, body in variants:
        asm = "OBS_MAGIC\n" + body + "  WAIT_NOPS 2\n"
        out.append(
            Stimulus(
                asm_code=asm,
                controls=controls,
                tag=f"hw_ctrl_{name}",
                generator_name="gen_hw_control_channel_sweep",
                target_bits=(),
                target_module="ibex_controller",
                used_llm=False,
            )
        )
    return out


def gen_rvc_safe_sweep() -> list[Stimulus]:
    """Zero-LLM generator: RVC compressed-decoder coverage with strict x8..x15 + 2-operand ALU."""
    out: list[Stimulus] = []
    patterns = [
        ("c_addi_c_li", "c.li x8, 5\n  c.addi x8, 3\n  c.addi16sp x2, 16\n  c.addi4spn x8, x2, 4\n  OBS_PUT x8, 1"),
        ("c_sub_xor", "c.li x8, 7\n  c.li x9, 3\n  c.sub x8, x9\n  c.xor x8, x9\n  OBS_PUT x8, 1"),
        ("c_and_or", "c.li x8, 0x15\n  c.li x9, 0x0a\n  c.and x8, x9\n  c.or x8, x9\n  OBS_PUT x8, 1"),
        ("c_srli_srai", "li x8, 0x80000000\n  c.srli x8, 4\n  c.srai x8, 4\n  OBS_PUT x8, 1"),
        ("c_andi", "c.li x8, 0x1f\n  c.andi x8, 0x0f\n  OBS_PUT x8, 1"),
        ("c_slli", "c.li x8, 3\n  c.slli x8, 4\n  OBS_PUT x8, 1"),
        ("c_mv_add", "c.li x8, 9\n  c.mv x9, x8\n  c.add x9, x8\n  OBS_PUT x9, 1"),
        ("c_lw_sw", "li x8, 0x00080000\n  li x9, 0x12345678\n  c.sw x9, 0(x8)\n  c.lw x10, 0(x8)\n  OBS_PUT x10, 1"),
        ("c_beqz_bnez", "c.li x8, 0\n  c.beqz x8, 1f\n  c.li x8, 3\n1:\n  c.bnez x8, 2f\n  c.li x8, 4\n2:\n  OBS_PUT x8, 1"),
        ("c_swsp_lwsp", "li x2, 0x00080000\n  li x8, 0x55aa55aa\n  c.swsp x8, 0(x2)\n  c.lwsp x9, 0(x2)\n  OBS_PUT x9, 1"),
    ]
    for name, body in patterns:
        asm = (
            "OBS_MAGIC\n"
            f"  {body}\n"
            "  WAIT_NOPS 2\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={},
                tag=f"rvc_safe_{name}",
                generator_name="gen_rvc_safe_sweep",
                target_bits=(),
                target_module="ibex_compressed_decoder",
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
        gen_multdiv_sweep,
        gen_lsu_unaligned_mix_sweep,
        gen_decoder_illegal_mix_sweep,
        gen_csr_matrix_sweep,
        gen_rvc_safe_sweep,
        gen_irq_fast_prio_sweep,
        gen_hw_control_channel_sweep,
    ):
        for s in gen():
            if s.tag not in seen_tags:
                candidates.append(s)

    out: list[Stimulus] = []
    for s in candidates:
        if len(out) >= budget:
            break
        out.append(s)

    if len(out) < budget:
        out.append(llm_propose_asm(frontier, history, llm))

    return out
