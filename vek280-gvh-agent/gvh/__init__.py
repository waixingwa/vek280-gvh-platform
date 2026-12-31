"""VEK280 Growing Verification Harness (GVH Stage 1).

Self-evolving RISC-V assembly (.S) verification framework combining GH v1
(trace-localized growth + failure window + regression rollback) and GH v2
(LLM self-distillation + code melting Pareto gating) over the frozen
``vek280-native-jtag`` Layer-0 execution base.
"""

from .campaign import CampaignConfig, GvhCampaign, ReadOnlyHarnessTools, default_hardware_oracle, import_vek280_host
from .compiler import (
    ASM_PREAMBLE,
    DEFAULT_MABI,
    DEFAULT_MARCH,
    GccRiscvAsmCompiler,
    LINKER_SCRIPT_TEMPLATE,
    OBSERVATION_BASE,
    OBSERVATION_MAGIC,
    RiscvAsmCompiler,
    SCRATCH_BASE,
    SimulatedAsmCompiler,
    binary_to_rv32_words,
    wrap_assembly_source,
)
from .evolver import CandidateEvalMetrics, EvolverConfig, HarnessEvolver, LivingHarness, make_static_dryrun_evaluator
from .harness_seed import SEED_HARNESS_SOURCE
from .llm_client import LLMClient, LLMClientError, LLMConfig, LLMResponse, MockLLMClient, OpenAICompatibleClient, UsageLedger
from .rtl_slicer import DEFAULT_CONTROL_HINTS, RtlSlicer
from .tracer import FunctionTracer, TraceResult, audit_harness_source, extract_function_source_map
from .types import (
    AuditReport,
    CompileResult,
    CoverageFrontier,
    DistillCandidate,
    EvalRecord,
    EvolutionDecision,
    FailureItem,
    ModuleGap,
    OracleVerdict,
    Stimulus,
    UncoveredPointInfo,
)

__all__ = [
    "ASM_PREAMBLE",
    "AuditReport",
    "CampaignConfig",
    "CandidateEvalMetrics",
    "CompileResult",
    "CoverageFrontier",
    "DEFAULT_CONTROL_HINTS",
    "DEFAULT_MABI",
    "DEFAULT_MARCH",
    "DistillCandidate",
    "EvalRecord",
    "EvolutionDecision",
    "EvolverConfig",
    "FailureItem",
    "FunctionTracer",
    "GccRiscvAsmCompiler",
    "GvhCampaign",
    "HarnessEvolver",
    "LINKER_SCRIPT_TEMPLATE",
    "LLMClient",
    "LLMClientError",
    "LLMConfig",
    "LLMResponse",
    "LivingHarness",
    "MockLLMClient",
    "ModuleGap",
    "OBSERVATION_BASE",
    "OBSERVATION_MAGIC",
    "OpenAICompatibleClient",
    "OracleVerdict",
    "ReadOnlyHarnessTools",
    "RiscvAsmCompiler",
    "RtlSlicer",
    "SCRATCH_BASE",
    "SEED_HARNESS_SOURCE",
    "SimulatedAsmCompiler",
    "Stimulus",
    "TraceResult",
    "UncoveredPointInfo",
    "UsageLedger",
    "audit_harness_source",
    "binary_to_rv32_words",
    "default_hardware_oracle",
    "extract_function_source_map",
    "import_vek280_host",
    "make_static_dryrun_evaluator",
    "wrap_assembly_source",
]
