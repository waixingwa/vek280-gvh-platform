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
    "(4) In `controls`, ONLY use keys from `allowed_controls` (or empty `{}`); never enable debug_req_enable. "
    "(5) Keep asm concise (30-120 lines) and escape newlines as `\\n` inside the JSON string so the JSON is always valid and complete."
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
    user_payload = {
        "frontier": frontier.to_prompt_summary(max_modules=5, max_points=6),
        "recent_outcomes": history[-5:],
        "constraints": {
            "language": "standard RISC-V assembly (.S) only, NO C",
            "entry_address": "0x200 (_start: already provided by prologue; do NOT emit _start:)",
            "macros": ["OBS_MAGIC (writes slot 0)", "OBS_PUT reg, slot (slot 1..15 ONLY; never slot 0)", "WAIT_NOPS count"],
            "memory_and_termination": "Use SCRATCH_BASE (0x00080000..0x000800BF) for load/store data. Fall through cleanly at end (hardware appends TERMINATOR). NEVER write infinite loops (j end) and NEVER append .section .data after code.",
            "rv32_isa_facts": "Strict RV32 only (NO RV64 *.uw ops like add.uw/slli.uw). For RVC ops (c.lw/c.sw/c.sub/c.and/c.or/c.xor/c.srli/c.srai/c.andi/c.beqz/c.bnez), ONLY use x8..x15 (s0-s1, a0-a5). Use numeric addresses (e.g. 0x7c0) for Ibex-custom CSRs.",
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
