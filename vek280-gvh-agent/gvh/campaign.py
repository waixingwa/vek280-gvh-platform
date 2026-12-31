#!/usr/bin/env python3
"""Main VEK280 Growing Verification Harness (GVH Stage 1) closed-loop campaign.

Connects seamlessly to the frozen ``vek280-native-jtag`` Layer-0 base
(``Vek280Runner`` with default JTAG transport and preserved XDMA transport)
without modifying any file inside ``vek280-native-jtag``.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import random
import sys
import time
from typing import Any, Callable, Mapping, Protocol, Sequence

from .compiler import (
    DEFAULT_MABI,
    DEFAULT_MARCH,
    GccRiscvAsmCompiler,
    OBSERVATION_MAGIC,
    RiscvAsmCompiler,
    SimulatedAsmCompiler,
)
from .evolver import (
    CandidateEvaluator,
    EvolverConfig,
    HarnessEvolver,
    LivingHarness,
    make_static_dryrun_evaluator,
)
from .harness_seed import SEED_HARNESS_SOURCE
from .llm_client import LLMClient, LLMClientError, LLMConfig, OpenAICompatibleClient
from .rtl_slicer import DEFAULT_CONTROL_HINTS, RtlSlicer
from .types import CoverageFrontier, EvalRecord, EvolutionDecision, OracleVerdict, Stimulus


def _resolve_base_jtag_repo(explicit: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_dir = os.environ.get("VEK280_NATIVE_JTAG_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    here = Path(__file__).resolve()
    # Prefer bundled ./host/ inside vek280-gvh-agent, with sibling fallback
    candidates.append(here.parents[1])
    candidates.append(here.parents[2] / "vek280-native-jtag")
    for cand in candidates:
        if (cand / "host" / "vek280_runner.py").is_file():
            return cand
    return None


def import_vek280_host(base_jtag_repo: str | Path | None = None) -> Any:
    """Import the frozen ``vek280-native-jtag/host`` package read-only."""
    repo = _resolve_base_jtag_repo(base_jtag_repo)
    if repo is not None:
        repo_str = str(repo)
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
    import host as vek280_host  # type: ignore[import-not-found]

    return vek280_host


def merge_bitmaps_local(union_bitmap: bytes, new_bitmap: bytes, *, total_points: int = 1168) -> tuple[bytes, tuple[int, ...]]:
    """Bitwise-OR ``new_bitmap`` into ``union_bitmap`` and return (merged, newly_hit_bit_indices)."""
    width = (total_points + 7) // 8
    a = bytearray(union_bitmap[:width]) + bytearray(max(0, width - len(union_bitmap)))
    b = bytes(new_bitmap[:width]) + bytes(max(0, width - len(new_bitmap)))
    newly_hit: list[int] = []
    for byte_idx in range(width):
        diff = b[byte_idx] & (~a[byte_idx] & 0xFF)
        if diff:
            a[byte_idx] |= diff
            for bit_off in range(8):
                if diff & (1 << bit_off):
                    bit = byte_idx * 8 + bit_off
                    if bit < total_points:
                        newly_hit.append(bit)
    return bytes(a), tuple(newly_hit)


class ExecutionBackend(Protocol):
    """Minimal Layer-0 runner contract natively satisfied by ``Vek280Runner``."""

    def run_program(
        self,
        testcase_words: Sequence[int],
        *,
        controls: Mapping[str, Any] | None = None,
        run_seq: int = 0,
    ) -> Any: ...


ReferenceOracleHook = Callable[[Stimulus, Sequence[int], Any], OracleVerdict]


def default_hardware_oracle(
    stimulus: Stimulus,
    _words: Sequence[int],
    run_result: Any,
    *,
    require_magic: bool = True,
) -> OracleVerdict:
    """Stage-1 zero-dependency oracle: normal termination + OBS_MAGIC + event sanity."""
    resp = run_result.response
    checks: dict[str, bool] = {
        "runner_accepted": bool(run_result.accepted),
        "status_normal": resp.status in {1, 2},
        "no_response_error": resp.error == 0,
    }
    obs0 = resp.observation[0] if resp.observation else 0
    checks["obs_magic_ok"] = (obs0 == OBSERVATION_MAGIC) if require_magic else True

    if not checks["runner_accepted"]:
        return OracleVerdict(
            passed=False,
            reason=run_result.reject_reason or f"status:{resp.status_name}",
            checks=checks,
        )
    if not checks["obs_magic_ok"]:
        return OracleVerdict(
            passed=False,
            reason=f"obs_magic_mismatch:0x{obs0:08x}!=0x{OBSERVATION_MAGIC:08x}",
            checks=checks,
        )

    # Soft event-observation diagnostics (do not reject valid non-event tests)
    readback = getattr(run_result, "csr_readback", {}) or {}
    irq_req = any(
        int(stimulus.controls.get(k, 0)) > 0
        for k in (
            "irq_software_enable",
            "irq_timer_enable",
            "irq_external_enable",
            "irq_fast_enable",
            "irq_nm_enable",
        )
    )
    if irq_req and "IRQ_OBS" in readback:
        checks["irq_observed"] = int(readback["IRQ_OBS"]) > 0
    return OracleVerdict(passed=True, reason="ok", checks=checks)


class ReadOnlyHarnessTools:
    """Safe read-only tool facade passed to ``stimulus_harness.propose_stimuli``."""

    def __init__(self, slicer: RtlSlicer) -> None:
        self._slicer = slicer

    def slice_points(self, bits: Sequence[int], *, limit: int = 8) -> list[dict[str, Any]]:
        return self._slicer.slice_points(bits, limit=limit)

    def module_uncovered_bits(self, frontier: CoverageFrontier, module_name: str) -> tuple[int, ...]:
        for gap in frontier.top_module_gaps:
            if gap.module_name == module_name:
                return gap.uncovered_bits
        return ()


@dataclass
class CampaignConfig:
    """Top-level configuration for a GVH Stage-1 verification campaign."""

    max_rounds: int = 50
    stimuli_per_round: int = 4
    epsilon_bare_probe: float = 0.0
    random_seed: int = 42
    require_obs_magic: bool = True
    save_stimuli_files: bool = True
    max_consecutive_hw_errors: int = 5
    max_consecutive_api_errors: int = 5
    evolver: EvolverConfig = field(default_factory=EvolverConfig)


class GvhCampaign:
    """Runs the closed-loop GVH Stage-1 verification & self-evolution campaign."""

    def __init__(
        self,
        *,
        out_dir: str | Path,
        runner: ExecutionBackend,
        compiler: RiscvAsmCompiler,
        slicer: RtlSlicer,
        llm: LLMClient,
        config: CampaignConfig | None = None,
        control_validator: Callable[[Mapping[str, int]], None] | None = None,
        candidate_evaluator: CandidateEvaluator | None = None,
        reference_oracle: ReferenceOracleHook | None = None,
        initial_harness_source: str = SEED_HARNESS_SOURCE,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir = self.out_dir / "artifacts"
        self.reports_dir = self.out_dir / "reports"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

        self.runner = runner
        self.compiler = compiler
        self.slicer = slicer
        self.llm = llm
        self.config = config or CampaignConfig()
        self.reference_oracle = reference_oracle
        self._rng = random.Random(self.config.random_seed)

        self.control_validator = control_validator or self._default_control_validator
        self.tools = ReadOnlyHarnessTools(slicer)
        self.harness = LivingHarness(self.out_dir / "harness", initial_source=initial_harness_source)

        evaluator = candidate_evaluator or make_static_dryrun_evaluator(
            compiler,
            self.control_validator,
            self.tools,
            budget=self.config.stimuli_per_round,
        )
        self.evolver = HarnessEvolver(
            self.harness,
            self.llm,
            evaluator,
            config=self.config.evolver,
            live_tiebreak_evaluator=(
                None if candidate_evaluator is not None else self._live_tiebreak_probe
            ),
        )

        self.union_bitmap: bytes = bytes((self.slicer.total_points + 7) // 8)
        self.covered_points: int = 0
        self.run_seq: int = 0
        self.zero_gain_streak: int = 0
        self.consecutive_hw_errors: int = 0
        self.consecutive_api_errors: int = 0
        self.total_api_errors: int = 0
        self.aborted: bool = False
        self.abort_reason: str = ""
        self.records: list[EvalRecord] = []
        self.history_brief: list[dict[str, Any]] = []
        self.recent_tags: list[str] = []
        self.control_usage_counts: dict[str, int] = {k: 0 for k in DEFAULT_CONTROL_HINTS}
        self.bit_attempt_counts: dict[int, int] = {}
        self._exec_log_path: Path | None = None

    @staticmethod
    def _default_control_validator(controls: Mapping[str, int]) -> None:
        from .rtl_slicer import DEFAULT_CONTROL_HINTS

        for k, v in controls.items():
            if k == "debug_req_enable" and int(v) != 0:
                raise ValueError("unsupported_control: debug_req_enable is disabled on frozen VEK280 bitstream")
            if k not in DEFAULT_CONTROL_HINTS and k != "debug_req_enable":
                raise ValueError(f"unknown_control: {k}")
            if k in DEFAULT_CONTROL_HINTS:
                lo, hi = DEFAULT_CONTROL_HINTS[k]
                if not lo <= int(v) <= hi:
                    raise ValueError(f"control_out_of_range: {k}={v} outside [{lo}, {hi}]")
        mode = int(controls.get("event_trigger_mode", 0))
        cnt = int(controls.get("event_trigger_count", 0))
        if mode != 3 and cnt != 0:
            raise ValueError("control_combination_invalid: event_trigger_count must be 0 unless event_trigger_mode == 3")

    def _live_tiebreak_probe(
        self,
        cand_mod: Any,
        added_functions: Sequence[str],
        frontier: CoverageFrontier,
    ) -> int:
        """Execute up to 2 unseen zero-LLM stimuli from newly added generators on hardware.

        Breaks static Gate-3 score ties using genuine hardware coverage gain while
        keeping any newly hit points merged into ``self.union_bitmap``.
        """
        seen = set(self.recent_tags) | set(frontier.recent_tags)
        samples: list[Stimulus] = []
        for fname in added_functions:
            if not fname.startswith("gen_"):
                continue
            fn = getattr(cand_mod, fname, None)
            if not callable(fn):
                continue
            try:
                produced = fn()
            except Exception:
                continue
            if not isinstance(produced, list):
                continue
            for s in produced:
                if isinstance(s, Stimulus) and not s.used_llm and s.tag not in seen:
                    samples.append(s)
                    seen.add(s.tag)
                    if len(samples) >= 2:
                        break
            if len(samples) >= 2:
                break

        gained = 0
        for idx, stim in enumerate(samples):
            rec = self._execute_one(
                frontier.round_index,
                90 + idx,
                stim,
                (stim.generator_name or "live_tiebreak",),
                0,
                0,
            )
            self.records.append(rec)
            self.evolver.observe_record(rec)
            if self._exec_log_path is not None:
                with self._exec_log_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(rec.to_jsonl_dict(), ensure_ascii=False) + "\n")
            if rec.executed:
                self.recent_tags.append(rec.tag)
                for ck, cv in rec.controls.items():
                    if ck in self.control_usage_counts and int(cv) != 0:
                        self.control_usage_counts[ck] += 1
            if rec.oracle_passed and rec.new_points > 0:
                gained += rec.new_points
        if gained > 0:
            self.zero_gain_streak = 0
        return gained

    def _bare_llm_probe(self, frontier: CoverageFrontier) -> list[Stimulus]:
        """GH v2 epsilon-bare probe to prevent local-optimum lock-in."""
        from .harness_seed import SEED_HARNESS_SOURCE

        ns: dict[str, Any] = {}
        exec(compile(SEED_HARNESS_SOURCE, "<bare_probe>", "exec"), ns)
        stim = ns["llm_propose_asm"](frontier, self.history_brief[-6:], self.llm)
        return [
            Stimulus(
                asm_code=stim.asm_code,
                controls=stim.controls,
                tag=f"probe_{stim.tag}",
                generator_name="epsilon_bare_probe",
                target_bits=stim.target_bits,
                target_module=stim.target_module,
                used_llm=True,
                notes="epsilon_bare_probe",
            )
        ]

    def _save_stimulus_files(self, round_idx: int, stim_idx: int, stim: Stimulus) -> None:
        if not self.config.save_stimuli_files:
            return
        safe_tag = "".join(c if c.isalnum() or c in "-_" else "_" for c in stim.tag)[:40] or "stim"
        stem = f"r{round_idx:04d}_s{stim_idx:02d}_{safe_tag}"
        (self.artifacts_dir / f"{stem}.S").write_text(
            stim.asm_code.replace("\r\n", "\n").rstrip() + "\n",
            encoding="utf-8",
            newline="\n",
        )
        ctrl_lines = [f"{k}={v}" for k, v in sorted(stim.controls.items())]
        (self.artifacts_dir / f"{stem}.ctrl").write_text(
            "\n".join(ctrl_lines) + ("\n" if ctrl_lines else ""),
            encoding="utf-8",
            newline="\n",
        )

    def _execute_one(
        self,
        round_idx: int,
        stim_idx: int,
        stim: Stimulus,
        traced_funcs: tuple[str, ...],
        llm_calls_delta: int,
        llm_tokens_delta: int,
    ) -> EvalRecord:
        t0 = time.monotonic()
        self._save_stimulus_files(round_idx, stim_idx, stim)

        # 1. Validate hardware controls before compiling/running
        try:
            self.control_validator(stim.controls)
        except Exception as exc:
            return EvalRecord(
                round_index=round_idx,
                stimulus_index=stim_idx,
                tag=stim.tag,
                generator_name=stim.generator_name,
                target_module=stim.target_module,
                used_llm=stim.used_llm,
                compile_ok=False,
                executed=False,
                accepted=False,
                oracle_passed=False,
                failure_kind="control_error",
                failure_detail=str(exc),
                new_points=0,
                newly_hit_bits=(),
                total_covered_after=self.covered_points,
                cycles=0,
                status_name="control_error",
                llm_calls_delta=llm_calls_delta,
                llm_tokens_delta=llm_tokens_delta,
                elapsed_s=round(time.monotonic() - t0, 4),
                controls=dict(stim.controls),
                asm_code=stim.asm_code,
                traced_functions=traced_funcs,
                observation_magic_ok=False,
            )

        # 2. Assemble standard RISC-V .S -> RV32 words
        cres = self.compiler.compile(stim.asm_code)
        if not cres.ok:
            return EvalRecord(
                round_index=round_idx,
                stimulus_index=stim_idx,
                tag=stim.tag,
                generator_name=stim.generator_name,
                target_module=stim.target_module,
                used_llm=stim.used_llm,
                compile_ok=False,
                executed=False,
                accepted=False,
                oracle_passed=False,
                failure_kind="compile_error",
                failure_detail=f"{cres.error_kind}: {cres.error_message}",
                new_points=0,
                newly_hit_bits=(),
                total_covered_after=self.covered_points,
                cycles=0,
                status_name="compile_error",
                llm_calls_delta=llm_calls_delta,
                llm_tokens_delta=llm_tokens_delta,
                elapsed_s=round(time.monotonic() - t0, 4),
                controls=dict(stim.controls),
                asm_code=stim.asm_code,
                traced_functions=traced_funcs,
                observation_magic_ok=False,
            )

        # 3. Execute on VEK280 Layer-0 Runner (JTAG/XDMA) or offline simulator
        self.run_seq += 1
        try:
            run_res = self.runner.run_program(cres.words, controls=stim.controls, run_seq=self.run_seq)
        except Exception as exc:
            return EvalRecord(
                round_index=round_idx,
                stimulus_index=stim_idx,
                tag=stim.tag,
                generator_name=stim.generator_name,
                target_module=stim.target_module,
                used_llm=stim.used_llm,
                compile_ok=True,
                executed=False,
                accepted=False,
                oracle_passed=False,
                failure_kind="hardware_error",
                failure_detail=str(exc),
                new_points=0,
                newly_hit_bits=(),
                total_covered_after=self.covered_points,
                cycles=0,
                status_name="hardware_error",
                llm_calls_delta=llm_calls_delta,
                llm_tokens_delta=llm_tokens_delta,
                elapsed_s=round(time.monotonic() - t0, 4),
                controls=dict(stim.controls),
                asm_code=stim.asm_code,
                traced_functions=traced_funcs,
                observation_magic_ok=False,
            )

        # 4. Run Stage-1 hardware oracle (+ optional external ReferenceOracle hook)
        verdict = default_hardware_oracle(
            stim,
            cres.words,
            run_res,
            require_magic=self.config.require_obs_magic,
        )
        if verdict.passed and self.reference_oracle is not None:
            ref_verdict = self.reference_oracle(stim, cres.words, run_res)
            if not ref_verdict.passed:
                verdict = ref_verdict

        resp = run_res.response
        obs_magic_ok = bool(resp.observation and resp.observation[0] == OBSERVATION_MAGIC)

        newly_hit: tuple[int, ...] = ()
        if verdict.passed:
            self.union_bitmap, newly_hit = merge_bitmaps_local(
                self.union_bitmap,
                resp.point_bitmap,
                total_points=self.slicer.total_points,
            )
            self.covered_points += len(newly_hit)
            failure_kind = "" if newly_hit else "zero_gain"
            failure_detail = ""
        else:
            if resp.status == 3 or "dut_timeout" in verdict.reason:
                failure_kind = "dut_timeout"
            else:
                failure_kind = "oracle_fail"
            failure_detail = verdict.reason

        return EvalRecord(
            round_index=round_idx,
            stimulus_index=stim_idx,
            tag=stim.tag,
            generator_name=stim.generator_name,
            target_module=stim.target_module,
            used_llm=stim.used_llm,
            compile_ok=True,
            executed=True,
            accepted=bool(run_res.accepted),
            oracle_passed=verdict.passed,
            failure_kind=failure_kind,
            failure_detail=failure_detail,
            new_points=len(newly_hit),
            newly_hit_bits=newly_hit,
            total_covered_after=self.covered_points,
            cycles=int(resp.cycles),
            status_name=str(resp.status_name),
            llm_calls_delta=llm_calls_delta,
            llm_tokens_delta=llm_tokens_delta,
            elapsed_s=round(time.monotonic() - t0, 4),
            controls=dict(stim.controls),
            asm_code=stim.asm_code,
            traced_functions=traced_funcs,
            observation_magic_ok=obs_magic_ok,
        )

    def run(self) -> dict[str, Any]:
        """Run the full closed-loop campaign up to ``max_rounds`` or 100% coverage."""
        t_start = time.monotonic()
        exec_log_path = self.reports_dir / "execution_results.jsonl"
        evo_log_path = self.reports_dir / "evolution_log.jsonl"
        self._exec_log_path = exec_log_path
        exec_log_path.write_text("", encoding="utf-8", newline="\n")
        evo_log_path.write_text("", encoding="utf-8", newline="\n")

        rounds_completed = 0
        for round_idx in range(1, self.config.max_rounds + 1):
            if self.covered_points >= self.slicer.total_points or self.aborted:
                break
            rounds_completed = round_idx
            frontier = self.slicer.build_frontier(
                self.union_bitmap,
                round_index=round_idx,
                recent_zero_gain_streak=self.zero_gain_streak,
                recent_tags=self.recent_tags,
                bit_attempt_counts=self.bit_attempt_counts,
                control_usage_counts=self.control_usage_counts,
            )

            calls_before, toks_before = self.llm.ledger.snapshot()
            use_probe = (
                self.config.epsilon_bare_probe > 0.0
                and self.harness.version > 0
                and self._rng.random() < self.config.epsilon_bare_probe
            )
            try:
                if use_probe:
                    stimuli = self._bare_llm_probe(frontier)
                    traced_funcs: tuple[str, ...] = ("epsilon_bare_probe",)
                else:
                    stimuli, trace = self.harness.invoke(
                        frontier,
                        self.history_brief[-128:],
                        self.config.stimuli_per_round,
                        self.llm,
                        self.tools,
                    )
                    traced_funcs = trace.called_functions
                if self.llm.ledger.calls > calls_before:
                    self.consecutive_api_errors = 0
            except LLMClientError as exc:
                self.total_api_errors += 1
                self.consecutive_api_errors += 1
                err_rec = EvalRecord(
                    round_index=round_idx,
                    stimulus_index=0,
                    tag="api_error",
                    generator_name="llm_client",
                    target_module="",
                    used_llm=True,
                    compile_ok=False,
                    executed=False,
                    accepted=False,
                    oracle_passed=False,
                    failure_kind="api_error",
                    failure_detail=str(exc)[:400],
                    new_points=0,
                    newly_hit_bits=(),
                    total_covered_after=self.covered_points,
                    cycles=0,
                    status_name="api_error",
                    llm_calls_delta=0,
                    llm_tokens_delta=0,
                    elapsed_s=0.0,
                )
                self.records.append(err_rec)
                with exec_log_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(err_rec.to_jsonl_dict(), ensure_ascii=False) + "\n")
                if self.consecutive_api_errors >= self.config.max_consecutive_api_errors:
                    self.aborted = True
                    self.abort_reason = f"hard_stop_consecutive_api_errors({self.consecutive_api_errors}): {str(exc)[:300]}"
                    break
                continue
            except Exception as exc:
                err_rec = EvalRecord(
                    round_index=round_idx,
                    stimulus_index=0,
                    tag="harness_error",
                    generator_name="propose_stimuli",
                    target_module="",
                    used_llm=True,
                    compile_ok=False,
                    executed=False,
                    accepted=False,
                    oracle_passed=False,
                    failure_kind="compile_error",
                    failure_detail=f"propose_stimuli_error: {str(exc)[:400]}",
                    new_points=0,
                    newly_hit_bits=(),
                    total_covered_after=self.covered_points,
                    cycles=0,
                    status_name="harness_error",
                    llm_calls_delta=self.llm.ledger.calls - calls_before,
                    llm_tokens_delta=self.llm.ledger.total_tokens - toks_before,
                    elapsed_s=0.0,
                )
                self.records.append(err_rec)
                self.evolver.observe_record(err_rec)
                with exec_log_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(err_rec.to_jsonl_dict(), ensure_ascii=False) + "\n")
                self.zero_gain_streak += 1
                continue

            calls_after, toks_after = self.llm.ledger.snapshot()
            round_llm_calls = calls_after - calls_before
            round_llm_tokens = toks_after - toks_before
            llm_stim_indices = [i for i, s in enumerate(stimuli) if s.used_llm]
            first_llm_idx = llm_stim_indices[0] if llm_stim_indices else -1

            round_new_points = 0
            for s_idx, stim in enumerate(stimuli):
                c_delta = round_llm_calls if s_idx == first_llm_idx else 0
                t_delta = round_llm_tokens if s_idx == first_llm_idx else 0
                rec = self._execute_one(
                    round_idx,
                    s_idx,
                    stim,
                    traced_funcs,
                    c_delta,
                    t_delta,
                )
                self.records.append(rec)
                self.recent_tags.append(rec.tag)
                if rec.executed:
                    for ck, cv in rec.controls.items():
                        if ck in self.control_usage_counts and int(cv) != 0:
                            self.control_usage_counts[ck] += 1
                round_new_points += rec.new_points
                self.evolver.observe_record(rec)
                self.history_brief.append(
                    {
                        "round": rec.round_index,
                        "tag": rec.tag,
                        "generator": rec.generator_name,
                        "target_module": rec.target_module,
                        "new_points": rec.new_points,
                        "failure_kind": rec.failure_kind,
                        "failure_detail": rec.failure_detail,
                        "used_llm": rec.used_llm,
                        "controls": rec.controls,
                    }
                )
                with exec_log_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(rec.to_jsonl_dict(), ensure_ascii=False) + "\n")

                if rec.failure_kind == "hardware_error":
                    self.consecutive_hw_errors += 1
                    if self.consecutive_hw_errors >= self.config.max_consecutive_hw_errors:
                        self.aborted = True
                        self.abort_reason = (
                            f"hard_stop_consecutive_hardware_errors({self.consecutive_hw_errors}): "
                            f"{rec.failure_detail[:300]}"
                        )
                        break
                elif rec.executed:
                    self.consecutive_hw_errors = 0

            if self.aborted:
                break

            if round_new_points > 0:
                self.zero_gain_streak = 0
            else:
                self.zero_gain_streak += 1

            # Track per-bit focus attempts so stubborn uncovered bits rotate out
            for fp in frontier.focus_points:
                b = fp.bit_index
                if not ((self.union_bitmap[b // 8] >> (b % 8)) & 1):
                    self.bit_attempt_counts[b] = self.bit_attempt_counts.get(b, 0) + 1

            # Post-round self-evolution check (only if uncovered points remain)
            if self.covered_points < self.slicer.total_points:
                post_frontier = self.slicer.build_frontier(
                    self.union_bitmap,
                    round_index=round_idx,
                    recent_zero_gain_streak=self.zero_gain_streak,
                    recent_tags=self.recent_tags,
                    bit_attempt_counts=self.bit_attempt_counts,
                    control_usage_counts=self.control_usage_counts,
                )
                try:
                    evo_calls_before = self.llm.ledger.calls
                    decision = self.evolver.maybe_evolve(
                        round_index=round_idx,
                        frontier=post_frontier,
                        history=self.history_brief,
                        zero_gain_streak=self.zero_gain_streak,
                    )
                    if self.llm.ledger.calls > evo_calls_before:
                        self.consecutive_api_errors = 0
                    if decision.attempted:
                        with evo_log_path.open("a", encoding="utf-8", newline="\n") as fh:
                            fh.write(json.dumps(asdict(decision), ensure_ascii=False) + "\n")
                except LLMClientError as exc:
                    self.total_api_errors += 1
                    self.consecutive_api_errors += 1
                    if self.consecutive_api_errors >= self.config.max_consecutive_api_errors:
                        self.aborted = True
                        self.abort_reason = f"hard_stop_consecutive_api_errors_evolver({self.consecutive_api_errors}): {str(exc)[:300]}"
                        break

            # Persist live summary after each round so progress is always inspectable
            live_summary = self._build_summary(rounds_completed, time.monotonic() - t_start)
            (self.reports_dir / "summary.json").write_text(
                json.dumps(live_summary, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )

        summary = self._build_summary(rounds_completed, time.monotonic() - t_start)
        (self.reports_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return summary

    def _build_summary(self, rounds_completed: int, wall_s: float) -> dict[str, Any]:
        total_stim = len(self.records)
        oracle_pass = sum(1 for r in self.records if r.oracle_passed)
        zero_gain_stim = sum(1 for r in self.records if r.new_points == 0)
        timeouts = sum(1 for r in self.records if r.failure_kind == "dut_timeout")
        compile_errs = sum(1 for r in self.records if r.failure_kind == "compile_error")
        hw_errs = sum(1 for r in self.records if r.failure_kind == "hardware_error")
        zero_llm_stim = sum(1 for r in self.records if not r.used_llm)
        zero_llm_hits = sum(r.new_points for r in self.records if not r.used_llm)

        evos = self.evolver.decisions
        accepted_evos = [d for d in evos if d.accepted]
        rolled_back_evos = [d for d in evos if d.rolled_back]
        melted_evos = [d for d in accepted_evos if d.deleted_functions]

        final_frontier = self.slicer.build_frontier(
            self.union_bitmap,
            round_index=rounds_completed,
            recent_zero_gain_streak=self.zero_gain_streak,
            bit_attempt_counts=self.bit_attempt_counts,
            control_usage_counts=self.control_usage_counts,
        )
        return {
            "rounds_completed": rounds_completed,
            "total_stimuli": total_stim,
            "oracle_passed": oracle_pass,
            "total_points": self.slicer.total_points,
            "covered_points": self.covered_points,
            "coverage_percent": final_frontier.coverage_percent,
            "rtl_excerpt_enabled": bool(self.slicer.rtl_source_dirs),
            "control_usage_counts": dict(self.control_usage_counts),
            "unused_controls": list(final_frontier.unused_controls),
            "zero_gain_stimuli": zero_gain_stim,
            "zero_gain_rate": round(zero_gain_stim / total_stim, 4) if total_stim else 0.0,
            "dut_timeouts": timeouts,
            "compile_errors": compile_errs,
            "hardware_errors": hw_errs,
            "api_errors": self.total_api_errors,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "zero_llm_stimuli": zero_llm_stim,
            "zero_llm_points_gained": zero_llm_hits,
            "harness_final_version": self.harness.version,
            "harness_final_loc": len(
                [ln for ln in self.harness.source.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            ),
            "evolutions_attempted": len(evos),
            "evolutions_accepted": len(accepted_evos),
            "evolutions_rolled_back": len(rolled_back_evos),
            "code_melting_accepts": len(melted_evos),
            "llm_usage": self.llm.ledger.to_dict(),
            "wall_time_s": round(wall_s, 3),
            "top_remaining_gaps": [
                {"module": g.module_name, "covered": g.covered, "total": g.total, "uncovered": g.uncovered}
                for g in final_frontier.top_module_gaps[:8]
                if g.uncovered > 0
            ],
        }


def refresh_seed_system_prompt(source: str, *, fresh_seed: str = SEED_HARNESS_SOURCE) -> str:
    """Reset inherited ``SYSTEM_PROMPT`` and ``llm_propose_asm`` to the latest generic h_0 ABI.

    Preserves all evolved zero-LLM generator functions and ``propose_stimuli`` from
    the warm-start harness while clearing stale conservative prompt rules (such as
    black-box 'read-only CSR' self-restrictions).
    """
    try:
        old_tree = ast.parse(source)
        fresh_tree = ast.parse(fresh_seed)
    except SyntaxError:
        return source

    fresh_lines = fresh_seed.replace("\r\n", "\n").splitlines()
    fresh_sys: str | None = None
    fresh_llm_fn: str | None = None
    for stmt in fresh_tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SYSTEM_PROMPT" for t in stmt.targets
        ):
            fresh_sys = "\n".join(fresh_lines[stmt.lineno - 1 : stmt.end_lineno])
        elif isinstance(stmt, ast.FunctionDef) and stmt.name == "llm_propose_asm":
            fresh_llm_fn = "\n".join(fresh_lines[stmt.lineno - 1 : stmt.end_lineno])

    if fresh_sys is None and fresh_llm_fn is None:
        return source

    old_lines = source.replace("\r\n", "\n").splitlines()
    replacements: dict[int, tuple[int, str]] = {}
    for stmt in old_tree.body:
        if fresh_sys is not None and isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SYSTEM_PROMPT" for t in stmt.targets
        ):
            replacements[stmt.lineno] = (int(stmt.end_lineno or stmt.lineno), fresh_sys)
        elif fresh_llm_fn is not None and isinstance(stmt, ast.FunctionDef) and stmt.name == "llm_propose_asm":
            replacements[stmt.lineno] = (int(stmt.end_lineno or stmt.lineno), fresh_llm_fn)

    if not replacements:
        return source

    out: list[str] = []
    ln = 1
    while ln <= len(old_lines):
        if ln in replacements:
            end_ln, rep = replacements[ln]
            out.append(rep)
            ln = end_ln + 1
            continue
        out.append(old_lines[ln - 1])
        ln += 1
    return "\n".join(out).rstrip() + "\n"


def default_data_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "data"


def main(argv: Sequence[str] | None = None) -> int:
    data_dir = default_data_dir()
    parser = argparse.ArgumentParser(description="VEK280 Growing Verification Harness (Stage 1, pure RISC-V .S)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for harness snapshots & logs")
    parser.add_argument("--rounds", type=int, default=50, help="Maximum verification rounds (default: 50)")
    parser.add_argument("--stimuli-per-round", type=int, default=4, help="Stimuli budget per round (default: 4)")
    parser.add_argument("--epsilon-probe", type=float, default=0.1, help="Bare-LLM probe probability (default: 0.1)")
    parser.add_argument("--transport", choices=("jtag", "xdma"), default="jtag", help="VEK280 Layer-0 transport")
    parser.add_argument("--xsdb", default="xsdb", help="Path to xsdb executable (jtag)")
    parser.add_argument("--hw-server-url", default=None, help="Optional hw_server URL")
    parser.add_argument("--h2c", default="/dev/xdma0_h2c_0", help="XDMA H2C node (xdma)")
    parser.add_argument("--c2h", default="/dev/xdma0_c2h_0", help="XDMA C2H node (xdma)")
    parser.add_argument("--base-jtag-repo", type=Path, default=None, help="Path to frozen vek280-native-jtag repo")
    parser.add_argument(
        "--bitmap-map",
        type=Path,
        default=data_dir / "pcov_bitmap_map.json",
        help="Path to pcov_bitmap_map.json (default: local ./data/pcov_bitmap_map.json)",
    )
    parser.add_argument(
        "--pcov-build-dir",
        type=Path,
        default=data_dir,
        help="Dir containing pcov_source_regions.json (default: local ./data/)",
    )
    parser.add_argument("--rtl-dir", type=Path, action="append", default=[], help="Optional Ibex SV source dir(s)")
    parser.add_argument(
        "--seed-harness",
        type=Path,
        default=None,
        help="Optional evolved stimulus_harness.py file for warm-start continuation across campaigns",
    )
    parser.add_argument("--gcc", default="riscv-none-elf-gcc", help="Path to riscv-none-elf-gcc")
    parser.add_argument("--objcopy", default="riscv-none-elf-objcopy", help="Path to riscv-none-elf-objcopy")
    parser.add_argument("--march", default=DEFAULT_MARCH, help=f"GCC -march (default: {DEFAULT_MARCH})")
    parser.add_argument("--mabi", default=DEFAULT_MABI, help=f"GCC -mabi (default: {DEFAULT_MABI})")
    parser.add_argument("--timeout", type=float, default=15.0, help="Per-run FPGA status poll timeout (s)")
    args = parser.parse_args(argv)

    vek_host = import_vek280_host(args.base_jtag_repo)
    if args.transport == "jtag":
        transport = vek_host.create_transport("jtag", xsdb=args.xsdb, hw_server_url=args.hw_server_url)
    else:
        transport = vek_host.create_transport("xdma", h2c_path=args.h2c, c2h_path=args.c2h)

    bmap = vek_host.load_bitmap_map(args.bitmap_map)
    slicer = RtlSlicer.from_paths(
        args.bitmap_map,
        pcov_build_dir=args.pcov_build_dir,
        rtl_source_dirs=args.rtl_dir,
    )
    compiler = GccRiscvAsmCompiler(
        gcc_bin=args.gcc,
        objcopy_bin=args.objcopy,
        march=args.march,
        mabi=args.mabi,
    )
    llm_cfg = LLMConfig.from_env()
    llm_client = OpenAICompatibleClient(llm_cfg)

    def _validate_ctrl(ctrls: Mapping[str, int]) -> None:
        import host.protocol as vek_proto  # type: ignore[import-not-found]

        norm = vek_proto.normalize_controls(ctrls)
        vek_proto.validate_backend_capabilities(norm)

    cfg = CampaignConfig(
        max_rounds=args.rounds,
        stimuli_per_round=args.stimuli_per_round,
        epsilon_bare_probe=args.epsilon_probe,
    )
    initial_source = SEED_HARNESS_SOURCE
    if args.seed_harness is not None:
        raw_seed = Path(args.seed_harness).read_text(encoding="utf-8")
        initial_source = refresh_seed_system_prompt(raw_seed)

    with vek_host.Vek280Runner(transport, timeout_s=args.timeout, bitmap_map=bmap) as runner:
        campaign = GvhCampaign(
            out_dir=args.out_dir,
            runner=runner,
            compiler=compiler,
            slicer=slicer,
            llm=llm_client,
            config=cfg,
            control_validator=_validate_ctrl,
            initial_harness_source=initial_source,
        )
        if args.seed_harness is not None and campaign.harness.version == 0:
            campaign.harness.version = 1
        summary = campaign.run()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
