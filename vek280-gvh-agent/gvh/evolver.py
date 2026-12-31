"""Hybrid GH v1 + GH v2 self-evolving harness optimizer with 3-gate rollback.

Combines:
- GH v1: bounded failure window W_t, function-level trace attribution, scoped
  patching, and regression-gated atomic rollback.
- GH v2: self-distillation of expensive LLM breakthroughs into zero-LLM
  parameterized RISC-V assembly generators, plus Pareto acceptance that
  explicitly rewards **code melting** (deleting saturated generators without
  regression).
"""

from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass, field
import importlib.util
import json
from pathlib import Path
import re
import tempfile
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence

from .compiler import RiscvAsmCompiler
from .harness_seed import SEED_HARNESS_SOURCE
from .llm_client import LLMClient
from .tracer import (
    FunctionTracer,
    TraceResult,
    audit_harness_source,
    count_nonempty_loc,
    extract_function_source_map,
)
from .types import (
    CoverageFrontier,
    DistillCandidate,
    EvalRecord,
    EvolutionDecision,
    FailureItem,
    Stimulus,
)


EVOLVER_SYSTEM_PROMPT = """\
You are the meta-optimizer for a self-evolving RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr)
hardware verification harness (`stimulus_harness.py`) running on AMD Versal VEK280 (Ibex PCOV).

Rules you MUST follow:
1. Prefer INCREMENTAL PATCH MODE inside a single ```python ... ``` block (so you NEVER repeat untouched functions and NEVER truncate):
   - Start with `# PATCH_MODE` on line 1.
   - Optionally list obsolete functions to delete on line 2: `# DELETE_FUNCTIONS: gen_old_a, gen_old_b`
   - Emit ONLY the new or modified top-level `def ...` functions (and optionally updated `SYSTEM_PROMPT = ...`). All other untouched functions and imports are preserved automatically!
   - (Returning a complete file is also accepted for small harnesses, but PATCH_MODE is strongly preferred.)
2. Keep the exact entry signature: `def propose_stimuli(frontier, history, budget, llm, tools) -> list[Stimulus]:`
3. Every `Stimulus.asm_code` MUST be standard RISC-V assembly (.S), NEVER C code. Hardware ABI & RV32 ISA facts: include `OBS_MAGIC` near entry; `OBS_PUT reg, slot` MUST use slot>=1 (never overwrite slot 0); use `SCRATCH_BASE` (0x00080000) for load/store data; fall through cleanly at the end (NEVER emit infinite loops like `j .`/`end: j end` and NEVER append `.section .data`/`.word` after code); default trap/IRQ handler is pre-installed at `0x100` (auto-skips faulting insn and `mret`), so NEVER leave `mtvec` unaligned (<256B) before triggering exceptions/IRQs; STRICT RV32 only (NO RV64 `*.uw` ops); for RVC ops (`c.lw`/`c.sw`/`c.sub`/`c.and`/`c.or`/`c.xor`/`c.srli`/`c.srai`/`c.andi`/`c.beqz`/`c.bnez`), ONLY use registers `x8..x15` (`s0/s1/a0..a5`); use numeric CSR addresses (e.g. `0x7c0`) for Ibex-custom CSRs.
4. NEVER introduce module-level mutable global state (no top-level dict/list/set/defaultdict/deque or `global` statements).
5. Allowed imports ONLY: collections, dataclasses, functools, gvh.types, hashlib, itertools, json, math, random, re, string, struct, textwrap, typing.
6. Self-distillation & white-box RTL cluster + control exploration: study `coverage_frontier.hot_clusters` (clustered uncovered RTL `case`/`if` blocks with point counts) AND `coverage_frontier.unused_controls`. Design parameterized zero-LLM (`used_llm=False`) Python assembly+controls generators that sweep an entire uncovered RTL cluster in batches (e.g., CSR write/read matrices saving & restoring writable CSRs and resetting `mcountinhibit` to 0 before exit; 256B-aligned `.balign 256` custom trap handlers checking low 2 bits of faulting instruction for `+2`/`+4` mepc advance and restoring `mtvec` to `0x100` before exit; interrupt/bus-error combinations with guaranteed wake paths). ALWAYS set `Stimulus.generator_name` to the exact Python function name, ALWAYS skip `seen_tags = {h.get("tag") for h in history} | set(frontier.recent_tags)`, and call `llm_propose_asm(frontier, history, llm)` when unseen zero-LLM stimuli are exhausted.
7. Failure repair: fix root causes in `failure_window` (e.g., ensure WFI has an enabled waking IRQ; restore `mtvec=0x100` and `mcountinhibit=0` before exit; fix illegal control combinations or assembly syntax issues) AND prefer growing new cluster-targeted zero-LLM generators over only tweaking parsers.
8. Code melting & size discipline: when `saturated_generators` lists generators that produced 0 new coverage across recent calls, DELETE those obsolete functions and remove their calls from `propose_stimuli` to keep `stimulus_harness.py` lean (target < 550 LOC so complete outputs never truncate).
9. Scope & budget discipline: ONLY modify functions listed in `allowed_edit_functions` (at most `max_modified_funcs`), and add AT MOST `max_added_funcs` new helper functions per evolution step (you may always DELETE obsolete ones).
"""


