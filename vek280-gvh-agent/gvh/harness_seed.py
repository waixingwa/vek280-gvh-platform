"""Minimal strategy-free initial living harness seed h_0.

Starts deliberately bare (~60 lines): no pre-baked irq_fast sweeps, no hard-coded
WFI timing guards, no CSR templates. Every specialized assembly generator and
guardrail is grown organically from real execution traces and pruned once
saturated.
"""

from __future__ import annotations

SEED_HARNESS_SOURCE = '''"""Living VEK280 RISC-V assembly verification harness (seed h_0)."""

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
    "(4) PRIORITIZE `frontier.hot_clusters` (clusters of contiguous uncovered RTL regions, each with full case/if context and point counts): "
    "write high-density assembly that sweeps ENTIRE clusters (all cases/branches of the enclosing block); also read "
    "`frontier.focus_points[*].rtl_excerpt` (exact uncovered RTL branches) AND `frontier.unused_controls` "
    "(external hardware IRQ/bus-error/fetch-disable/wait-cycle channels never activated yet) to design targeted asm + `controls`. "
    "(5) Trap/IRQ ABI: the startup prologue ALREADY installs a safe default trap/IRQ handler at 0x100 (auto-skips faulting insn via mepc+=4 and mret). "
    "Keep `mtvec` 256B-aligned at all times. You MAY install your own 256B-aligned handler inside asm via `.balign 256` and `csrw mtvec, <label>`; "
    "the custom handler MUST read `mcause`: on interrupt just `mret`; on exception check the low 2 bits of the faulting instruction at `mepc` - "
    "if `(insn & 3) != 0b11` (compressed 2B faulting insn) do `mepc += 2`, else `mepc += 4`, then `mret`. "
    "This enables precise testing of compressed-instruction exceptions, synchronous exceptions (ecall/ebreak/illegal) and interrupt return. "
    "BEFORE falling through to TERMINATOR you MUST restore `mtvec` to `0x100` (`li t0, 0x100; csrw mtvec, t0`). "
    "(6) CSR exploration: you MAY read/write ANY legal machine-mode CSR (counters, event config, status CSRs such as mcountinhibit, mcycle, minstret, "
    "mhpmcounter*, mhpmevent*, mstatus, misa, mtvec, mepc, mcause, mie) following the SAVE-FIRST, RESTORE-AFTER rule "
    "(save original value to a GPR or SCRATCH_BASE before writing, restore it afterwards). Any write to `mcountinhibit` or any counter-inhibit bit "
    "MUST be restored to 0 before program end so cycle statistics are not corrupted. "
    "(7) If you enable `mstatus.MIE` or execute `wfi`, you MUST also set the matching `mie` enable bit(s) AND pair it with an already-enabled hardware interrupt in `controls` that is guaranteed to arrive "
    "within a finite number of cycles, so execution always wakes up and exits without timeout. "
    "(8) In `controls`, ONLY use keys from `allowed_controls` (or empty `{}`); never enable debug_req_enable. "
    "(9) Keep asm concise (30-120 lines) and escape newlines as `\\n` inside the JSON string so the JSON is always valid and complete."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    """Extract JSON {tag, controls, asm} from an LLM reply into a pure-assembly Stimulus."""
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\\s*(\\{.*?\\})\\s*```", cleaned, flags=re.S)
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
            # Salvage fallback for truncated/unescaped asm strings
            tag_m = re.search(r'"tag"\\s*:\\s*"([^"]+)"', blob)
            ctrl_m = re.search(r'"controls"\\s*:\\s*(\\{[^}]*\\})', blob, flags=re.S)
            asm_m = re.search(r'"asm"\\s*:\\s*"(.*)', blob, flags=re.S)
            if not asm_m:
                raise
            raw_asm = asm_m.group(1)
            raw_asm = re.sub(r'"\\s*\\}?\\s*$', "", raw_asm)
            raw_asm = raw_asm.replace("\\\\n", "\\n").replace("\\\\t", "\\t").replace('\\\\"', '"')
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
    # Place 100% static constraints first so LLM KV-cache prefix hits across rounds,
    # and keep per-round dynamic frontier/history strictly at the tail.
    user_payload = {
        "constraints": {
            "language": "standard RISC-V assembly (.S) only, NO C",
            "entry_address": "0x200 (_start: already provided by prologue; do NOT emit _start:)",
            "macros": ["OBS_MAGIC (writes slot 0)", "OBS_PUT reg, slot (slot 1..15 ONLY; never slot 0)", "WAIT_NOPS count"],
            "memory_and_termination": "Use SCRATCH_BASE (0x00080000..0x000800BF) for load/store data. Fall through cleanly at end (hardware appends TERMINATOR). NEVER write infinite loops (j end) and NEVER append .section .data after code.",
            "hot_cluster_priority": "Read frontier.hot_clusters FIRST: each cluster is a contiguous slab of uncovered RTL with its enclosing case/if context and point count. Write dense asm that drives execution through the ENTIRE slab (multiple cases/branches per stimulus) instead of chasing isolated points; combine with frontier.focus_points[*].rtl_excerpt and frontier.unused_controls. A generic high-density sweep across a whole cluster is preferred over a single-point test.",
            "csr_policy": "You MAY read/write any legal machine-mode CSR (counters, event configs, status CSRs: mcountinhibit, mcycle, minstret, mhpmcounter*, mhpmevent*, mstatus, misa, mtvec, mepc, mcause, mie, etc.). ALWAYS save the original CSR (to a GPR or SCRATCH_BASE) before writing and restore it afterwards. Any write to mcountinhibit or any counter-inhibit bit MUST be cleared back to 0 before program end so cycle statistics are not corrupted. Do not leave mstatus.MIE enabled at exit.",
            "trap_handler_abi": "Default trap/IRQ handler is pre-installed at 0x100 (auto-skips faulting insn via mepc+=4 and mret). You MAY install a custom handler inside asm using `.balign 256` (256B aligned) and csrw mtvec, handler; handler reads mcause: interrupt -> mret directly; exception -> load faulting insn from mepc, if (insn & 3) != 0b11 then mepc += 2 (compressed 2B fault), else mepc += 4, then mret. This supports compressed-instruction faults, ecall/ebreak/illegal synchronous exceptions and precise IRQ return. BEFORE falling through to TERMINATOR you MUST restore mtvec to 0x100 (li t0, 0x100; csrw mtvec, t0).",
            "irq_wfi_safety": "If enabling mstatus.MIE or executing wfi, also set the matching mie enable bit(s) and pair it with an already-enabled hardware interrupt in controls guaranteed to arrive within a finite number of cycles; never enable MIE/wfi without such a control, and never leave MIE set on exit.",
            "rv32_isa_facts": "Strict RV32 only (NO RV64 *.uw ops like add.uw/slli.uw). For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use x8..x15 (s0-s1, a0-a5). Use numeric addresses (e.g. 0x7c0) for Ibex-custom CSRs.",
            "allowed_controls": frontier.control_schema_hints,
            "forbidden_controls": ["debug_req_enable"],
            "control_rules": "Only use keys from allowed_controls (or {}); event_trigger_count must be 0 unless event_trigger_mode == 3. Actively explore unused_controls (with event_cycle >= 20, event_length >= 4) when targeting interrupt/controller/LSU/bus-error RTL branches.",
        },
        "unused_controls": list(frontier.unused_controls),
        "frontier": frontier.to_prompt_summary(max_modules=5, max_points=6),
        "recent_outcomes": history[-5:],
    }
    resp = llm.chat(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        role="stimulus",
    )
    return parse_llm_stimulus(resp.content, target_module=target_mod, target_bits=target_bits)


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
    return [llm_propose_asm(frontier, history, llm)]
'''
