# VEK280 Growing Verification Harness (GVH Stage 1) 交付报告

- **生成时间**：2026-12-29
- **工程目录**：`vek280-gvh-agent/`
- **冻结底座**（零改动）：`vek280-native-jtag/`

## 1. 核心架构与拍板约束落盘情况

| 要求项 | 实现位置 | 状态 |
|---|---|---|
| 纯标准 RISC-V 汇编（`.S`）激励，禁止 C 语言生成 | `gvh/types.py`, `gvh/compiler.py`, `gvh/harness_seed.py` | 已实现并显式拦截 C 代码 |
| 第三方 OpenAI-compatible HTTP API（DeepSeek V4.1），零硬编码 Key/域名 | `gvh/llm_client.py` (`GVH_API_BASE_URL`, `GVH_API_KEY`, `GVH_MODEL`, `GVH_EVOLVER_MODEL`) | 已实现并经本地 HTTP 服务实测 |
| 1168 点 PCOV 真实元数据关联与 RTL 空洞切片 | `gvh/rtl_slicer.py`（154/154 counter 精确匹配 `pcov_source_regions.json`） | 已实现并支持无 `.sv` 优雅降级 |
| 函数级调用 DAG 归因 + AST 安全审计（GH v2 命题 4 禁隐式可变全局态、允许删代码） | `gvh/tracer.py` | 已实现 |
| GH v1 + GH v2 混合自演化（失败窗口 + LLM 自蒸馏 + 3 道门控 + 代码熔化帕累托验收 + 原子回滚） | `gvh/evolver.py` | 已实现 |
| 无缝对接冻结底座 `vek280-native-jtag`（默认 JTAG，保留 XDMA，预留 `ReferenceOracle` 钩子） | `gvh/campaign.py`, `gvh/__main__.py`, `run_on_g10_example.sh` | 已实现并经真实 `JtagTransport` + `Vek280Runner` + `FakeAvpHardware` 联测 |

## 2. 离线自动化验证结果

1. **`vek280-gvh-agent` 全量离线单元与端到端测试**：**21 / 21 全部 PASS**
   - 纯汇编编译器：`OBS_MAGIC` / `OBS_PUT` / `WAIT_NOPS` 宏展开、RV32I/M/B/Zicsr 机器码编码、RVC 16-bit 尾部 `c.nop` 对齐、GCC 命令构造、报错行号回溯、**C 源码显式拒绝**、超 8 KiB 镜像拒绝；
   - 端到端自演化全周期：`h_0`（WFI 百万周期超时）→ 生长 `guard_wfi_timing` 升至 `h_1` → 昂贵 LLM 打穿 `irq_fast` 通道 0 后自蒸馏生长零 LLM 参数化汇编生成器 `gen_irq_fast_sweep` 升至 `h_2` → 零 LLM 批量扫穿剩余 14 个 `irq_fast` 通道（+42 点以上，0 超时）→ 饱和后删除过时生成器经帕累托门控以 `gate3_accepted_code_melting_pareto` 升至精简版 `h_3`；
   - 故障注入与原子回滚：语法错、模块级可变全局状态、危险导入/`eval()`、越界修改未追踪函数、退化补丁（生成 C 代码或非法 `debug_req_enable=1`）全部被拦截并原子回滚至 `h_t`；
   - 第三方 HTTP 客户端实测：自定义路径 `/custom/v1/chat/completions`、`Bearer` 认证、生成/演化双模型路由、`reasoning_effort`、Token 与调用数记账；
   - 与冻结底座 `vek280-native-jtag` 联测：零适配层直接驱动 `JtagTransport` + `Vek280Runner` + `FakeAvpHardware` 及自定义 `ReferenceOracle` 钩子。
2. **冻结底座 `vek280-native-jtag` 原有回归测试**：**16 / 16 全部 PASS**（底座目录零改动）。

## 3. 下次连接 `g10` 实卡启动命令

将 `vek280-native-jtag` 与 `vek280-gvh-agent` 同步至 `g10` 同级目录后，在交互终端导出第三方 API 变量并启动（切勿把 Key 写入脚本或仓库）：

```bash
export GVH_API_BASE_URL="https://<your-third-party-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash"
export GVH_EVOLVER_MODEL="deepseek-v4.1"

cd /path/to/vek280-gvh-agent
bash run_on_g10_example.sh
```
