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
1. Return the COMPLETE updated Python source of `stimulus_harness.py` inside a single ```python ... ``` block.
2. Keep the exact entry signature: `def propose_stimuli(frontier, history, budget, llm, tools) -> list[Stimulus]:`
3. Every `Stimulus.asm_code` MUST be standard RISC-V assembly (.S), NEVER C code. Hardware ABI & RV32 ISA facts: include `OBS_MAGIC` near entry; `OBS_PUT reg, slot` MUST use slot>=1 (never overwrite slot 0); use `SCRATCH_BASE` (0x00080000) for load/store data; fall through cleanly at the end (NEVER emit infinite loops like `j .`/`end: j end` and NEVER append `.section .data`/`.word` after code); STRICT RV32 only (NO RV64 `*.uw` ops); for RVC ops (`c.lw`/`c.sw`/`c.sub`/`c.and`/`c.or`/`c.xor`/`c.srli`/`c.srai`/`c.andi`/`c.beqz`/`c.bnez`), ONLY use registers `x8..x15` (`s0/s1/a0..a5`); use numeric CSR addresses (e.g. `0x7c0`) for Ibex-custom CSRs.
4. NEVER introduce module-level mutable global state (no top-level dict/list/set/defaultdict/deque or `global` statements).
5. Allowed imports ONLY: collections, dataclasses, functools, gvh.types, hashlib, itertools, json, math, random, re, string, struct, textwrap, typing.
6. Self-distillation: when `distill_candidates` shows an expensive LLM win on a parametric pattern (e.g., irq_fast[0..14], CSR matrices, ALU/bitmanip op sweeps), generalize it into a clean, zero-LLM (`used_llm=False`) Python assembly generator function so subsequent rounds sweep the family in batches without calling the LLM. ALWAYS set `Stimulus.generator_name` to the exact Python function name, ALWAYS inspect `seen_tags = {h.get("tag") for h in history} | set(frontier.recent_tags)` to skip already-executed tags (never replay identical stimuli!), and when no unseen zero-LLM stimuli remain (or budget remains), call `llm_propose_asm(frontier, history, llm)` so exploration never starves.
7. Failure repair: fix root causes in `failure_window` (e.g., add WFI timing guardrails ensuring an enabled interrupt wakes WFI before timeout; fix illegal control combinations or assembly syntax issues) AND add 1-2 clean zero-LLM generators targeting top uncovered modules if none are active yet.
8. Code melting: when `saturated_generators` lists generators that produced 0 new coverage across recent calls, DELETE those obsolete functions and remove their calls from `propose_stimuli` to keep the harness lean.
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
    timeout_triggers_immediately: bool = True
    distill_min_new_points: int = 3
    stall_trigger_threshold: int = 3
    saturation_zero_gain_calls: int = 3
    max_modified_funcs: int = 4
    max_added_funcs: int = 6
    allow_delete: bool = True
    enforce_traced_scope: bool = True
    min_rounds_between_evolutions: int = 1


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

        # Also probe any sanitizer/guard helper if present against prior failure items
        fixed_failures = 0
        for f in failures:
            if f.failure_kind == "dut_timeout" and wfi_risk == 0:
                fixed_failures += 1

        novel_compile_ok = compile_ok - dup_zero_llm
        score = (
            novel_compile_ok * 2.0
            + zero_llm_valid * 3.0
            + fixed_failures * 4.0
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
            estimated_new_points=zero_llm_valid,
            details={"wfi_risk": wfi_risk, "zero_llm_valid": zero_llm_valid, "dup_zero_llm": dup_zero_llm},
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
    ) -> None:
        self.harness = harness
        self.llm = llm
        self.evaluator = evaluator
        self.config = config or EvolverConfig()

        self.failure_window: deque[FailureItem] = deque(maxlen=self.config.failure_window_size)
        self.distill_queue: deque[DistillCandidate] = deque(maxlen=6)
        self.generator_zero_streak: dict[str, int] = {}
        self.generator_total_hits: dict[str, int] = {}
        self.last_evolve_round: int = -999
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

    def check_trigger(self, round_index: int, zero_gain_streak: int) -> str:
        """Return non-empty trigger reason if an evolution pass should run now."""
        if round_index - self.last_evolve_round < self.config.min_rounds_between_evolutions:
            return ""
        if self.config.timeout_triggers_immediately and any(
            f.failure_kind == "dut_timeout" for f in self.failure_window
        ):
            return "dut_timeout_repair"
        if len(self.failure_window) >= self.config.failure_trigger_threshold:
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
        return (
            "## Evolution Diagnostic Package\n"
            f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```\n\n"
            "## Current `stimulus_harness.py`\n"
            f"```python\n{self.harness.source}```\n"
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
        candidate_src = extract_python_source(resp.content)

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
        except Exception as exc:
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
