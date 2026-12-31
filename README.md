# VEK280 Growing Verification Harness Platform (`vek280-gvh-platform`)

A two-layer, self-evolving hardware verification platform for **AMD Versal VEK280 (`xcve2802-vsvh1760-2MP-e-S`) + Ibex RISC-V (1168 PCOV control-path points)**, bringing the **Growing Harness (v1 + v2)** paradigm from software agents to real FPGA silicon verification.

Instead of relying on static prompts or 800+ KB hand-crafted scripts, the living verification harness (`stimulus_harness.py`) starts from a ~110-LOC strategy-free seed (`h_0`) and organically evolves **zero-LLM parameterized RISC-V assembly (`.S`) generators**, failure guardrails, and **code-melting** prunings directly from hardware execution feedback.

---

## Repository Layout

| Directory | Role | Verification Status |
| :--- | :--- | :--- |
| [`vek280-native-jtag/`](vek280-native-jtag/) | **Layer 0 — Pure VEK280 Hardware & Execution Base**: native USB-JTAG (`JtagTransport`, default) + preserved peer PCIe (`XdmaTransport`), Vivado 2024.2 Versal BD builder (`--mode jtag` default / `--mode dual-qdma`), 4 Versal anti-deadlock guardrails, and frozen `avp_csr.sv` / `avp_ibex_pcov_mvp.sv` wire ABI. | **17/17 offline unit tests PASS**; **VEK280 hardware Level-3 smoke 11/11 PASS** (160+ consecutive hardware runs with 0 JTAG errors). |
| [`vek280-gvh-agent/`](vek280-gvh-agent/) | **Layer 1 — Pure RISC-V `.S` Self-Evolving Verification Framework**: GNU RISC-V assembly compiler chain (`rv32imc_zicsr_zifencei_zba_zbb_zbc_zbs`, C code explicitly rejected), 1168-point PCOV RTL slicer (optional SystemVerilog source excerpts & 50-line region grouping), `sys.setprofile` call DAG tracer, AST safety auditor, function-level patch evolver with 3-gate rollback & live tie-break probe, and OpenAI-compatible SSE HTTP client. | **34/34 offline E2E tests PASS** (Windows & Linux Python 3.15 + xPack `riscv-none-elf-gcc` 15.2.0). |
| [`experiments/`](experiments/) | **Real VEK280 50-Round Hardware Run Archives (Runs 1–4)**: `summary.json`, `evolution_log.jsonl`, and evolved `stimulus_harness.py` snapshots across black-box and white-box runs. | Real VEK280 silicon runs archived (0 JTAG errors). |

---

## Real VEK280 Hardware Results (Single-Run 50-Round Metrics, `deepseek-v4.1-flash-1214`)

| Run | Setting | Coverage (Single Run) | Wall Time | Hardware / API Errors | Archive |
| :--- | :--- | ---: | ---: | ---: | :--- |
| Legacy Static Baseline | Static two-agent white-box scripts | 821 / 1168 (70.29%) | 4.63 h | R44 WFI timeout | — |
| **Run 1** (`v1.0`) | Cold start (`h_0`), no RTL source | 598 / 1168 (51.20%) | 45.5 min | 0 / 0 | [`2026-12-30-overnight-v1/`](experiments/2026-12-30-overnight-v1/) |
| **Run 2** (`v1.0`) | Cold start (`h_0`), no RTL source (repeat) | 616 / 1168 (52.74%) | 27.6 min | 0 / 0 | [`2026-12-31-run2-blackbox/`](experiments/2026-12-31-run2-blackbox/) |
| **Run 3** (`v1.1`) | RTL excerpts + control-channel feedback + warm start (`h_15`) | 679 / 1168 (58.13%) | 44.9 min | 0 / 0 | [`2026-12-31-run3-whitebox/`](experiments/2026-12-31-run3-whitebox/) |
| **Run 4** (`v2.0`) | Grouped RTL excerpts + function-level patch + repair-loop fix + warm start (`h_003`) | **813 / 1168 (69.61%)** | **29.5 min** | **0 / 0** | [`2026-12-31-run4-whitebox-813pts/`](experiments/2026-12-31-run4-whitebox-813pts/) |

- **Speedup**: Run 4 reached **813 / 1168 (69.61%)** in **29.5 minutes** (**9.4× faster** than the 4.63-hour legacy static baseline), with `ibex_cs_registers` reaching **212 / 257 (82.5%)** and all **17 / 17** external hardware event/wait controls exercised.
- **Zero-LLM Execution Share**: In Run 4, 118 of 139 stimuli were produced by evolved zero-LLM Python assembly generators (+563 points), while 21 live LLM stimuli added +250 points.

---

## Quick Start

### 1. Run Offline Test Suites (No Hardware Required)

```bash
# Layer 0: VEK280 Native JTAG/XDMA Base (17 tests)
cd vek280-native-jtag
python3 -m unittest discover -s tests -v

# Layer 1: GVH Self-Evolving Framework (34 tests)
cd ../vek280-gvh-agent
python3 -m unittest discover -s tests -v
```

### 2. Run on Real VEK280 Hardware

```bash
# Step 1: Verify native JTAG handshake & built-in RV32I smoke
cd vek280-native-jtag
bash tests/verify_on_g10.sh level3

# Step 2: Configure any OpenAI-compatible endpoint via environment variables (never hardcode keys)
export GVH_API_BASE_URL="https://<your-openai-compatible-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash-1214"
export GVH_EVOLVER_MODEL="deepseek-v4.1-flash-1214"

cd ../vek280-gvh-agent
ROUNDS=50 STIMULI_PER_ROUND=4 bash run_on_g10_example.sh
```