def extract_python_source(raw_text: str) -> str:
    """Extract candidate Python source from an evolver LLM reply.

    Matches only standalone fence lines (``^```python`` ... ``^```$``) so that
    string literals containing triple backticks inside the harness source
    (e.g., JSON fence regexes) never prematurely truncate extraction.
    """
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = text.splitlines()
    start_idx = -1
    for i, line in enumerate(lines):
        if re.match(r"^[ \t]*```(?:python|py)?[ \t]*$", line):
            start_idx = i
            break
    if start_idx != -1:
        end_idx = -1
        for j in range(len(lines) - 1, start_idx, -1):
            if re.match(r"^[ \t]*```[ \t]*$", lines[j]):
                end_idx = j
                break
        if end_idx != -1:
            return "\n".join(lines[start_idx + 1 : end_idx]).strip() + "\n"
        return "\n".join(lines[start_idx + 1 :]).strip() + "\n"
    return text + "\n"


def _node_line_span(node: ast.AST) -> tuple[int, int]:
    """Return 1-indexed inclusive (start_line, end_line) including decorators."""
    start = getattr(node, "lineno", 1)
    decs = getattr(node, "decorator_list", None) or []
    if decs:
        start = min(start, *(getattr(d, "lineno", start) for d in decs))
    end = getattr(node, "end_lineno", start)
    return int(start), int(end)


def apply_function_patch(old_source: str, candidate_text: str) -> str:
    """Merge an incremental function-level patch into ``old_source`` via AST.

    If ``candidate_text`` is already a full harness module (not marked with
    ``# PATCH_MODE`` / ``# DELETE_FUNCTIONS:`` and contains standard module
    scaffolding), returns ``candidate_text`` unchanged for 100% backward
    compatibility.
    """
    patch_src = candidate_text.replace("\r\n", "\n").replace("\r", "\n")
    delete_names: set[str] = set()
    has_patch_marker = False
    for line in patch_src.splitlines():
        s = line.strip()
        if s.startswith("# PATCH_MODE"):
            has_patch_marker = True
        m_del = re.match(r"^#\s*DELETE_FUNCTIONS\s*:\s*(.*)$", s, flags=re.I)
        if m_del:
            has_patch_marker = True
            for tok in re.split(r"[\s,]+", m_del.group(1).strip()):
                tok = tok.strip().strip("'\"")
                if tok and tok.lower() not in {"none", "null", "[]"}:
                    delete_names.add(tok)

    try:
        patch_tree = ast.parse(patch_src)
        old_tree = ast.parse(old_source)
    except SyntaxError:
        return patch_src

    old_funcs = {n.name for n in old_tree.body if isinstance(n, ast.FunctionDef)}
    patch_func_nodes = [n for n in patch_tree.body if isinstance(n, ast.FunctionDef)]
    patch_func_names = {n.name for n in patch_func_nodes}

    # Auto-detect incremental patch even if LLM omitted `# PATCH_MODE`:
    # e.g., it emitted only 1-3 helper functions (with or without `from gvh.types import`)
    # instead of rewriting the full harness. Never treat a partial snippet that drops
    # the majority of untouched helper functions as a full-file replacement unless
    # `# DELETE_FUNCTIONS` was explicitly specified.
    has_gvh_import = any(
        isinstance(n, ast.ImportFrom) and (n.module or "").startswith("gvh")
        for n in patch_tree.body
    )
    preserved_old_helpers = len((old_funcs - {"propose_stimuli", "llm_propose_asm", "parse_llm_stimulus"}) & patch_func_names)
    old_helper_count = len(old_funcs - {"propose_stimuli", "llm_propose_asm", "parse_llm_stimulus"})
    looks_partial_drop = old_helper_count >= 2 and preserved_old_helpers == 0 and len(patch_func_names) <= max(4, old_helper_count)
    if not has_patch_marker:
        if not looks_partial_drop and (
            has_gvh_import
            or ("parse_llm_stimulus" in patch_func_names and "propose_stimuli" in patch_func_names)
        ):
            return patch_src
        if not patch_func_nodes and not delete_names:
            return patch_src
        if "parse_llm_stimulus" not in old_funcs and not looks_partial_drop:
            return patch_src

    patch_lines = patch_src.splitlines()
    new_func_src: dict[str, str] = {}
    new_func_order: list[str] = []
    for fn in patch_func_nodes:
        s_ln, e_ln = _node_line_span(fn)
        new_func_src[fn.name] = "\n".join(patch_lines[s_ln - 1 : e_ln])
        new_func_order.append(fn.name)

    # Also support optional top-level SYSTEM_PROMPT update in patch mode
    new_sys_prompt_src: str | None = None
    for stmt in patch_tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SYSTEM_PROMPT" for t in stmt.targets
        ):
            s_ln, e_ln = _node_line_span(stmt)
            new_sys_prompt_src = "\n".join(patch_lines[s_ln - 1 : e_ln])

    # If a function is redefined in the patch, replacement takes precedence over deletion
    delete_names -= patch_func_names
    added_func_names = [name for name in new_func_order if name not in old_funcs]

    old_lines = old_source.replace("\r\n", "\n").splitlines()
    # Map 1-indexed start lines of replaceable/deletable old nodes
    node_actions: dict[int, tuple[int, str, str | None]] = {}
    propose_start_ln: int | None = None
    for stmt in old_tree.body:
        s_ln, e_ln = _node_line_span(stmt)
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name == "propose_stimuli":
                propose_start_ln = s_ln
            if stmt.name in delete_names:
                node_actions[s_ln] = (e_ln, "delete", None)
            elif stmt.name in new_func_src:
                node_actions[s_ln] = (e_ln, "replace", new_func_src[stmt.name])
        elif (
            new_sys_prompt_src is not None
            and isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "SYSTEM_PROMPT" for t in stmt.targets)
        ):
            node_actions[s_ln] = (e_ln, "replace", new_sys_prompt_src)

    out_chunks: list[str] = []
    inserted_added = False
    ln = 1
    total_old = len(old_lines)
    while ln <= total_old:
        if propose_start_ln is not None and ln == propose_start_ln and added_func_names and not inserted_added:
            for name in added_func_names:
                out_chunks.append("")
                out_chunks.append(new_func_src[name])
                out_chunks.append("")
            inserted_added = True
        if ln in node_actions:
            e_ln, action, replacement = node_actions[ln]
            if action == "replace" and replacement is not None:
                out_chunks.append(replacement)
            ln = e_ln + 1
            continue
        out_chunks.append(old_lines[ln - 1])
        ln += 1

    if added_func_names and not inserted_added:
        for name in added_func_names:
            out_chunks.append("")
            out_chunks.append(new_func_src[name])

    merged = "\n".join(out_chunks)
    # Collapse excessive blank lines left by deletions
    merged = re.sub(r"\n{4,}", "\n\n\n", merged).strip() + "\n"
    return merged


