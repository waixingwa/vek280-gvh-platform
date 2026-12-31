"""Comprehensive offline unit & E2E verification suite for GVH Stage 1."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from typing import Any, Mapping, Sequence

# Ensure package root is importable
AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from gvh.campaign import CampaignConfig, GvhCampaign, import_vek280_host
from gvh.compiler import (
    ASM_PREAMBLE_LINE_COUNT,
    GccRiscvAsmCompiler,
    OBSERVATION_MAGIC,
    SimulatedAsmCompiler,
    binary_to_rv32_words,
    wrap_assembly_source,
)
from gvh.evolver import (
    CandidateEvalMetrics,
    EvolverConfig,
    HarnessEvolver,
    LivingHarness,
    extract_python_source,
    make_static_dryrun_evaluator,
)
from gvh.harness_seed import SEED_HARNESS_SOURCE
from gvh.llm_client import LLMClientError, LLMConfig, MockLLMClient, OpenAICompatibleClient
from gvh.rtl_slicer import RtlSlicer
from gvh.tracer import FunctionTracer, audit_harness_source
from gvh.types import OracleVerdict, Stimulus
from tests.sim_target import SimulatedIbexTarget


BASE_JTAG_REPO = AGENT_ROOT.parent / "vek280-native-jtag"
LOCAL_PCOV_DATA_DIR = AGENT_ROOT / "data"
BITMAP_MAP_PATH = LOCAL_PCOV_DATA_DIR / "pcov_bitmap_map.json"


# ---------------------------------------------------------------------------
# Evolved harness candidate templates emitted by the scripted MockLLMClient
# during the E2E self-evolution test (simulating DeepSeek V4.1 evolver replies)
# ---------------------------------------------------------------------------

EVOLVED_H1_WFI_GUARD = '''"""Living VEK280 RISC-V assembly verification harness (h_1: WFI guard)."""

from __future__ import annotations

import json
import re
from typing import Any

from gvh.types import CoverageFrontier, Stimulus

SYSTEM_PROMPT = (
    "You are a RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr) hardware verification "
    "engineer targeting an Ibex core on AMD Versal VEK280. "
    "Emit ONLY a JSON object with keys: tag (str), controls (dict of int), "
    "and asm (standard RISC-V assembly string, NOT C code). "
    "Always include `OBS_MAGIC` near the start of asm. Do not enable debug_req_enable."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\\s*(\\{.*?\\})\\s*```", cleaned, flags=re.S)
    blob = fence.group(1) if fence else cleaned
    start = blob.find("{")
    end = blob.rfind("}")
    if start != -1 and end != -1 and end > start:
        blob = blob[start : end + 1]
    data: dict[str, Any] = json.loads(blob)
    raw_ctrl = data.get("controls") or {}
    controls = {str(k): int(v) for k, v in raw_ctrl.items()}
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


def guard_wfi_timing(stim: Stimulus) -> Stimulus:
    """Prevent 1M-cycle WFI dut_timeout by ensuring an enabled wake interrupt."""
    if not re.search(r"\\bwfi\\b", stim.asm_code, flags=re.I):
        return stim
    ctrls = dict(stim.controls)
    irq_keys = (
        "irq_software_enable",
        "irq_timer_enable",
        "irq_external_enable",
        "irq_fast_enable",
        "irq_nm_enable",
    )
    if not any(int(ctrls.get(k, 0)) > 0 for k in irq_keys):
        ctrls["irq_timer_enable"] = 1
        ctrls.setdefault("event_cycle", 64)
        ctrls.setdefault("event_length", 12)
    return Stimulus(
        asm_code=stim.asm_code,
        controls=ctrls,
        tag=stim.tag,
        generator_name=stim.generator_name,
        target_bits=stim.target_bits,
        target_module=stim.target_module,
        used_llm=stim.used_llm,
        notes="wfi_guarded",
    )


def llm_propose_asm(frontier: CoverageFrontier, history: list[dict[str, Any]], llm: Any) -> Stimulus:
    focus = frontier.focus_points[0] if frontier.focus_points else None
    target_mod = focus.module_name if focus else ""
    target_bits = tuple(p.bit_index for p in frontier.focus_points[:4])
    user_payload = {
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
    return guard_wfi_timing(parse_llm_stimulus(resp.content, target_module=target_mod, target_bits=target_bits))


def propose_stimuli(
    frontier: CoverageFrontier,
    history: list[dict[str, Any]],
    budget: int,
    llm: Any,
    tools: Any,
) -> list[Stimulus]:
    del tools
    if budget <= 0:
        return []
    return [llm_propose_asm(frontier, history, llm)]
'''


EVOLVED_H2_DISTILLED_IRQ_SWEEP = '''"""Living VEK280 RISC-V assembly verification harness (h_2: distilled irq_fast sweep)."""

from __future__ import annotations

import json
import re
from typing import Any

from gvh.types import CoverageFrontier, Stimulus

SYSTEM_PROMPT = (
    "You are a RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr) hardware verification "
    "engineer targeting an Ibex core on AMD Versal VEK280. "
    "Emit ONLY a JSON object with keys: tag (str), controls (dict of int), "
    "and asm (standard RISC-V assembly string, NOT C code). "
    "Always include `OBS_MAGIC` near the start of asm. Do not enable debug_req_enable."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\\s*(\\{.*?\\})\\s*```", cleaned, flags=re.S)
    blob = fence.group(1) if fence else cleaned
    start = blob.find("{")
    end = blob.rfind("}")
    if start != -1 and end != -1 and end > start:
        blob = blob[start : end + 1]
    data: dict[str, Any] = json.loads(blob)
    raw_ctrl = data.get("controls") or {}
    controls = {str(k): int(v) for k, v in raw_ctrl.items()}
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


def guard_wfi_timing(stim: Stimulus) -> Stimulus:
    if not re.search(r"\\bwfi\\b", stim.asm_code, flags=re.I):
        return stim
    ctrls = dict(stim.controls)
    irq_keys = (
        "irq_software_enable",
        "irq_timer_enable",
        "irq_external_enable",
        "irq_fast_enable",
        "irq_nm_enable",
    )
    if not any(int(ctrls.get(k, 0)) > 0 for k in irq_keys):
        ctrls["irq_timer_enable"] = 1
        ctrls.setdefault("event_cycle", 64)
        ctrls.setdefault("event_length", 12)
    return Stimulus(
        asm_code=stim.asm_code,
        controls=ctrls,
        tag=stim.tag,
        generator_name=stim.generator_name,
        target_bits=stim.target_bits,
        target_module=stim.target_module,
        used_llm=stim.used_llm,
        notes="wfi_guarded",
    )


def gen_irq_fast_sweep(history: list[dict[str, Any]], budget: int) -> list[Stimulus]:
    """Zero-LLM distilled parametric RISC-V assembly generator for irq_fast[0..14]."""
    seen_masks = {
        int(item.get("controls", {}).get("irq_fast_mask", 0))
        for item in history
        if item.get("controls", {}).get("irq_fast_enable")
    }
    out: list[Stimulus] = []
    for ch in range(15):
        mask = 1 << ch
        if mask in seen_masks:
            continue
        asm = (
            "OBS_MAGIC\\n"
            f"li   a0, 0x{(mask << 16):08x}\\n"
            "csrs mie, a0\\n"
            "csrsi mstatus, 8\\n"
            "wfi\\n"
            "csrr a1, mcause\\n"
            "OBS_PUT a1, 1\\n"
        )
        stim = Stimulus(
            asm_code=asm,
            controls={
                "irq_fast_enable": 1,
                "irq_fast_mask": mask,
                "event_cycle": 56,
                "event_length": 12,
            },
            tag=f"distilled_irq_fast_{ch}",
            generator_name="gen_irq_fast_sweep",
            target_module="ibex_controller",
            used_llm=False,
        )
        out.append(guard_wfi_timing(stim))
        if len(out) >= budget:
            break
    if not out:
        # Once all 15 channels are already attempted, emit one redundant probe so
        # the evolver can detect saturation and melt this generator.
        out.append(
            Stimulus(
                asm_code="OBS_MAGIC\\nWAIT_NOPS 4\\n",
                controls={"irq_fast_enable": 1, "irq_fast_mask": 1, "event_cycle": 56, "event_length": 12},
                tag="distilled_irq_fast_saturated",
                generator_name="gen_irq_fast_sweep",
                target_module="ibex_controller",
                used_llm=False,
            )
        )
    return out


def llm_propose_asm(frontier: CoverageFrontier, history: list[dict[str, Any]], llm: Any) -> Stimulus:
    focus = frontier.focus_points[0] if frontier.focus_points else None
    target_mod = focus.module_name if focus else ""
    target_bits = tuple(p.bit_index for p in frontier.focus_points[:4])
    user_payload = {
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
    return guard_wfi_timing(parse_llm_stimulus(resp.content, target_module=target_mod, target_bits=target_bits))


def propose_stimuli(
    frontier: CoverageFrontier,
    history: list[dict[str, Any]],
    budget: int,
    llm: Any,
    tools: Any,
) -> list[Stimulus]:
    del tools
    if budget <= 0:
        return []
    sweeps = gen_irq_fast_sweep(history, budget)
    if sweeps:
        return sweeps
    return [llm_propose_asm(frontier, history, llm)]
'''


EVOLVED_H3_CODE_MELTED = '''"""Living VEK280 RISC-V assembly verification harness (h_3: melted irq_fast_sweep)."""

from __future__ import annotations

import json
import re
from typing import Any

from gvh.types import CoverageFrontier, Stimulus

SYSTEM_PROMPT = (
    "You are a RISC-V (RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr) hardware verification "
    "engineer targeting an Ibex core on AMD Versal VEK280. "
    "Emit ONLY a JSON object with keys: tag (str), controls (dict of int), "
    "and asm (standard RISC-V assembly string, NOT C code). "
    "Always include `OBS_MAGIC` near the start of asm. Do not enable debug_req_enable."
)


def parse_llm_stimulus(raw_text: str, *, target_module: str = "", target_bits: tuple[int, ...] = ()) -> Stimulus:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\\s*(\\{.*?\\})\\s*```", cleaned, flags=re.S)
    blob = fence.group(1) if fence else cleaned
    start = blob.find("{")
    end = blob.rfind("}")
    if start != -1 and end != -1 and end > start:
        blob = blob[start : end + 1]
    data: dict[str, Any] = json.loads(blob)
    raw_ctrl = data.get("controls") or {}
    controls = {str(k): int(v) for k, v in raw_ctrl.items()}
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


def guard_wfi_timing(stim: Stimulus) -> Stimulus:
    if not re.search(r"\\bwfi\\b", stim.asm_code, flags=re.I):
        return stim
    ctrls = dict(stim.controls)
    irq_keys = (
        "irq_software_enable",
        "irq_timer_enable",
        "irq_external_enable",
        "irq_fast_enable",
        "irq_nm_enable",
    )
    if not any(int(ctrls.get(k, 0)) > 0 for k in irq_keys):
        ctrls["irq_timer_enable"] = 1
        ctrls.setdefault("event_cycle", 64)
        ctrls.setdefault("event_length", 12)
    return Stimulus(
        asm_code=stim.asm_code,
        controls=ctrls,
        tag=stim.tag,
        generator_name=stim.generator_name,
        target_bits=stim.target_bits,
        target_module=stim.target_module,
        used_llm=stim.used_llm,
        notes="wfi_guarded",
    )


def llm_propose_asm(frontier: CoverageFrontier, history: list[dict[str, Any]], llm: Any) -> Stimulus:
    focus = frontier.focus_points[0] if frontier.focus_points else None
    target_mod = focus.module_name if focus else ""
    target_bits = tuple(p.bit_index for p in frontier.focus_points[:4])
    user_payload = {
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
    return guard_wfi_timing(parse_llm_stimulus(resp.content, target_module=target_mod, target_bits=target_bits))


def propose_stimuli(
    frontier: CoverageFrontier,
    history: list[dict[str, Any]],
    budget: int,
    llm: Any,
    tools: Any,
) -> list[Stimulus]:
    del tools
    if budget <= 0:
        return []
    return [llm_propose_asm(frontier, history, llm)]
'''


class TestCompilerAndToolchain(unittest.TestCase):
    def test_simulated_asm_macros_and_rv32_encoding(self) -> None:
        comp = SimulatedAsmCompiler()
        asm = """
        OBS_MAGIC
        li a0, 0x12345678
        li a1, 0x00000001
        add a2, a0, a1
        OBS_PUT a2, 1
        mul a3, a0, a1
        sh2add a4, a1, a0
        csrr a5, misa
        """
        res = comp.compile(asm)
        self.assertTrue(res.ok, res.error_message)
        self.assertGreaterEqual(len(res.words), 10)
        # Verify OBS_MAGIC executes to 0x50434F56 in simulated core
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        target = SimulatedIbexTarget(slicer)
        run_res = target.run_program(res.words, controls={})
        self.assertTrue(run_res.accepted)
        self.assertEqual(run_res.response.observation[0], OBSERVATION_MAGIC)
        self.assertEqual(run_res.response.observation[1], 0x12345679)

    def test_rejects_c_code_explicitly(self) -> None:
        c_src = '#include <stdint.h>\nint main(void) { return 0; }\n'
        for compiler in (SimulatedAsmCompiler(), GccRiscvAsmCompiler()):
            res = compiler.compile(c_src)
            self.assertFalse(res.ok)
            self.assertEqual(res.error_kind, "non_assembly_source")

    def test_rejects_image_over_8kib_limit(self) -> None:
        comp = SimulatedAsmCompiler()
        huge_asm = "OBS_MAGIC\n.rept 2000\nnop\n.endr\n"
        res = comp.compile(huge_asm)
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, "image_too_large")

    def test_rvc_halfword_padding_and_gcc_command_format(self) -> None:
        # 6 bytes (one 32-bit word + one 16-bit compressed halfword) -> padded with 0x0001 c.nop
        words = binary_to_rv32_words(b"\x13\x00\x00\x00\x01\x45")
        self.assertEqual(len(words), 2)
        self.assertEqual(words[0], 0x00000013)
        self.assertEqual(words[1], 0x00014501)

        gcc = GccRiscvAsmCompiler(gcc_bin="/opt/gcc/riscv-none-elf-gcc", objcopy_bin="/opt/gcc/riscv-none-elf-objcopy")
        cmd = gcc.build_gcc_command(Path("/tmp/a.S"), Path("/tmp/link.ld"), Path("/tmp/a.elf"))
        self.assertIn("-march=rv32imc_zicsr_zifencei_zba_zbb_zbc_zbs", cmd)
        self.assertIn("-mabi=ilp32", cmd)
        self.assertIn("-nostdlib", cmd)
        wrapped = wrap_assembly_source("OBS_MAGIC\nnop")
        self.assertGreater(ASM_PREAMBLE_LINE_COUNT, 10)
        self.assertIn("_start:", wrapped)
        self.assertIn("OBS_MAGIC", wrapped)

    def test_syntax_error_reports_line_number(self) -> None:
        comp = SimulatedAsmCompiler()
        res = comp.compile("OBS_MAGIC\nnop\nbogus_op a0, a1\n")
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, "asm_syntax_error")
        self.assertEqual(res.error_line, 3)


class TestRtlSlicerRealMetadata(unittest.TestCase):
    def test_loads_real_1168_points_and_regions(self) -> None:
        self.assertTrue(BITMAP_MAP_PATH.is_file(), f"missing {BITMAP_MAP_PATH}")
        slicer = RtlSlicer.from_paths(BITMAP_MAP_PATH, pcov_build_dir=LOCAL_PCOV_DATA_DIR)
        self.assertEqual(slicer.total_points, 1168)
        self.assertEqual(len(slicer.points_by_bit), 1168)

        # Verify source_regions joined cleanly (source_location populated)
        with_locs = sum(1 for p in slicer.points_by_bit.values() if p.source_locations)
        self.assertGreater(with_locs, 1000)

        frontier = slicer.build_frontier(bytes(146), round_index=1, focus_limit=10)
        self.assertEqual(frontier.covered_points, 0)
        self.assertEqual(frontier.uncovered_count, 1168)
        self.assertEqual(len(frontier.focus_points), 10)
        summary = frontier.to_prompt_summary()
        self.assertTrue(summary["top_module_gaps"])
        self.assertTrue(summary["focus_points"][0]["locations"])

    def test_rtl_source_excerpt_slicing_and_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sv_dir = Path(tmp)
            # Create a dummy ibex_controller.sv long enough to slice
            fake_lines = [f"// line {i} assign ctrl_sig_{i} = irq_fast_i;" for i in range(1, 500)]
            (sv_dir / "ibex_controller.sv").write_text("\n".join(fake_lines) + "\n", encoding="utf-8")
            slicer = RtlSlicer.from_paths(
                BITMAP_MAP_PATH,
                pcov_build_dir=LOCAL_PCOV_DATA_DIR,
                rtl_source_dirs=[sv_dir],
            )
            ctrl_bit = slicer.bits_by_module["ibex_controller"][0]
            pt = slicer.get_point(ctrl_bit, include_excerpt=True)
            self.assertIsNotNone(pt)
            assert pt is not None
            self.assertIn("ibex_controller.sv", pt.rtl_excerpt)
            self.assertIn(">>", pt.rtl_excerpt)


class TestTracerAndAstAuditor(unittest.TestCase):
    def test_seed_passes_ast_audit(self) -> None:
        rep = audit_harness_source(SEED_HARNESS_SOURCE, SEED_HARNESS_SOURCE)
        self.assertTrue(rep.ok, rep.errors)

    def test_rejects_mutable_module_level_global(self) -> None:
        bad = SEED_HARNESS_SOURCE + "\nSECRET_CACHE = {}\n"
        rep = audit_harness_source(SEED_HARNESS_SOURCE, bad)
        self.assertFalse(rep.ok)
        self.assertTrue(any("mutable module-level state" in e for e in rep.errors), rep.errors)

    def test_rejects_dangerous_imports_and_eval(self) -> None:
        bad_imp = "import os\n" + SEED_HARNESS_SOURCE
        rep1 = audit_harness_source(SEED_HARNESS_SOURCE, bad_imp)
        self.assertFalse(rep1.ok)
        self.assertTrue(any("disallowed import" in e for e in rep1.errors))

        bad_eval = SEED_HARNESS_SOURCE.replace("del tools", "eval('1+1')")
        rep2 = audit_harness_source(SEED_HARNESS_SOURCE, bad_eval)
        self.assertFalse(rep2.ok)
        self.assertTrue(any("forbidden builtin call" in e for e in rep2.errors))

    def test_rejects_out_of_scope_edit_and_allows_deletion(self) -> None:
        # Modifying parse_llm_stimulus when only propose_stimuli is allowed -> rejected
        modified_parse = SEED_HARNESS_SOURCE.replace('tag = str(data.get("tag") or "llm_asm")', 'tag = "hacked"')
        rep_oob = audit_harness_source(
            SEED_HARNESS_SOURCE,
            modified_parse,
            allowed_edit_funcs={"propose_stimuli"},
        )
        self.assertFalse(rep_oob.ok)
        self.assertTrue(any("out-of-scope" in e for e in rep_oob.errors))

        # Deleting gen_irq_fast_sweep from h_2 -> h_3 -> explicitly allowed!
        rep_del = audit_harness_source(
            EVOLVED_H2_DISTILLED_IRQ_SWEEP,
            EVOLVED_H3_CODE_MELTED,
            allowed_edit_funcs={"propose_stimuli", "gen_irq_fast_sweep"},
            allow_delete=True,
        )
        self.assertTrue(rep_del.ok, rep_del.errors)
        self.assertEqual(rep_del.deleted_functions, ("gen_irq_fast_sweep",))

    def test_function_tracer_records_call_dag(self) -> None:
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        frontier = slicer.build_frontier(bytes(146), round_index=1)
        mock_llm = MockLLMClient(
            lambda _msgs, _role: '{"tag": "t0", "controls": {}, "asm": "OBS_MAGIC\\nnop\\n"}'
        )
        with tempfile.TemporaryDirectory() as tmp:
            lh = LivingHarness(Path(tmp) / "harness")
            stims, trace = lh.invoke(frontier, [], 2, mock_llm, None)
            self.assertEqual(len(stims), 1)
            self.assertIn("propose_stimuli", trace.called_functions)
            self.assertIn("llm_propose_asm", trace.called_functions)
            self.assertIn("parse_llm_stimulus", trace.called_functions)
            self.assertIn(("propose_stimuli", "llm_propose_asm"), trace.call_edges)


class TestOpenAICompatibleHttpClient(unittest.TestCase):
    def test_third_party_endpoint_headers_and_ledger(self) -> None:
        captured: list[dict[str, Any]] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                reply = {
                    "model": body["model"],
                    "choices": [{"message": {"role": "assistant", "content": "ok-reply"}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                }
                raw = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            cfg = LLMConfig(
                base_url=f"http://127.0.0.1:{port}/custom/v1",
                api_key="test-third-party-key",
                model="deepseek-v4.1-flash",
                evolver_model="deepseek-v4.1",
                reasoning_effort="high",
            )
            client = OpenAICompatibleClient(cfg)
            r1 = client.chat([{"role": "user", "content": "hi"}], role="stimulus")
            r2 = client.chat([{"role": "user", "content": "evolve"}], role="evolver")
            self.assertEqual(r1.content, "ok-reply")
            self.assertEqual(r2.model, "deepseek-v4.1")
            self.assertEqual(client.ledger.calls, 2)
            self.assertEqual(client.ledger.total_tokens, 300)
            self.assertEqual(captured[0]["path"], "/custom/v1/chat/completions")
            self.assertEqual(captured[0]["auth"], "Bearer test-third-party-key")
            self.assertEqual(captured[0]["body"]["model"], "deepseek-v4.1-flash")
            self.assertEqual(captured[1]["body"]["model"], "deepseek-v4.1")
            self.assertEqual(captured[0]["body"]["reasoning_effort"], "high")
        finally:
            server.shutdown()
            server.server_close()

    def test_empty_api_key_raises_clean_error(self) -> None:
        client = OpenAICompatibleClient(LLMConfig(base_url="http://127.0.0.1:9/v1", api_key=""))
        with self.assertRaises(LLMClientError):
            client.chat([{"role": "user", "content": "hi"}])


class TestE2ESelfEvolutionAndRollback(unittest.TestCase):
    def test_full_lifecycle_timeout_repair_distillation_and_code_melting(self) -> None:
        """E2E: h_0 -> (WFI timeout repair) h_1 -> (irq_fast distill) h_2 -> (zero-LLM sweep) -> (code melt) h_3."""
        slicer = RtlSlicer.from_paths(BITMAP_MAP_PATH, pcov_build_dir=LOCAL_PCOV_DATA_DIR)
        target = SimulatedIbexTarget(slicer)
        compiler = SimulatedAsmCompiler()

        stim_call_idx = {"n": 0}
        evo_calls: list[str] = []

        def scripted_llm(messages: Sequence[Mapping[str, str]], role: str) -> str:
            user_text = messages[-1]["content"]
            if role == "stimulus":
                stim_call_idx["n"] += 1
                n = stim_call_idx["n"]
                if n == 1:
                    # Round 1: emits unguarded WFI (no IRQ enabled) -> triggers 1M-cycle dut_timeout!
                    return json.dumps(
                        {
                            "tag": "r1_unguarded_wfi",
                            "controls": {},
                            "asm": "OBS_MAGIC\nwfi\naddi a0, zero, 1\nOBS_PUT a0, 1\n",
                        }
                    )
                if n == 2:
                    # Round 2 (under h_1): expensive LLM wins on irq_fast channel 0 -> distillation candidate!
                    return json.dumps(
                        {
                            "tag": "r2_irq_fast_ch0",
                            "controls": {
                                "irq_fast_enable": 1,
                                "irq_fast_mask": 1,
                                "event_cycle": 56,
                                "event_length": 12,
                            },
                            "asm": "OBS_MAGIC\nli a0, 0x00010000\ncsrs mie, a0\ncsrs mstatus, 8\nwfi\n",
                        }
                    )
                # Later rounds after h_3 code melting: explore deep semantic combo hole
                return json.dumps(
                    {
                        "tag": f"r{n}_deep_combo",
                        "controls": {"irq_timer_enable": 1, "event_cycle": 48, "event_length": 12},
                        "asm": (
                            "OBS_MAGIC\n"
                            "li a0, 7\nli a1, 9\nmul a2, a0, a1\n"
                            "bne a2, zero, done_lbl\nnop\ndone_lbl:\nOBS_PUT a2, 2\n"
                        ),
                    }
                )

            # Evolver role
            evo_calls.append(user_text)
            if "dut_timeout_repair" in user_text:
                return f"```python\n{EVOLVED_H1_WFI_GUARD}\n```"
            if "llm_distill" in user_text:
                return f"```python\n{EVOLVED_H2_DISTILLED_IRQ_SWEEP}\n```"
            if "code_melting" in user_text:
                return f"```python\n{EVOLVED_H3_CODE_MELTED}\n```"
            return f"```python\n{EVOLVED_H3_CODE_MELTED}\n```"

        llm = MockLLMClient(scripted_llm, tokens_per_call=1500)

        # Gate-2 evaluator that tests both compile/control sanity and real simulated timeout/gain on a clone
        def gate_evaluator(mod: Any, _path: Path, frontier: Any, history: list[dict[str, Any]], failures: Any) -> CandidateEvalMetrics:
            # Verify WFI guard directly when failure_window had a dut_timeout
            fixed_timeout = 0
            if hasattr(mod, "guard_wfi_timing"):
                probe_wfi = Stimulus(asm_code="OBS_MAGIC\nwfi\n", controls={}, tag="probe", generator_name="probe")
                guarded = mod.guard_wfi_timing(probe_wfi)
                cres_g = compiler.compile(guarded.asm_code)
                if cres_g.ok:
                    sim_g = target.run_program(cres_g.words, controls=guarded.controls)
                    if sim_g.accepted:
                        fixed_timeout = 1

            class _Stub:
                def __init__(self) -> None:
                    self.calls = 0

                def chat(self, _m: Any, **_k: Any) -> Any:
                    self.calls += 1

                    class _R:
                        content = '{"tag": "stub", "controls": {}, "asm": "OBS_MAGIC\\naddi a0, zero, 1\\n"}'

                    return _R()

            stub = _Stub()
            stims = mod.propose_stimuli(frontier, list(history[-20:]), 4, stub, None)
            compile_ok = 0
            reg_fail = 0
            zero_llm_hits = 0
            for s in stims:
                cres = compiler.compile(s.asm_code)
                if not cres.ok:
                    reg_fail += 1
                    continue
                compile_ok += 1
                res = target.run_program(cres.words, controls=s.controls)
                if not res.accepted:
                    reg_fail += 1
                    continue
                if not s.used_llm and "saturated" not in s.tag:
                    zero_llm_hits += res.response.bitmap_popcount

            # During saturation, score of redundant saturated generator equals lean h_3 fallback,
            # allowing Pareto code-melting acceptance when gen_irq_fast_sweep is deleted!
            score = compile_ok * 1.0 + fixed_timeout * 10.0 + zero_llm_hits * 0.5 - reg_fail * 20.0
            if all("saturated" in s.tag for s in stims):
                score = 1.0  # saturated redundant stub has no extra value over lean h_3
            elif stub.calls == 1 and compile_ok == 1 and reg_fail == 0:
                score = 1.0 + fixed_timeout * 10.0
            return CandidateEvalMetrics(
                score=score,
                stimuli_count=len(stims),
                compile_ok_count=compile_ok,
                regression_failures=reg_fail,
                llm_calls=stub.calls,
                estimated_new_points=zero_llm_hits,
            )

        with tempfile.TemporaryDirectory() as tmp:
            cfg = CampaignConfig(
                max_rounds=10,
                stimuli_per_round=5,
                epsilon_bare_probe=0.0,
                evolver=EvolverConfig(
                    timeout_triggers_immediately=True,
                    distill_min_new_points=3,
                    saturation_zero_gain_calls=2,
                    stall_trigger_threshold=99,
                    min_rounds_between_evolutions=1,
                ),
            )
            campaign = GvhCampaign(
                out_dir=Path(tmp) / "run_e2e",
                runner=target,
                compiler=compiler,
                slicer=slicer,
                llm=llm,
                config=cfg,
                candidate_evaluator=gate_evaluator,
            )
            summary = campaign.run()

            # 1. Exactly 1 initial timeout (round 1), zero timeouts afterwards
            self.assertEqual(summary["dut_timeouts"], 1, campaign.evolver.decisions)
            # 2. Evolved across all 3 stages: h_0 -> h_1 -> h_2 -> h_3
            self.assertEqual(summary["harness_final_version"], 3, campaign.evolver.decisions)
            self.assertEqual(summary["evolutions_accepted"], 3)
            self.assertGreaterEqual(summary["code_melting_accepts"], 1)
            # 3. Zero-LLM distilled generator swept remaining 14 irq_fast channels (14 * 3 = 42+ pts)
            self.assertGreaterEqual(summary["zero_llm_stimuli"], 14)
            self.assertGreaterEqual(summary["zero_llm_points_gained"], 42)
            # 4. Final harness melted gen_irq_fast_sweep away
            self.assertNotIn("def gen_irq_fast_sweep", campaign.harness.source)
            self.assertIn("def guard_wfi_timing", campaign.harness.source)
            # 5. Artifacts (.S + .ctrl) and reports persisted cleanly
            self.assertTrue((Path(tmp) / "run_e2e" / "reports" / "summary.json").is_file())
            self.assertTrue((Path(tmp) / "run_e2e" / "harness" / "versions" / "h_003.py").is_file())
            s_files = list((Path(tmp) / "run_e2e" / "artifacts").glob("*.S"))
            self.assertGreaterEqual(len(s_files), 16)

    def test_fault_injection_gates_reject_and_atomically_rollback(self) -> None:
        """Bad patches (syntax error, mutable global, regression) must be rejected without touching h_t."""
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        frontier = slicer.build_frontier(bytes(146), round_index=1)
        compiler = SimulatedAsmCompiler()

        bad_patches = [
            # 1. Syntax error
            "def propose_stimuli(frontier, history, budget, llm, tools):\n    return [(\n",
            # 2. Mutable module-level global (GH v2 Prop. 4 violation)
            SEED_HARNESS_SOURCE + "\nLEAKY_STATE = []\n",
            # 3. Valid syntax & audit, but breaks compilation (emits C code -> Gate 3 regression!)
            SEED_HARNESS_SOURCE.replace(
                "return [llm_propose_asm(frontier, history, llm)]",
                'return [Stimulus(asm_code="int main() { return 0; }", controls={}, tag="bad_c", generator_name="propose_stimuli")]',
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            lh = LivingHarness(Path(tmp) / "harness")
            original_source = lh.source
            for idx, bad_src in enumerate(bad_patches):
                mock_llm = MockLLMClient(lambda _m, _r, src=bad_src: f"```python\n{src}\n```")

                def eval_fn(mod: Any, _p: Path, fr: Any, hist: list[dict[str, Any]], _f: Any) -> CandidateEvalMetrics:
                    stub = MockLLMClient(lambda _m, _r: '{"tag":"ok","controls":{},"asm":"OBS_MAGIC\\nnop\\n"}')
                    stims = mod.propose_stimuli(fr, hist, 1, stub, None)
                    ok_cnt = sum(1 for s in stims if compiler.compile(s.asm_code).ok)
                    fail_cnt = len(stims) - ok_cnt
                    return CandidateEvalMetrics(
                        score=float(ok_cnt - fail_cnt * 10),
                        stimuli_count=len(stims),
                        compile_ok_count=ok_cnt,
                        regression_failures=fail_cnt,
                        llm_calls=stub.ledger.calls,
                        estimated_new_points=0,
                    )

                evolver = HarnessEvolver(lh, mock_llm, eval_fn, config=EvolverConfig(min_rounds_between_evolutions=0))
                dec = evolver.maybe_evolve(
                    round_index=idx + 1,
                    frontier=frontier,
                    history=[],
                    zero_gain_streak=5,
                    force_reason=f"fault_inject_{idx}",
                )
                self.assertTrue(dec.attempted)
                self.assertFalse(dec.accepted, f"fault {idx} should have been rejected")
                self.assertTrue(dec.rolled_back)
                self.assertEqual(lh.version, 0)
                self.assertEqual(lh.source, original_source)
                self.assertEqual(lh.active_path.read_text(encoding="utf-8"), original_source)


class TestIntegrationWithFrozenVek280NativeJtag(unittest.TestCase):
    def test_campaign_runs_directly_over_vek280_runner_and_fake_hardware(self) -> None:
        """Verify zero-adapter integration with frozen vek280-native-jtag/host/Vek280Runner."""
        self.assertTrue(BASE_JTAG_REPO.is_dir(), f"missing frozen base repo {BASE_JTAG_REPO}")
        vek_host = import_vek280_host(BASE_JTAG_REPO)
        # Load FakeAvpHardware + FakeXSDBSession directly by file path to avoid `tests` package name collision
        fh_path = BASE_JTAG_REPO / "tests" / "fake_hardware.py"
        spec = importlib.util.spec_from_file_location("_base_fake_hardware", str(fh_path))
        assert spec is not None and spec.loader is not None
        fh_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fh_mod)
        FakeAvpHardware = fh_mod.FakeAvpHardware
        FakeXSDBSession = fh_mod.FakeXSDBSession

        hw = FakeAvpHardware()
        transport = vek_host.JtagTransport(session=FakeXSDBSession(hw))
        bmap = vek_host.load_bitmap_map(BITMAP_MAP_PATH)
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        compiler = SimulatedAsmCompiler()

        # Verify custom ReferenceOracle hook is invoked too
        ref_oracle_calls = {"count": 0}

        def custom_ref_oracle(stim: Stimulus, words: Sequence[int], run_res: Any) -> OracleVerdict:
            ref_oracle_calls["count"] += 1
            self.assertGreater(len(words), 0)
            self.assertEqual(run_res.transport, "jtag")
            return OracleVerdict(passed=True, reason="ref_ok")

        mock_llm = MockLLMClient(
            lambda _m, _r: json.dumps(
                {
                    "tag": "jtag_integration_asm",
                    "controls": {"mem_wait_cycles": 2},
                    "asm": "OBS_MAGIC\naddi a0, zero, 42\nOBS_PUT a0, 1\n",
                }
            )
        )

        with tempfile.TemporaryDirectory() as tmp:
            with vek_host.Vek280Runner(
                transport,
                timeout_s=5.0,
                poll_interval_s=0.001,
                reset_delay_s=0.0,
                bitmap_map=bmap,
            ) as runner:
                campaign = GvhCampaign(
                    out_dir=Path(tmp) / "jtag_int",
                    runner=runner,
                    compiler=compiler,
                    slicer=slicer,
                    llm=mock_llm,
                    config=CampaignConfig(max_rounds=2, stimuli_per_round=1, epsilon_bare_probe=0.0),
                    reference_oracle=custom_ref_oracle,
                )
                summary = campaign.run()

            self.assertEqual(summary["rounds_completed"], 2)
            self.assertEqual(summary["oracle_passed"], 2)
            self.assertGreater(summary["covered_points"], 0)
            self.assertEqual(ref_oracle_calls["count"], 2)
            self.assertEqual(hw.doorbell_count, 2)

    def test_launch_script_is_unix_lf_and_has_no_hardcoded_secret(self) -> None:
        sh = AGENT_ROOT / "run_on_g10_example.sh"
        raw = sh.read_bytes()
        self.assertNotIn(b"\r\n", raw, "run_on_g10_example.sh must use pure Unix LF newlines")
        text = raw.decode("utf-8")
        self.assertIn("GVH_API_BASE_URL", text)
        self.assertIn("GVH_API_KEY", text)
        self.assertNotIn("sk-", text)
        self.assertNotIn("u200", text.lower(), "VEK280 launch script must not depend on legacy U200 paths")

    def test_extract_python_source_preserves_embedded_triple_backticks(self) -> None:
        reply = f"Here is the updated harness:\n```python\n{SEED_HARNESS_SOURCE}```\nDone."
        extracted = extract_python_source(reply)
        self.assertIn("def propose_stimuli(", extracted)
        self.assertIn("def parse_llm_stimulus(", extracted)
        rep = audit_harness_source(SEED_HARNESS_SOURCE, extracted)
        self.assertTrue(rep.ok, rep.errors)

    def test_default_static_dryrun_evaluator_scores_distilled_and_rejects_bad_controls(self) -> None:
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        frontier = slicer.build_frontier(bytes(146), round_index=1)
        compiler = SimulatedAsmCompiler()
        evaluator = make_static_dryrun_evaluator(
            compiler,
            GvhCampaign._default_control_validator,
            None,
            budget=4,
        )
        with tempfile.TemporaryDirectory() as tmp:
            h0 = LivingHarness(Path(tmp) / "h0", initial_source=SEED_HARNESS_SOURCE)
            h2 = LivingHarness(Path(tmp) / "h2", initial_source=EVOLVED_H2_DISTILLED_IRQ_SWEEP)
            assert h0._module is not None and h2._module is not None
            m0 = evaluator(h0._module, h0.active_path, frontier, [], ())
            m2 = evaluator(h2._module, h2.active_path, frontier, [], ())
            self.assertEqual(m0.regression_failures, 0)
            self.assertEqual(m2.regression_failures, 0)
            self.assertEqual(m2.llm_calls, 0)
            self.assertGreater(m2.score, m0.score)

            # A harness emitting forbidden debug_req_enable=1 must get penalized as regression failure
            bad_src = SEED_HARNESS_SOURCE.replace(
                "return [llm_propose_asm(frontier, history, llm)]",
                'return [Stimulus(asm_code="OBS_MAGIC\\nnop\\n", controls={"debug_req_enable": 1}, tag="dbg", generator_name="propose_stimuli")]',
            )
            hbad = LivingHarness(Path(tmp) / "hbad", initial_source=bad_src)
            assert hbad._module is not None
            mbad = evaluator(hbad._module, hbad.active_path, frontier, [], ())
            self.assertGreater(mbad.regression_failures, 0)

    def test_epsilon_bare_probe_path(self) -> None:
        slicer = RtlSlicer(BITMAP_MAP_PATH)
        target = SimulatedIbexTarget(slicer)
        compiler = SimulatedAsmCompiler()
        mock_llm = MockLLMClient(
            lambda _m, _r: json.dumps(
                {"tag": "bare_probe_alu", "controls": {}, "asm": "OBS_MAGIC\nsh2add a0, a1, a2\n"}
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CampaignConfig(
                max_rounds=2,
                stimuli_per_round=1,
                epsilon_bare_probe=1.0,
                evolver=EvolverConfig(
                    distill_min_new_points=999,
                    stall_trigger_threshold=999,
                ),
            )
            campaign = GvhCampaign(
                out_dir=Path(tmp) / "probe_run",
                runner=target,
                compiler=compiler,
                slicer=slicer,
                llm=mock_llm,
                config=cfg,
                initial_harness_source=EVOLVED_H1_WFI_GUARD,
            )
            campaign.harness.version = 1  # activate epsilon_bare_probe branch
            summary = campaign.run()
            self.assertEqual(summary["rounds_completed"], 2)
            self.assertTrue(any(r.generator_name == "epsilon_bare_probe" for r in campaign.records))


if __name__ == "__main__":
    unittest.main()
