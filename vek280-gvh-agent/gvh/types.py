"""Core data structures for the VEK280 Growing Verification Harness (GVH Stage 1).

By design, all verification stimuli are emitted directly as standard RISC-V
assembly (``.S``) paired with the 18-field hardware control dictionary
(``.ctrl``). C code generation is intentionally excluded.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Stimulus:
    """Single executable verification testcase: pure RISC-V assembly + controls."""

    asm_code: str
    controls: dict[str, int] = field(default_factory=dict)
    tag: str = "unnamed"
    generator_name: str = "unknown"
    target_bits: tuple[int, ...] = ()
    target_module: str = ""
    used_llm: bool = False
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "generator_name": self.generator_name,
            "target_module": self.target_module,
            "target_bits": list(self.target_bits),
            "used_llm": self.used_llm,
            "controls": dict(self.controls),
            "notes": self.notes,
            "asm_lines": len(self.asm_code.splitlines()),
        }


@dataclass(frozen=True)
class UncoveredPointInfo:
    """Structured RTL metadata for one uncovered PCOV control-path point."""

    bit_index: int
    module_name: str
    instance_path: str
    signal_path: str
    family: str
    proc_index: int
    region_id: int
    point_index: int
    source_locations: tuple[str, ...]
    decisions_summary: tuple[str, ...]
    rtl_excerpt: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "bit": self.bit_index,
            "module": self.module_name,
            "instance": self.instance_path,
            "family": self.family,
            "proc": self.proc_index,
            "region": self.region_id,
            "point": self.point_index,
            "locations": list(self.source_locations[:6]),
            "decisions": list(self.decisions_summary[:8]),
            "rtl_excerpt": self.rtl_excerpt,
        }


@dataclass(frozen=True)
class ModuleGap:
    """Per-module coverage gap summary."""

    module_name: str
    covered: int
    total: int
    uncovered_bits: tuple[int, ...]

    @property
    def uncovered(self) -> int:
        return self.total - self.covered

    @property
    def coverage_percent(self) -> float:
        return round(100.0 * self.covered / self.total, 2) if self.total else 100.0


@dataclass(frozen=True)
class UncoveredCluster:
    """Contiguous RTL region cluster grouping nearby uncovered PCOV points."""

    cluster_id: str
    module_name: str
    source_file: str
    line_start: int
    line_end: int
    uncovered_count: int
    sample_bits: tuple[int, ...]
    rtl_excerpt: str = ""
    likely_unreachable_reason: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "module": self.module_name,
            "source_file": self.source_file,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "uncovered_count": self.uncovered_count,
            "sample_bits": list(self.sample_bits[:12]),
            "rtl_excerpt": self.rtl_excerpt,
            "likely_unreachable_reason": self.likely_unreachable_reason,
        }


@dataclass(frozen=True)
class CoverageFrontier:
    """Read-only snapshot passed to ``stimulus_harness.propose_stimuli``."""

    round_index: int
    total_points: int
    covered_points: int
    coverage_percent: float
    uncovered_count: int
    top_module_gaps: tuple[ModuleGap, ...]
    focus_points: tuple[UncoveredPointInfo, ...]
    recent_zero_gain_streak: int
    control_schema_hints: dict[str, tuple[int, int]]
    recent_tags: tuple[str, ...] = ()
    control_usage_counts: dict[str, int] = field(default_factory=dict)
    unused_controls: tuple[str, ...] = ()
    hot_clusters: tuple[UncoveredCluster, ...] = ()

    def to_prompt_summary(
        self,
        *,
        max_modules: int = 8,
        max_points: int = 10,
        max_clusters: int = 5,
    ) -> dict[str, Any]:
        return {
            "round": self.round_index,
            "covered": self.covered_points,
            "total": self.total_points,
            "coverage_percent": self.coverage_percent,
            "zero_gain_streak": self.recent_zero_gain_streak,
            "unused_controls": list(self.unused_controls),
            "control_usage_counts": dict(self.control_usage_counts),
            "top_module_gaps": [
                {
                    "module": g.module_name,
                    "covered": g.covered,
                    "total": g.total,
                    "uncovered": g.uncovered,
                    "sample_bits": list(g.uncovered_bits[:8]),
                }
                for g in self.top_module_gaps[:max_modules]
            ],
            "focus_points": [pt.to_prompt_dict() for pt in self.focus_points[:max_points]],
            "hot_clusters": [c.to_prompt_dict() for c in self.hot_clusters[:max_clusters]],
        }


@dataclass(frozen=True)
class CompileResult:
    """Outcome of assembling a standard RISC-V ``.S`` stimulus into RV32 words."""

    ok: bool
    words: tuple[int, ...] = ()
    error_kind: str = ""
    error_message: str = ""
    error_line: int | None = None
    backend: str = ""
    command: tuple[str, ...] = ()
    raw_stderr: str = ""


@dataclass(frozen=True)
class OracleVerdict:
    """Pluggable oracle evaluation result for a hardware/simulated execution."""

    passed: bool
    reason: str = ""
    checks: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class EvalRecord:
    """Complete record of compiling, executing, and scoring one stimulus."""

    round_index: int
    stimulus_index: int
    tag: str
    generator_name: str
    target_module: str
    used_llm: bool
    compile_ok: bool
    executed: bool
    accepted: bool
    oracle_passed: bool
    failure_kind: str  # "", "compile_error", "control_error", "dut_timeout", "oracle_fail", "hardware_error", "zero_gain"
    failure_detail: str
    new_points: int
    newly_hit_bits: tuple[int, ...]
    total_covered_after: int
    cycles: int
    status_name: str
    llm_calls_delta: int
    llm_tokens_delta: int
    elapsed_s: float
    controls: dict[str, int] = field(default_factory=dict)
    asm_code: str = ""
    traced_functions: tuple[str, ...] = ()
    observation_magic_ok: bool = False

    def to_jsonl_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["newly_hit_bits"] = list(self.newly_hit_bits)
        d["traced_functions"] = list(self.traced_functions)
        return d


@dataclass(frozen=True)
class FailureItem:
    """One entry in the bounded evolution failure window W_t."""

    round_index: int
    failure_kind: str
    failure_detail: str
    generator_name: str
    traced_functions: tuple[str, ...]
    tag: str
    controls: dict[str, int]
    asm_snippet: str
    target_module: str


@dataclass(frozen=True)
class DistillCandidate:
    """An expensive LLM win that may be generalized into cheap Python code."""

    round_index: int
    tag: str
    target_module: str
    new_points: int
    newly_hit_bits: tuple[int, ...]
    controls: dict[str, int]
    asm_code: str
    llm_tokens: int


@dataclass(frozen=True)
class AuditReport:
    """Result of AST static safety & scope verification on candidate harness source."""

    ok: bool
    errors: tuple[str, ...] = ()
    added_functions: tuple[str, ...] = ()
    modified_functions: tuple[str, ...] = ()
    deleted_functions: tuple[str, ...] = ()
    loc_before: int = 0
    loc_after: int = 0


@dataclass(frozen=True)
class EvolutionDecision:
    """Outcome of a single harness evolution attempt h_t -> h_{t+1}."""

    round_index: int
    attempted: bool
    accepted: bool
    reason: str
    trigger_reason: str
    version_before: int
    version_after: int
    loc_before: int
    loc_after: int
    added_functions: tuple[str, ...] = ()
    modified_functions: tuple[str, ...] = ()
    deleted_functions: tuple[str, ...] = ()
    regression_before_score: float = 0.0
    regression_after_score: float = 0.0
    audit_errors: tuple[str, ...] = ()
    rolled_back: bool = False
