# VEK280 Growing Verification Harness (GVH Stage 1)

面向 **AMD Versal VEK280 + Ibex RISC-V（PCOV 1168 控制路径点）** 的自演化硬件验证框架（融合 Growing Harness v1 与 v2 核心机制）。

## 设计要点

1. **纯标准 RISC-V 汇编（`.S`）激励，零 C 语言生成**：
   - 所有激励均以标准 RISC-V 汇编（RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr）+ 18 字段硬件控制字典（`.ctrl`）直接输出；
   - `gvh/compiler.py` 自动附带极简 `0x00000200` 启动脚手架与观测宏（`OBS_MAGIC`、`OBS_PUT reg, slot`、`WAIT_NOPS count`），处理 RVC 16-bit 尾部对齐，调用 `riscv-none-elf-gcc` + `riscv-none-elf-objcopy` 直接产出机器码词序列，并拦截误输出的 C 代码及超 8 KiB 镜像。
2. **无缝对接冻结底座 `vek280-native-jtag`**：
   - 不修改 `vek280-native-jtag` 中任何文件；直接通过 `Vek280Runner.run_program()` 下发测试；
   - 默认使用原生纯 **USB-JTAG**（`--transport jtag`），平级保留 **XDMA**（`--transport xdma`）。
3. **GH v1 + GH v2 混合自演化**：
   - 从极简无策略活体种子 `h_0`（~60 行）起步；
   - `gvh/tracer.py` 基于 `sys.setprofile` 做函数级调用 DAG 归因，配合 Python AST 安全审计器（强制禁止模块级隐式可变全局状态、校验白名单导入与局部修改面，并**显式允许删减函数**）；
   - `gvh/evolver.py` 维护失败窗口 $W_t$ 与昂贵 LLM 成功自蒸馏队列，经 **3 道门控**（AST 安全审计 → 隔离回归重放 → 帕累托与代码熔化验收）原子升级 `h_t -> h_{t+1}` 或回滚。
4. **第三方 OpenAI-compatible HTTP API（DeepSeek V4.1）**：
   - 纯标准库 `urllib.request`，零 pip 外部依赖，**绝不硬编码任何域名或 API Key**，全由环境变量注入。

## 环境变量配置（实机运行）

```bash
export GVH_API_BASE_URL="https://<your-third-party-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash"
# 可选：演化优化器使用更强版本，不设则默认复用 GVH_MODEL
export GVH_EVOLVER_MODEL="deepseek-v4.1"
# 可选：如果中转支持 reasoning_effort
# export GVH_REASONING_EFFORT="high"
```

## 本机离线全量端到端测试

```bash
cd vek280-gvh-agent
python -m unittest discover -s tests -v
```

## `g10` 实卡启动示例

详见 [`run_on_g10_example.sh`](run_on_g10_example.sh)。
