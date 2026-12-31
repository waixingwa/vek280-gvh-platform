# VEK280 Growing Verification Harness (`vek280-gvh-platform`)

A self-evolving RISC-V hardware verification framework for **AMD Versal VEK280 + Ibex RISC-V (1168 PCOV control-path points)**.

Starting from a minimal ~110-LOC strategy-free seed (`h_0`), the verification harness (`stimulus_harness.py`) reads uncovered RTL source regions and hardware execution feedback to organically grow, refine, and prune parameterized zero-LLM RISC-V assembly (`.S`) generators.

---

## Repository Structure

```text
vek280-gvh-platform/
├── vek280-gvh-agent/
│   ├── gvh/          # Self-evolving verification engine (compiler, RTL slicer, tracer, AST auditor, patch evolver)
│   ├── host/         # Board communication protocol & runner (JTAG / XDMA)
│   ├── data/         # 1168-point PCOV bitmap & source-region metadata
│   ├── tests/        # 34 offline unit & E2E tests
│   └── run_on_g10_example.sh
└── experiments/      # Archived 50-round real VEK280 hardware runs (Runs 1–4)
```

---

## Real VEK280 Hardware Results (Single-Run 50-Round Metrics, `deepseek-v4.1-flash-1214`)

| Run | Setting | Coverage (Single Run) | Wall Time | Hardware / API Errors | Archive |
| :--- | :--- | ---: | ---: | ---: | :--- |
| Legacy Static Baseline | Static two-agent white-box scripts | 821 / 1168 (70.29%) | 4.63 h | R44 WFI timeout | — |
| **Run 1** | Cold start (`h_0`), no RTL source | 598 / 1168 (51.20%) | 45.5 min | 0 / 0 | [`2026-12-30-overnight-v1/`](experiments/2026-12-30-overnight-v1/) |
| **Run 2** | Cold start (`h_0`), no RTL source (repeat) | 616 / 1168 (52.74%) | 27.6 min | 0 / 0 | [`2026-12-31-run2-blackbox/`](experiments/2026-12-31-run2-blackbox/) |
| **Run 3** | RTL excerpts + control feedback + warm start (`h_15`) | 679 / 1168 (58.13%) | 44.9 min | 0 / 0 | [`2026-12-31-run3-whitebox/`](experiments/2026-12-31-run3-whitebox/) |
| **Run 4** | Grouped RTL excerpts + function-level patch + warm start (`h_003`) | **813 / 1168 (69.61%)** | **29.5 min** | **0 / 0** | [`2026-12-31-run4-whitebox-813pts/`](experiments/2026-12-31-run4-whitebox-813pts/) |

> **Reasoning effort**: Runs 1–4 above were measured with `reasoning_effort="off"`; the default for DeepSeek is now set to **`high`** (`GVH_REASONING_EFFORT=high`).

---

## Quick Start

### 1. Run Offline Tests (No Hardware Required)

```bash
cd vek280-gvh-agent
python3 -m unittest discover -s tests -v
```

### 2. Run on VEK280 Hardware

```bash
export GVH_API_BASE_URL="https://<your-openai-compatible-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash-1214"
export GVH_EVOLVER_MODEL="deepseek-v4.1-flash-1214"
export GVH_REASONING_EFFORT="high"

cd vek280-gvh-agent
ROUNDS=50 STIMULI_PER_ROUND=4 bash run_on_g10_example.sh
```
