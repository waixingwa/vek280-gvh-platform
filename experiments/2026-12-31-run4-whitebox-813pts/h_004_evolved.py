"""Living VEK280 RISC-V assembly verification harness (seed h_0)."""

from __future__ import annotations

import json
import re
from typing import Any

from gvh.types import CoverageFrontier, Stimulus

SYSTEM_PROMPT = """You are a RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr) hardware verification stimulus author for an Ibex-based SoC.

Return ONLY a JSON object: {"tag": "...", "controls": {...}, "asm": "..."}.

HARD RULES (violations cause compile errors or corrupted runs):
1. `asm` is standard RISC-V assembly (.S) ONLY — never C. Entry point `_start` is provided by the prologue; do NOT emit `_start:`.
2. Emit `OBS_MAGIC` near the top. `OBS_PUT reg, slot` MUST use slot 1..15 (NEVER slot 0). `WAIT_NOPS n` is available.
3. Use SCRATCH_BASE (0x00080000..0x000800BF) for load/store data. Fall through cleanly at the end — NEVER emit infinite loops (`j .`, `end: j end`) and NEVER append `.section .data` / `.word` after code.
4. STRICT RV32 only: NO RV64 `*.uw` ops (add.uw, slli.uw, ...).
5. RVC compressed ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez/c.li/c.mv/c.add/c.slli/c.lwsp/c.swsp) may ONLY use registers x8..x15 (s0/s1/a0..a5), plus x2 for sp forms.
6. CSR ACCESS SYNTAX — CRITICAL:
   - `csrr rd, <csr>` / `csrw <csr>, rs` / `csrs <csr>, rs` / `csrc <csr>, rs` REQUIRE A LITERAL NUMERIC CSR ADDRESS (e.g. `csrr t0, 0x320`, `csrw 0xb03, t1`).
   - You CANNOT use a register as the CSR address: `csrr t2, 0(t1)` and `csrw 0(t1), t2` are ILLEGAL and fail to assemble.
   - To sweep a range of CSRs, UNROLL the accesses in Python-generated asm (one literal `csrr`/`csrw` per CSR) — do NOT write a runtime loop with a computed CSR number.
7. CSR hygiene: save any CSR you modify (to a GPR or SCRATCH_BASE) and restore it before exit. Any write to mcountinhibit (0x320) or counter-inhibit bits MUST be cleared back to 0 before program end. Do NOT leave mstatus.MIE (bit 3) set at exit.
8. Trap handler ABI: the default handler is pre-installed at 0x100 (skips faulting insn via mepc+=4 and mret). You MAY install a custom handler with `.balign 256` + `csrw mtvec, handler`; the handler must read mcause, mret on interrupt, and on exception load the faulting insn from mepc and advance mepc by 2 if (insn & 3) != 0b11 else by 4. BEFORE falling through to the terminator you MUST restore `li t0, 0x100; csrw mtvec, t0`.
9. IRQ/WFI safety: never enable mstatus.MIE or execute `wfi` unless a matching interrupt is enabled in `controls` and guaranteed to arrive within a finite number of cycles. Never leave MIE set on exit.
10. `controls` may ONLY use keys from allowed_controls (or {}). `event_trigger_count` must be 0 unless `event_trigger_mode == 3`. `debug_req_enable` is forbidden.

STRATEGY: read frontier.hot_clusters FIRST — each cluster is a contiguous slab of uncovered RTL with its enclosing case/if context and point count. Write dense asm that drives execution through the ENTIRE slab (many cases/branches per stimulus) rather than chasing isolated points. Prefer a generic high-density sweep over a single-point test. Also consult frontier.focus_points[*].rtl_excerpt and frontier.unused_controls.
"""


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
            "hot_cluster_priority": "Read frontier.hot_clusters FIRST: each cluster is a contiguous slab of uncovered RTL with its enclosing case/if context and point count. Write dense asm that drives execution through the ENTIRE slab (multiple cases/branches per stimulus) instead of chasing isolated points; combine with frontier.focus_points[*].rtl_excerpt and frontier.unused_controls. A generic high-density sweep across a whole cluster is preferred over a single-point test.",
            "csr_policy": "You MAY read/write any legal machine-mode CSR (counters, event configs, status CSRs: mcountinhibit, mcycle, minstret, mhpmcounter*, mhpmevent*, mstatus, misa, mtvec, mepc, mcause, mie, etc.). ALWAYS save the original CSR (to a GPR or SCRATCH_BASE) before writing and restore it afterwards. Any write to mcountinhibit or any counter-inhibit bit MUST be cleared back to 0 before program end so cycle statistics are not corrupted. Do not leave mstatus.MIE enabled at exit.",
            "trap_handler_abi": "Default trap/IRQ handler is pre-installed at 0x100 (auto-skips faulting insn via mepc+=4 and mret). You MAY install a custom handler inside asm using `.balign 256` (256B aligned) and csrw mtvec, handler; handler reads mcause: interrupt -> mret directly; exception -> load faulting insn from mepc, if (insn & 3) != 0b11 then mepc += 2 (compressed 2B fault), else mepc += 4, then mret. This supports compressed-instruction faults, ecall/ebreak/illegal synchronous exceptions and precise IRQ return. BEFORE falling through to TERMINATOR you MUST restore mtvec to 0x100 (li t0, 0x100; csrw mtvec, t0).",
            "irq_wfi_safety": "If enabling mstatus.MIE or executing wfi, pair it with an already-enabled hardware interrupt in controls guaranteed to arrive within a finite number of cycles; never enable MIE/wfi without such a control, and never leave MIE set on exit.",
            "rv32_isa_facts": "Strict RV32 only (NO RV64 *.uw ops like add.uw/slli.uw). For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use x8..x15 (s0-s1, a0-a5). Use numeric addresses (e.g. 0x7c0) for Ibex-custom CSRs.",
            "allowed_controls": frontier.control_schema_hints,
            "unused_controls": list(frontier.unused_controls),
            "forbidden_controls": ["debug_req_enable"],
            "control_rules": "Only use keys from allowed_controls (or {}); event_trigger_count must be 0 unless event_trigger_mode == 3. Actively explore unused_controls (with event_cycle >= 20, event_length >= 4) when targeting interrupt/controller/LSU/bus-error RTL branches.",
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
    """Zero-LLM generator: LSU unaligned/partial-width load-store mixes + wait-cycle stress."""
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
    # Wait-cycle stress variants to hit WAIT_RVALID_MIS_GNTS_DONE / LSU FSM branches
    for wc in (1, 2, 4):
        asm = (
            "OBS_MAGIC\n"
            "  li x8, 0x00080000\n"
            "  li x9, 0x12345678\n"
            "  sw x9, 0(x8)\n"
            "  lw x10, 1(x8)\n"
            "  lw x11, 2(x8)\n"
            "  lh x12, 3(x8)\n"
            "  OBS_PUT x10, 1\n"
            "  OBS_PUT x11, 2\n"
            "  OBS_PUT x12, 3\n"
            "  WAIT_NOPS 2\n"
        )
        out.append(
            Stimulus(
                asm_code=asm,
                controls={"mem_wait_cycles": wc, "data_wait_cycles": wc},
                tag=f"lsu_wait_stress_{wc}",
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
    """Zero-LLM generator: fast IRQ priority + CSR/decoder/LSU mix.

    Uses a 256B-aligned custom trap handler that mret's on interrupts and
    advances mepc by 2/4 on synchronous exceptions, then restores mtvec=0x100.
    """
    out: list[Stimulus] = []

    handler = (
        "  .balign 256\n"
        "trap_handler:\n"
        "  csrr t0, mcause\n"
        "  blt t0, zero, 9f\n"
        "  csrr t1, mepc\n"
        "  lhu t2, 0(t1)\n"
        "  andi t2, t2, 3\n"
        "  li t3, 3\n"
        "  beq t2, t3, 8f\n"
        "  addi t1, t1, 2\n"
        "  j 7f\n"
        "8:\n"
        "  addi t1, t1, 4\n"
        "7:\n"
        "  csrw mepc, t1\n"
        "9:\n"
        "  mret\n"
    )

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
        asm = (
            "OBS_MAGIC\n"
            "  li t0, 0x00080000\n"
            "  csrr s0, 0x304\n"
            "  sw s0, 0(t0)\n"
            "  csrr s1, 0x300\n"
            "  sw s1, 4(t0)\n"
            "  la t4, trap_handler\n"
            "  csrw mtvec, t4\n"
            + body
            + "  lw s0, 0(t0)\n"
            "  csrw 0x304, s0\n"
            "  lw s1, 4(t0)\n"
            "  csrw 0x300, s1\n"
            "  csrw 0x320, zero\n"
            "  li t0, 0x100\n"
            "  csrw mtvec, t0\n"
            "  WAIT_NOPS 2\n"
            + handler
        )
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


def gen_csr_cluster_sweep() -> list[Stimulus]:
    """Zero-LLM generator: dense UNROLLED sweep of ibex_cs_registers hot clusters.

    All CSR accesses use literal numeric addresses (no register-indirect CSR ops,
    which are illegal in RISC-V and caused the round-44 assembler failure).
    Every CSR write is bracketed by save/restore and mcountinhibit is cleared to 0
    before exit so cycle statistics are never corrupted.
    """
    out: list[Stimulus] = []

    # Cluster A: MHPMEVENT3..31 + MHPMCOUNTER3..31 + MHPMCOUNTER3H..31H (unrolled)
    lines_a = [
        "OBS_MAGIC",
        "  li t0, 0x00080000",
        "  csrr s0, 0x320",
        "  sw s0, 0(t0)",
        "  csrw 0x320, zero",
        "  li a0, 0x00000001",
        "  li a1, 0x00000000",
    ]
    for n in range(3, 32):
        ev = 0x320 + n          # mhpmeventN
        cnt = 0xB00 + n         # mhpmcounterN
        cnth = 0xB80 + n        # mhpmcounterNh
        lines_a += [
            f"  csrw {ev:#x}, a0",
            f"  csrr t3, {ev:#x}",
            f"  csrw {ev:#x}, a1",
            f"  csrr t4, {ev:#x}",
            f"  csrw {cnt:#x}, a0",
            f"  csrr t5, {cnt:#x}",
            f"  csrw {cnt:#x}, a1",
            f"  csrr t6, {cnt:#x}",
            f"  csrw {cnth:#x}, a0",
            f"  csrr t2, {cnth:#x}",
            f"  csrw {cnth:#x}, a1",
        ]
    lines_a += [
        "  lw s0, 0(t0)",
        "  csrw 0x320, s0",
        "  csrw 0x320, zero",
        "  li t0, 0x100",
        "  csrw mtvec, t0",
        "  OBS_PUT t3, 1",
        "  OBS_PUT t4, 2",
        "  OBS_PUT t5, 3",
        "  OBS_PUT t6, 4",
        "  OBS_PUT t2, 5",
    ]
    out.append(
        Stimulus(
            asm_code="\n".join(lines_a) + "\n",
            controls={},
            tag="csr_cluster_mhpm_full",
            generator_name="gen_csr_cluster_sweep",
            target_bits=(924, 925, 926, 1018, 1019, 1024),
            target_module="ibex_cs_registers",
            used_llm=False,
        )
    )

    # Cluster B: PMPADDR0..15 + PMPCFG0..3 + debug CSRs (unrolled)
    lines_b = [
        "OBS_MAGIC",
        "  li t0, 0x00080000",
        "  csrr s0, 0x320",
        "  sw s0, 0(t0)",
        "  csrw 0x320, zero",
        "  li a0, 0x0000001f",
        "  li a1, 0x00000000",
    ]
    for n in range(0, 16):
        pmp = 0x3A0 + n
        lines_b += [
            f"  csrw {pmp:#x}, a0",
            f"  csrr t3, {pmp:#x}",
            f"  csrw {pmp:#x}, a1",
            f"  csrr t4, {pmp:#x}",
        ]
    for n in range(0, 4):
        pcfg = 0x3B0 + n
        lines_b += [
            f"  csrw {pcfg:#x}, a0",
            f"  csrr t5, {pcfg:#x}",
            f"  csrw {pcfg:#x}, a1",
        ]
    lines_b += [
        "  csrr t3, 0x7b0",
        "  csrr t4, 0x7b1",
        "  csrr t5, 0x7b2",
        "  csrr t6, 0x7b3",
        "  lw s0, 0(t0)",
        "  csrw 0x320, s0",
        "  csrw 0x320, zero",
        "  li t0, 0x100",
        "  csrw mtvec, t0",
        "  OBS_PUT t3, 1",
        "  OBS_PUT t4, 2",
        "  OBS_PUT t5, 3",
        "  OBS_PUT t6, 4",
    ]
    out.append(
        Stimulus(
            asm_code="\n".join(lines_b) + "\n",
            controls={},
            tag="csr_cluster_pmp_debug",
            generator_name="gen_csr_cluster_sweep",
            target_bits=(883, 885, 886, 888, 889, 890),
            target_module="ibex_cs_registers",
            used_llm=False,
        )
    )

    # Cluster C: mcycle/minstret/mcycleh/minstreth + mcountinhibit write/read
    lines_c = [
        "OBS_MAGIC",
        "  li t0, 0x00080000",
        "  csrr s0, 0x320",
        "  sw s0, 0(t0)",
        "  csrw 0x320, zero",
        "  li t1, 0x12345678",
        "  csrw 0xb00, t1",
        "  csrr t3, 0xb00",
        "  csrw 0xb00, zero",
        "  csrw 0xb02, t1",
        "  csrr t4, 0xb02",
        "  csrw 0xb02, zero",
        "  csrw 0xb80, t1",
        "  csrr t5, 0xb80",
        "  csrw 0xb80, zero",
        "  csrw 0xb82, t1",
        "  csrr t6, 0xb82",
        "  csrw 0xb82, zero",
        "  csrw 0x320, t1",
        "  csrr t2, 0x320",
        "  lw s0, 0(t0)",
        "  csrw 0x320, s0",
        "  csrw 0x320, zero",
        "  li t0, 0x100",
        "  csrw mtvec, t0",
        "  OBS_PUT t3, 1",
        "  OBS_PUT t4, 2",
        "  OBS_PUT t5, 3",
        "  OBS_PUT t6, 4",
        "  OBS_PUT t2, 5",
    ]
    out.append(
        Stimulus(
            asm_code="\n".join(lines_c) + "\n",
            controls={},
            tag="csr_cluster_counters",
            generator_name="gen_csr_cluster_sweep",
            target_bits=(1092, 956, 1077, 941, 1062),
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
        gen_multdiv_sweep,
        gen_lsu_unaligned_mix_sweep,
        gen_decoder_illegal_mix_sweep,
        gen_csr_matrix_sweep,
        gen_csr_cluster_sweep,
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