class LivingHarness:
    """Persists, versions, dynamically loads, and traces ``stimulus_harness.py``."""

    _load_counter: int = 0

    def __init__(self, harness_dir: str | Path, *, initial_source: str = SEED_HARNESS_SOURCE) -> None:
        self.harness_dir = Path(harness_dir)
        self.versions_dir = self.harness_dir / "versions"
        self.harness_dir.mkdir(parents=True, exist_ok=True)
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.active_path = self.harness_dir / "stimulus_harness.py"

        self.version: int = 0
        self.source: str = initial_source.replace("\r\n", "\n").strip() + "\n"
        self._module: ModuleType | None = None
        self._write_and_load(self.source, save_version=True)

    @classmethod
    def load_module_from_file(cls, path: Path) -> ModuleType:
        cls._load_counter += 1
        mod_name = f"_gvh_living_harness_{cls._load_counter}"
        spec = importlib.util.spec_from_file_location(mod_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"failed to build import spec for {path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _write_and_load(self, source: str, *, save_version: bool) -> None:
        self.active_path.write_text(source, encoding="utf-8", newline="\n")
        if save_version:
            snap = self.versions_dir / f"h_{self.version:03d}.py"
            snap.write_text(source, encoding="utf-8", newline="\n")
        self._module = self.load_module_from_file(self.active_path)
        self.source = source

    def commit_new_version(self, new_source: str) -> int:
        self.version += 1
        normalized = new_source.replace("\r\n", "\n").strip() + "\n"
        self._write_and_load(normalized, save_version=True)
        return self.version

    def invoke(
        self,
        frontier: CoverageFrontier,
        history: list[dict[str, Any]],
        budget: int,
        llm: Any,
        tools: Any,
    ) -> tuple[list[Stimulus], TraceResult]:
        assert self._module is not None
        fn = getattr(self._module, "propose_stimuli")
        tracer = FunctionTracer(str(self.active_path))
        stimuli, trace = tracer.run(fn, frontier, history, budget, llm, tools)
        if not isinstance(stimuli, list):
            raise TypeError(f"propose_stimuli must return list[Stimulus], got {type(stimuli).__name__}")
        for idx, item in enumerate(stimuli):
            if not isinstance(item, Stimulus):
                raise TypeError(f"propose_stimuli[{idx}] must be Stimulus, got {type(item).__name__}")
        return stimuli, trace


@dataclass(frozen=True)
class CandidateEvalMetrics:
    """Quantitative Gate-2 / Gate-3 comparison metrics for a harness candidate."""

    score: float
    stimuli_count: int
    compile_ok_count: int
    regression_failures: int
    llm_calls: int
    estimated_new_points: int
    details: dict[str, Any] = field(default_factory=dict)


CandidateEvaluator = Callable[
    [ModuleType, Path, CoverageFrontier, list[dict[str, Any]], Sequence[FailureItem]],
    CandidateEvalMetrics,
]


@dataclass
class EvolverConfig:
    """Tunables controlling evolution triggers, scoping, and Pareto acceptance."""

    failure_window_size: int = 8
    failure_trigger_threshold: int = 2
    failure_ttl_rounds: int = 3
    max_consecutive_repair_attempts: int = 1
    timeout_triggers_immediately: bool = True
    distill_min_new_points: int = 3
    stall_trigger_threshold: int = 3
    saturation_zero_gain_calls: int = 3
    max_modified_funcs: int = 4
    max_added_funcs: int = 6
    allow_delete: bool = True
    enforce_traced_scope: bool = True
    min_rounds_between_evolutions: int = 1


LiveTiebreakEvaluator = Callable[[ModuleType, Sequence[str], CoverageFrontier], int]


_GATE2_PARSER_REPLAY_SAMPLES: tuple[str, ...] = (
    '```json\n{"tag": "replay_alu", "controls": {}, "asm": "OBS_MAGIC\\naddi a0, zero, 1\\nOBS_PUT a0, 1\\n"}\n```',
    '{"tag": "replay_irq", "controls": {"irq_timer_enable": 1, "event_cycle": 24, "event_length": 4}, "asm": "OBS_MAGIC\\nWAIT_NOPS 8\\n"}',
    'Here is the stimulus:\n```json\n{"tag": "replay_csr", "controls": {}, "asm": "OBS_MAGIC\\ncsrr a0, mvendorid\\nOBS_PUT a0, 1\\n"}\n```',
)


class _GateNoopLLM:
    """Zero-cost deterministic LLM stub used during Gate-2 dry-run replay.

    Counts how many times a candidate harness still falls back to an LLM call
    without incurring real network requests or polluting the main usage ledger.
    """

    def __init__(self) -> None:
        self.calls: int = 0

    def chat(self, messages: Sequence[Mapping[str, str]], **kwargs: Any) -> Any:
        del messages, kwargs
        self.calls += 1

        class _StubResp:
            content = '{"tag": "gate_stub", "controls": {}, "asm": "OBS_MAGIC\\naddi a0, zero, 1\\nOBS_PUT a0, 1\\n"}'
            model = "gate-stub"
            prompt_tokens = 0
            completion_tokens = 0
            total_tokens = 0
            elapsed_s = 0.0

        return _StubResp()


def make_static_dryrun_evaluator(
    compiler: RiscvAsmCompiler,
    control_validator: Callable[[Mapping[str, int]], None],
    tools: Any,
    *,
    budget: int = 4,
) -> CandidateEvaluator:
    """Default Gate-2 evaluator safe for real hardware (no extra FPGA/LLM cost).

    Runs ``propose_stimuli`` on the current frontier with a counting stub LLM,
    compiles every emitted RISC-V ``.S`` stimulus, validates every control dict
    against the frozen hardware ABI, and checks whether known failure patterns
    (e.g., WFI without interrupt wake) are eliminated.
    """

    def _evaluate(
        module: ModuleType,
        _mod_path: Path,
        frontier: CoverageFrontier,
        history: list[dict[str, Any]],
        failures: Sequence[FailureItem],
    ) -> CandidateEvalMetrics:
        stub_llm = _GateNoopLLM()
        fn = getattr(module, "propose_stimuli")
        seen_tags = {str(h.get("tag", "")) for h in history if h.get("tag")} | set(frontier.recent_tags)
        try:
            stimuli = fn(frontier, list(history[-128:]), budget, stub_llm, tools)
        except Exception as exc:
            return CandidateEvalMetrics(
                score=-1e6,
                stimuli_count=0,
                compile_ok_count=0,
                regression_failures=999,
                llm_calls=stub_llm.calls,
                estimated_new_points=0,
                details={"runtime_error": str(exc)},
            )
        if not isinstance(stimuli, list) or not stimuli:
            return CandidateEvalMetrics(
                score=-1e5,
                stimuli_count=0,
                compile_ok_count=0,
                regression_failures=1,
                llm_calls=stub_llm.calls,
                estimated_new_points=0,
                details={"error": "empty_or_invalid_stimuli"},
            )

        compile_ok = 0
        reg_fail = 0
        zero_llm_valid = 0
        dup_zero_llm = 0
        wfi_risk = 0
        batch_tags: set[str] = set()
        unused_ctrl_set = set(frontier.unused_controls)
        activated_unused_ctrls: set[str] = set()
        distinct_zero_llm_gens: set[str] = set()
        top_gap_mods = {g.module_name for g in frontier.top_module_gaps[:4] if g.uncovered > 0}
        hit_gap_mods: set[str] = set()
        for s in stimuli:
            if not isinstance(s, Stimulus):
                reg_fail += 1
                continue
            try:
                control_validator(s.controls)
            except Exception:
                reg_fail += 1
                continue
            cres = compiler.compile(s.asm_code)
            if not cres.ok:
                reg_fail += 1
                continue
            compile_ok += 1
            if not s.used_llm:
                if s.tag in seen_tags or s.tag in batch_tags:
                    dup_zero_llm += 1
                else:
                    zero_llm_valid += 1
                    batch_tags.add(s.tag)
                    if s.generator_name:
                        distinct_zero_llm_gens.add(s.generator_name)
                    if s.target_module in top_gap_mods:
                        hit_gap_mods.add(s.target_module)
            for ck, cv in s.controls.items():
                if ck in unused_ctrl_set and int(cv) != 0:
                    activated_unused_ctrls.add(ck)
            # Detect unguarded WFI (timeout hazard from failure window)
            if re.search(r"\bwfi\b", s.asm_code, flags=re.I):
                irq_on = any(
                    int(s.controls.get(k, 0)) > 0
                    for k in (
                        "irq_software_enable",
                        "irq_timer_enable",
                        "irq_external_enable",
                        "irq_fast_enable",
                        "irq_nm_enable",
                    )
                )
                if not irq_on:
                    wfi_risk += 1
                    reg_fail += 1

        # Exercise `parse_llm_stimulus` with rotating fixed LLM reply samples so
        # parser edits are genuinely verified instead of silently bypassed.
        parser_fn = getattr(module, "parse_llm_stimulus", None)
        parser_ok = 0
        if callable(parser_fn):
            sample_idx = frontier.round_index % len(_GATE2_PARSER_REPLAY_SAMPLES)
            sample_raw = _GATE2_PARSER_REPLAY_SAMPLES[sample_idx]
            try:
                parsed_stim = parser_fn(sample_raw)
                if isinstance(parsed_stim, Stimulus) and parsed_stim.asm_code.strip():
                    control_validator(parsed_stim.controls)
                    pcres = compiler.compile(parsed_stim.asm_code)
                    if pcres.ok:
                        parser_ok = 1
                    else:
                        reg_fail += 1
                else:
                    reg_fail += 1
            except Exception:
                reg_fail += 1

        # Probe any helper generator functions directly (up to 2 unseen samples each)
        # so newly grown generators queued behind older ones still get scored fairly
        # without hitting the budget=4 saturation ceiling.
        extra_gen_targets: set[str] = set()
        extra_unused_ctrls: set[str] = set()
        extra_gen_valid = 0
        seen_all = set(seen_tags) | batch_tags
        for gname, gobj in sorted(vars(module).items()):
            if not (callable(gobj) and gname.startswith("gen_")):
                continue
            try:
                produced = gobj()
            except TypeError:
                continue
            except Exception:
                reg_fail += 1
                continue
            if not isinstance(produced, list):
                continue
            checked = 0
            for ps in produced:
                if checked >= 2 or not isinstance(ps, Stimulus):
                    break
                if ps.tag in seen_all:
                    continue
                checked += 1
                try:
                    control_validator(ps.controls)
                except Exception:
                    reg_fail += 1
                    continue
                pcres = compiler.compile(ps.asm_code)
                if not pcres.ok:
                    reg_fail += 1
                    continue
                extra_gen_valid += 1
                if ps.target_module in top_gap_mods:
                    extra_gen_targets.add(ps.target_module)
                for ck, cv in ps.controls.items():
                    if ck in unused_ctrl_set and int(cv) != 0:
                        extra_unused_ctrls.add(ck)

        # Also probe any sanitizer/guard helper if present against prior failure items
        fixed_failures = 0
        for f in failures:
            if f.failure_kind == "dut_timeout" and wfi_risk == 0:
                fixed_failures += 1

        all_activated_ctrls = activated_unused_ctrls | extra_unused_ctrls
        all_hit_gap_mods = hit_gap_mods | extra_gen_targets
        novel_compile_ok = compile_ok - dup_zero_llm
        score = (
            novel_compile_ok * 2.0
            + zero_llm_valid * 3.0
            + fixed_failures * 4.0
            + len(all_activated_ctrls) * 1.5
            + len(distinct_zero_llm_gens) * 0.75
            + len(all_hit_gap_mods) * 0.75
            + min(extra_gen_valid, 8) * 0.5
            + parser_ok * 0.5
            - dup_zero_llm * 2.0
            - reg_fail * 20.0
            - stub_llm.calls * 1.5
        )
        return CandidateEvalMetrics(
            score=score,
            stimuli_count=len(stimuli),
            compile_ok_count=compile_ok,
            regression_failures=reg_fail,
            llm_calls=stub_llm.calls,
            estimated_new_points=zero_llm_valid + extra_gen_valid,
            details={
                "wfi_risk": wfi_risk,
                "zero_llm_valid": zero_llm_valid,
                "dup_zero_llm": dup_zero_llm,
                "activated_unused_ctrls": sorted(all_activated_ctrls),
                "distinct_zero_llm_gens": sorted(distinct_zero_llm_gens),
                "extra_gen_valid": extra_gen_valid,
                "parser_ok": parser_ok,
            },
        )

    return _evaluate


class HarnessEvolver:
    """Manages failure windows, distillation queues, and gated h_t -> h_{t+1} evolution."""

    def __init__(
        self,
        harness: LivingHarness,
        llm: LLMClient,
        evaluator: CandidateEvaluator,
        *,
        config: EvolverConfig | None = None,
        live_tiebreak_evaluator: LiveTiebreakEvaluator | None = None,
    ) -> None:
        self.harness = harness
        self.llm = llm
        self.evaluator = evaluator
        self.config = config or EvolverConfig()
        self.live_tiebreak_evaluator = live_tiebreak_evaluator

        self.failure_window: deque[FailureItem] = deque(maxlen=self.config.failure_window_size)
        self.distill_queue: deque[DistillCandidate] = deque(maxlen=6)
        self.generator_zero_streak: dict[str, int] = {}
        self.generator_total_hits: dict[str, int] = {}
        self.last_evolve_round: int = -999
        self.consecutive_repair_attempts: int = 0
        self.decisions: list[EvolutionDecision] = []

    def observe_record(self, rec: EvalRecord) -> None:
        """Update failure window, LLM self-distillation queue, and generator saturation."""
        gname = rec.generator_name or "unknown"
        if rec.new_points > 0:
            self.generator_zero_streak[gname] = 0
            self.generator_total_hits[gname] = self.generator_total_hits.get(gname, 0) + rec.new_points
        else:
            self.generator_zero_streak[gname] = self.generator_zero_streak.get(gname, 0) + 1

        if rec.failure_kind in {"compile_error", "control_error", "dut_timeout", "oracle_fail", "hardware_error"}:
            self.failure_window.append(
                FailureItem(
                    round_index=rec.round_index,
                    failure_kind=rec.failure_kind,
                    failure_detail=rec.failure_detail,
                    generator_name=gname,
                    traced_functions=rec.traced_functions,
                    tag=rec.tag,
                    controls=dict(rec.controls),
                    asm_snippet="\n".join(rec.asm_code.splitlines()[:24]),
                    target_module=rec.target_module,
                )
            )

        if rec.used_llm and rec.oracle_passed and rec.new_points >= self.config.distill_min_new_points:
            self.distill_queue.append(
                DistillCandidate(
                    round_index=rec.round_index,
                    tag=rec.tag,
                    target_module=rec.target_module,
                    new_points=rec.new_points,
                    newly_hit_bits=rec.newly_hit_bits,
                    controls=dict(rec.controls),
                    asm_code=rec.asm_code,
                    llm_tokens=rec.llm_tokens_delta,
                )
            )

    @staticmethod
    def _match_existing_func(gname: str, existing_funcs: set[str]) -> str | None:
        for cand in (gname, f"_{gname}", gname.lstrip("_")):
            if cand and cand in existing_funcs:
                return cand
        return None

    def saturated_generators(self) -> list[str]:
        """Return non-entry helper generators stuck at 0 new points (code-melting candidates)."""
        existing_funcs = set(extract_function_source_map(self.harness.source).keys())
        protected = {"propose_stimuli", "llm_propose_asm", "parse_llm_stimulus"}
        out: list[str] = []
        seen: set[str] = set()
        for gname, streak in sorted(self.generator_zero_streak.items()):
            if streak < self.config.saturation_zero_gain_calls:
                continue
            matched = self._match_existing_func(gname, existing_funcs)
            if matched and matched not in protected and matched not in seen:
                seen.add(matched)
                out.append(matched)
        return out

    def _prune_stale_failures(self, round_index: int) -> None:
        ttl = self.config.failure_ttl_rounds
        if ttl <= 0:
            return
        fresh = [f for f in self.failure_window if (round_index - f.round_index) <= ttl]
        if len(fresh) != len(self.failure_window):
            self.failure_window.clear()
            self.failure_window.extend(fresh)

    def check_trigger(self, round_index: int, zero_gain_streak: int) -> str:
        """Return non-empty trigger reason if an evolution pass should run now."""
        if round_index - self.last_evolve_round < self.config.min_rounds_between_evolutions:
            return ""
        self._prune_stale_failures(round_index)
        can_repair = self.consecutive_repair_attempts < self.config.max_consecutive_repair_attempts
        if can_repair and self.config.timeout_triggers_immediately and any(
            f.failure_kind == "dut_timeout" for f in self.failure_window
        ):
            return "dut_timeout_repair"
        if can_repair and len(self.failure_window) >= self.config.failure_trigger_threshold:
            return f"failure_window({len(self.failure_window)})"
        if len(self.distill_queue) > 0:
            return f"llm_distill({len(self.distill_queue)})"
        sat = self.saturated_generators()
        if sat:
            return f"code_melting({','.join(sat)})"
        if zero_gain_streak >= self.config.stall_trigger_threshold:
            return f"zero_gain_stall({zero_gain_streak})"
        return ""

    def _compute_allowed_edit_funcs(self, saturated: Sequence[str], trigger_reason: str = "") -> set[str] | None:
        if not self.config.enforce_traced_scope:
            return None
        existing = set(extract_function_source_map(self.harness.source).keys())
        allowed: set[str] = {"propose_stimuli", "llm_propose_asm", "parse_llm_stimulus"}
        for f in self.failure_window:
            allowed.update(f.traced_functions)
            if f.generator_name:
                matched = self._match_existing_func(f.generator_name, existing)
                allowed.add(matched or f.generator_name)
        allowed.update(saturated)
        # During distillation, stall, or code melting, allow editing the LLM proposer wrapper
        # and any helper generator that has stalled for >=2 calls.
        if self.distill_queue or "zero_gain_stall" in trigger_reason or "code_melting" in trigger_reason:
            allowed.add("llm_propose_asm")
            for gname, streak in self.generator_zero_streak.items():
                if streak >= 2:
                    matched = self._match_existing_func(gname, existing)
                    if matched:
                        allowed.add(matched)
        return allowed & existing if existing else allowed

    def _build_diagnostic_prompt(
        self,
        trigger_reason: str,
        frontier: CoverageFrontier,
        saturated: Sequence[str],
        allowed_funcs: set[str] | None,
    ) -> str:
        func_map = extract_function_source_map(self.harness.source)
        implicated = sorted(allowed_funcs) if allowed_funcs is not None else sorted(func_map.keys())
        payload = {
            "trigger_reason": trigger_reason,
            "current_version": self.harness.version,
            "current_loc": count_nonempty_loc(self.harness.source),
            "allowed_edit_functions": implicated,
            "max_modified_funcs": self.config.max_modified_funcs,
            "max_added_funcs": self.config.max_added_funcs,
            "saturated_generators_to_delete": list(saturated),
            "failure_window": [
                {
                    "round": f.round_index,
                    "kind": f.failure_kind,
                    "detail": f.failure_detail,
                    "generator": f.generator_name,
                    "traced_functions": list(f.traced_functions),
                    "controls": f.controls,
                    "asm_snippet": f.asm_snippet,
                }
                for f in list(self.failure_window)[-6:]
            ],
            "distill_candidates": [
                {
                    "round": d.round_index,
                    "tag": d.tag,
                    "target_module": d.target_module,
                    "new_points": d.new_points,
                    "newly_hit_bits": list(d.newly_hit_bits[:12]),
                    "controls": d.controls,
                    "asm_code": d.asm_code,
                    "llm_tokens": d.llm_tokens,
                }
                for d in list(self.distill_queue)[-3:]
            ],
            "coverage_frontier": frontier.to_prompt_summary(max_modules=6, max_points=8),
        }
        cur_lines = self.harness.source.splitlines()
        if len(cur_lines) <= 220:
            code_section = f"## Current `stimulus_harness.py`\n```python\n{self.harness.source}```\n"
        else:
            editable_blocks: list[str] = []
            untouched_summaries: list[str] = []
            for fname, fsrc in func_map.items():
                if fname in implicated:
                    editable_blocks.append(fsrc.rstrip())
                else:
                    first_sig = fsrc.splitlines()[0] if fsrc else f"def {fname}(...):"
                    untouched_summaries.append(f"- `{first_sig}`")
            code_section = (
                "## Untouched Helper Functions (preserved automatically in `# PATCH_MODE`)\n"
                + ("\n".join(untouched_summaries) if untouched_summaries else "(none)")
                + "\n\n## Editable Functions (full source)\n```python\n"
                + "\n\n\n".join(editable_blocks)
                + "\n```\n"
            )
        # Place slowly-changing harness source BEFORE per-round dynamic diagnostics
        # so LLM prompt KV-cache can reuse the long code prefix across rounds.
        return (
            code_section
            + "\n## Evolution Diagnostic Package\n"
            f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```\n"
        )

    def maybe_evolve(
        self,
        *,
        round_index: int,
        frontier: CoverageFrontier,
        history: list[dict[str, Any]],
        zero_gain_streak: int,
        force_reason: str = "",
    ) -> EvolutionDecision:
        """Check trigger and, if fired, run proposal -> 3-gate verification -> commit/rollback."""
        trigger_reason = force_reason or self.check_trigger(round_index, zero_gain_streak)
        version_before = self.harness.version
        loc_before = count_nonempty_loc(self.harness.source)
        if not trigger_reason:
            return EvolutionDecision(
                round_index=round_index,
                attempted=False,
                accepted=False,
                reason="no_trigger",
                trigger_reason="",
                version_before=version_before,
                version_after=version_before,
                loc_before=loc_before,
                loc_after=loc_before,
            )

        self.last_evolve_round = round_index
        saturated = self.saturated_generators()
        allowed_funcs = self._compute_allowed_edit_funcs(saturated, trigger_reason=trigger_reason)
        prompt = self._build_diagnostic_prompt(trigger_reason, frontier, saturated, allowed_funcs)

        resp = self.llm.chat(
            [
                {"role": "system", "content": EVOLVER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            role="evolver",
        )
        raw_candidate = extract_python_source(resp.content)
        candidate_src = apply_function_patch(self.harness.source, raw_candidate)

        is_repair_trigger = trigger_reason == "dut_timeout_repair" or trigger_reason.startswith("failure_window")

        # Gate 1: AST static safety, hygiene (no mutable globals), and scoped diff audit
        audit = audit_harness_source(
            self.harness.source,
            candidate_src,
            allowed_edit_funcs=allowed_funcs,
            max_modified_funcs=self.config.max_modified_funcs,
            max_added_funcs=self.config.max_added_funcs,
            allow_delete=self.config.allow_delete,
        )
        if not audit.ok:
            if is_repair_trigger:
                self.consecutive_repair_attempts += 1
                self.failure_window.clear()
            else:
                self.consecutive_repair_attempts = 0
            decision = EvolutionDecision(
                round_index=round_index,
                attempted=True,
                accepted=False,
                reason="gate1_ast_audit_rejected",
                trigger_reason=trigger_reason,
                version_before=version_before,
                version_after=version_before,
                loc_before=audit.loc_before,
                loc_after=audit.loc_after,
                added_functions=audit.added_functions,
                modified_functions=audit.modified_functions,
                deleted_functions=audit.deleted_functions,
                audit_errors=audit.errors,
                rolled_back=True,
            )
            self.decisions.append(decision)
            return decision

        # No-op check
        if not audit.added_functions and not audit.modified_functions and not audit.deleted_functions:
            if is_repair_trigger:
                self.consecutive_repair_attempts += 1
                self.failure_window.clear()
            else:
                self.consecutive_repair_attempts = 0
            decision = EvolutionDecision(
                round_index=round_index,
                attempted=True,
                accepted=False,
                reason="no_structural_change",
                trigger_reason=trigger_reason,
                version_before=version_before,
                version_after=version_before,
                loc_before=audit.loc_before,
                loc_after=audit.loc_after,
                rolled_back=False,
            )
            self.decisions.append(decision)
            return decision

        is_repair_trigger = trigger_reason == "dut_timeout_repair" or trigger_reason.startswith("failure_window")

        # Gate 2: Baseline vs Candidate isolated regression & execution evaluation
        failures_snapshot = tuple(self.failure_window)
        assert self.harness._module is not None
        baseline_metrics = self.evaluator(
            self.harness._module,
            self.harness.active_path,
            frontier,
            history,
            failures_snapshot,
        )

        live_tiebreak_pts = 0
        try:
            with tempfile.TemporaryDirectory(prefix="gvh_cand_") as tmp_dir:
                cand_path = Path(tmp_dir) / "stimulus_harness.py"
                cand_path.write_text(candidate_src, encoding="utf-8", newline="\n")
                cand_mod = LivingHarness.load_module_from_file(cand_path)
                cand_metrics = self.evaluator(
                    cand_mod,
                    cand_path,
                    frontier,
                    history,
                    failures_snapshot,
                )
                # Gate 3 live tie-break: when static score ties with 0 extra regression
                # failures and new generator(s) were added, run a quick 1-2 stimuli
                # real-hardware probe instead of blindly rolling back.
                if (
                    self.live_tiebreak_evaluator is not None
                    and cand_metrics.stimuli_count > 0
                    and cand_metrics.compile_ok_count > 0
                    and cand_metrics.regression_failures <= baseline_metrics.regression_failures
                    and abs(cand_metrics.score - baseline_metrics.score) <= 1e-6
                    and len(audit.deleted_functions) == 0
                    and audit.loc_after >= audit.loc_before
                    and any(fn.startswith("gen_") for fn in audit.added_functions)
                ):
                    live_tiebreak_pts = int(
                        self.live_tiebreak_evaluator(cand_mod, audit.added_functions, frontier)
                    )
        except Exception as exc:
            if is_repair_trigger:
                self.consecutive_repair_attempts += 1
                self.failure_window.clear()
            else:
                self.consecutive_repair_attempts = 0
            decision = EvolutionDecision(
                round_index=round_index,
                attempted=True,
                accepted=False,
                reason=f"gate2_load_or_eval_error:{exc}",
                trigger_reason=trigger_reason,
                version_before=version_before,
                version_after=version_before,
                loc_before=audit.loc_before,
                loc_after=audit.loc_after,
                added_functions=audit.added_functions,
                modified_functions=audit.modified_functions,
                deleted_functions=audit.deleted_functions,
                regression_before_score=baseline_metrics.score,
                regression_after_score=-1e6,
                rolled_back=True,
            )
            self.decisions.append(decision)
            return decision

        # Gate 3: Pareto acceptance with explicit code-melting reward (GH v2)
        if cand_metrics.stimuli_count == 0 or cand_metrics.compile_ok_count == 0:
            accepted = False
            reason = "gate3_no_compilable_stimuli"
        elif cand_metrics.regression_failures > baseline_metrics.regression_failures:
            accepted = False
            reason = (
                f"gate3_regression_rejected(failures {baseline_metrics.regression_failures}"
                f"->{cand_metrics.regression_failures})"
            )
        elif cand_metrics.score > baseline_metrics.score + 1e-6:
            accepted = True
            reason = "gate3_accepted_score_improved"
        elif (
            cand_metrics.score >= baseline_metrics.score - 1e-6
            and (len(audit.deleted_functions) > 0 or audit.loc_after < audit.loc_before)
        ):
            accepted = True
            reason = "gate3_accepted_code_melting_pareto"
        elif live_tiebreak_pts > 0:
            accepted = True
            reason = f"gate3_accepted_live_tiebreak(+{live_tiebreak_pts}pts)"
        else:
            accepted = False
            reason = (
                f"gate3_no_improvement(score {baseline_metrics.score:.2f}->{cand_metrics.score:.2f}, "
                f"loc {audit.loc_before}->{audit.loc_after})"
            )

        if accepted:
            new_ver = self.harness.commit_new_version(candidate_src)
            # Clear consumed queues so solved items do not re-trigger immediately
            self.failure_window.clear()
            self.distill_queue.clear()
            self.consecutive_repair_attempts = 0
            for del_fn in audit.deleted_functions:
                self.generator_zero_streak.pop(del_fn, None)
                self.generator_zero_streak.pop(del_fn.lstrip("_"), None)
            decision = EvolutionDecision(
                round_index=round_index,
                attempted=True,
                accepted=True,
                reason=reason,
                trigger_reason=trigger_reason,
                version_before=version_before,
                version_after=new_ver,
                loc_before=audit.loc_before,
                loc_after=audit.loc_after,
                added_functions=audit.added_functions,
                modified_functions=audit.modified_functions,
                deleted_functions=audit.deleted_functions,
                regression_before_score=baseline_metrics.score,
                regression_after_score=cand_metrics.score,
                rolled_back=False,
            )
        else:
            # On rejected repair attempt, clear consumed stale failures and advance
            # counter so subsequent rounds break out of repair loops.
            if is_repair_trigger:
                self.consecutive_repair_attempts += 1
                self.failure_window.clear()
            else:
                self.consecutive_repair_attempts = 0
            decision = EvolutionDecision(
                round_index=round_index,
                attempted=True,
                accepted=False,
                reason=reason,
                trigger_reason=trigger_reason,
                version_before=version_before,
                version_after=version_before,
                loc_before=audit.loc_before,
                loc_after=audit.loc_after,
                added_functions=audit.added_functions,
                modified_functions=audit.modified_functions,
                deleted_functions=audit.deleted_functions,
                regression_before_score=baseline_metrics.score,
                regression_after_score=cand_metrics.score,
                rolled_back=True,
            )
        self.decisions.append(decision)
        return decision
