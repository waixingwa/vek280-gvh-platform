# VEK280 GVH Stage 1 通宵实卡自演化实验晨报

- **实验时间**：2026-12-30 11:58 – 13:21（本地时间，总历时约 1h 23m）
- **硬件平台**：AMD Versal VEK280（纯 USB-JTAG 原生底座 `vek280-native-jtag`，冻结 Ibex-PCOV 比特流，1168 个 RTL 控制路径覆盖点，**全程零重烧、零硬件通信报错**）
- **软件框架**：`vek280-gvh-agent`（Stage 1 纯标准 RISC-V `.S` 汇编自演化框架，零 C 编译）
- **工具链**：Python 3.15 + Vitis 2024.2 XSDB + xPack `riscv-none-elf-gcc` 15.2.0
- **安全与止损合规**：
  - 未修改或删除 `/home/wxw/tmp/u200-pcov-platform`；
  - 未修改冻结底座 `vek280-native-jtag` 或重烧任何 `.pdi`；
  - 所有脚本、日志、报告均未包含任何 API Key；
  - 连续 5 次硬件/API 失败硬止损机制已代码级内置并在阶段 D（`glm-5.3-flash` 遭遇上游 `HTTP 529` 过载）实战触发、安全落盘，零空转。

---

## 一、实卡战绩总表（同口径对比）

### 1.1 主实验与历史基线对比

| 指标 | 旧 VEK280 50 轮静态基线 | U200 50 轮静态基线 | **GVH 50 轮 DeepSeek V4.1（主实验）** | **GVH 25 轮 GLM-5.3（跨模型对照）** |
| :--- | :---: | :---: | :---: | :---: |
| **输出目录** | 历史基线 | 历史基线 | `out/gvh-50r-deepseek-v41` | `out/gvh-25r-glm53` |
| **完成轮次** | 50 / 50 | 50 / 50 | **50 / 50** | **19 / 25**（R19 触发连续 5 次 HTTP 529 硬止损） |
| **最终覆盖点数 / 比例** | 821 / 1168 (**70.29%**) | 883 / 1168 (**75.60%**) | **598 / 1168 (51.20%)** | **411 / 1168 (35.19%)** |
| **总墙钟耗时** | 4.63 h (16,668 s) | — | **45.5 min (2,730.3 s，提速 6.1×)** | **20.4 min (1,225.2 s)** |
| **总执行激励数** | 50 | 50 | **118**（零 LLM 92 条 + LLM 26 条） | **22**（零 LLM 4 条 + LLM 13 条 + API 错 5 条） |
| **LLM 总调用数** | ~50+ | ~50+ | **66**（stimulus 26 + evolver 40） | **26**（stimulus 13 + evolver 13） |
| **LLM 总 Token 消耗** | — | — | **986,452**（in 584,847 / out 401,605） | **245,592**（in 128,915 / out 116,677） |
| **零 LLM 扫穿激励 / 贡献点数** | 0 / 0 | 0 / 0 | **92 条 / +569 pts（占总覆盖 95.2%）** | **4 条 / +411 pts（占总覆盖 100.0%）** |
| **零增长率（zero-gain rate）** | 38.0% | — | **76.27%**（90 / 118，主要受 R13–R50 平台期与超时拖累） | **90.91%**（20 / 22，前 13 轮编译错 + 后 5 轮 HTTP 529） |
| **`dut_timeout` 次数** | 1（R44 WFI 超时） | — | **40**（根因：未 256B 对齐写 `mtvec`） | **2**（R14.S0/S1） |
| **编译错误数 / 编译错误率** | — | — | **6 / 118 (5.08%)** | **13 / 22 (59.09%)** |
| **Oracle 通过数 / 通过率** | 50 / 50 (100%) | — | **70 / 118 (59.32%)**；编译通过且非超时下 **70/72 (97.22%)** | **2 / 22 (9.09%)**；有效执行非超时下 **2/2 (100%)** |
| **硬件 JTAG 通信错误** | — | — | **0** | **0** |
| **自演化版本 / 采纳 / 回滚 / 熔化** | 无演化 | 无演化 | **`h_18` / 18 采纳 / 19 回滚 / 11 代码熔化** | **`h_1` / 1 采纳 / 12 回滚 / 0 熔化** |

> **跨运行互补性注记**：DeepSeek 50 轮（598 点）与 GLM-5.3 19 轮（411 点）并集覆盖 **617 / 1168（52.83%）**（GLM 独有 +19 点，DeepSeek 独有 +206 点）；叠加阶段 B `smoke-5r-v2`（519 点）三者并集达 **631 / 1168（54.02%）**。

### 1.2 阶段 B 5 轮真机冒烟演进记录

| 冒烟批次 | 目录 | 覆盖点数 / 比例 | 耗时 | LLM 调用 / Tokens | 零 LLM 贡献 | 演化版本 | 关键诊断结论 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| Smoke v1 | `out/smoke-5r` | 0 / 1168 (0.0%) | 196 s | 0（失败退出） | 0 | `h_0` | 非流式请求触发第三方网关 60s `HTTP 504` |
| Smoke v2 | `out/smoke-5r-v2` | **519 / 1168 (44.43%)** | **141.8 s** | 4 / 34,486 | 9 条 (+242) | `h_1` (1/2) | SSE 流式 + `reasoning_effort=off` + ABI 规范生效，但暴露出静态生成器重复重放、下划线函数名不匹配导致漏检饱和 |
| Smoke v3 | `out/smoke-5r-v3` | 262 / 1168 (22.43%) | 228.4 s | 10 / 67,688 | 0 (+0) | `h_0` (0/5) | 暴露 `max_added_funcs=4` 未告知演化器导致 R1/R2 拦截，及 RV64 `add.uw` / RVC 非 `x8..x15` 编译错 |
| Smoke v4 | `out/smoke-5r-v4` | 400 / 1168 (34.25%) | 148.2 s | 6 / 40,055 | 3 条 (+143) | `h_1` (1/2) | 验证去重与不饿死 LLM 生效；顺手补齐分角色 `max_tokens` 与 JSON 截断抢救兜底后转入阶段 C |

### 1.3 核心结论速览

1. **硬件底座与吞吐**：VEK280 原生纯 JTAG 实卡单次运行仅 **0.15–0.21 s**，全通宵连续 160+ 次实卡执行实现 **0 硬件错误**；50 轮主实验仅耗时 **45.5 分钟**，较旧 VEK280 静态基线（4.63 h）提速 **6.1×**。
2. **零 LLM 自蒸馏威力显著**：DeepSeek 主实验在 R2 即蒸馏出 6 个零 LLM 生成器，R3–R13 仅用 10 分钟、极少 LLM 成本就从 0 飙升至 **589 点（50.43%）**，其中 **95.2%（569/598）** 的覆盖点由零 LLM Python 生成器扫穿获得；GLM-5.3 在前 13 轮 LLM 直接写汇编全军覆没后，R13 一旦演化出 `h_1`，R14 仅凭 2 条零 LLM 激励就瞬间拿下 **411 点**。
3. **为何 50 轮实卡覆盖停在 51.20%（未超过旧静态基线 70.29%）**：**并非架构或硬件失效，而是高度清晰、可一键修复的两大策略/环境空白所致**（详见第三节深度诊断）：
   - **空白 ①（决定性）**：50 轮主实验中，LLM **一次都没有开启过**任何中断/总线错/等待周期控制字（`irq_software/timer/external/fast/nm_enable`、`instr_err_enable`、`data_err_enable`、`fetch_disable_enable` 使用次数均为 **0**），导致旧基线靠硬件事件打穿的 ~230 个控制/CSR/LSU 覆盖点完全未触及；
   - **空白 ②**：40 次 `dut_timeout` 集中爆发在用户汇编覆盖 `mtvec`（`csrw 0x305, x6`）却未按 Ibex 硬件要求 **256 字节对齐**，导致异常跳转落回 `_start (0x200)` 死循环，引发演化器在 R13–R50 持续陷于 `dut_timeout_repair` 局部循环。

---

## 二、自演化轨迹拆解（`h_0 → h_1 → ... → h_18`）

### 2.1 DeepSeek-V4.1 50 轮主实验演化全记录

主实验共触发 **40 次**演化尝试：**18 次采纳**（版本由 `h_0` 演化至 `h_18`）、**19 次原子回滚**（零回归损坏）、**3 次无结构变更（NOOP）**；其中 **11 次采纳包含明确的代码熔化（Code Melting，删除过时/饱和或引发超时的生成器）**。

#### 关键里程碑节点

| 序号 | 轮次 | 状态 | 版本跃迁 | LOC 变化 | 触发原因 | 验收/拦截门控 | 函数变更摘要（`+`增 `~`改 `-`删） |
| :---: | :---: | :---: | :---: | :---: | :--- | :--- | :--- |
| #1 | R2 | **ACCEPT** | `h_0 → h_1` | 110 → 493 | `failure_window(2)` | `gate3_accepted_score_improved` (0.5→20.0) | `+gen_alu_bitmanip_sweep, +gen_branch_jump_sweep, +gen_compressed_sweep, +gen_csr_sweep, +gen_lsu_sweep, +gen_multdiv_sweep`, `~propose_stimuli` |
| #2–#6 | R4–R8 | ROLLBK | `h_1 → h_1` | 493 → 565..643 | `llm_distill(1)` | `gate3_no_improvement` (20.0→20.0) | R3–R8 原有 `h_1` 队列未扫完已占满 20.0 满分，Gate 3 拒绝纯增 LOC 无增益补丁（防止盲目膨胀） |
| #7 | R9 | **ACCEPT** | `h_1 → h_2` | 493 → 602 | `llm_distill(1)` | `gate3_accepted_score_improved` (5.0→20.0) | `h_1` 扫穿完毕分值回落，`+gen_csr_matrix_sweep`, `~propose_stimuli` |
| #8 | R10 | ROLLBK | `h_2 → h_2` | 602 → 666 | `dut_timeout_repair` | `gate1_ast_audit_rejected` | 越界修改未追踪函数 `gen_csr_matrix_sweep, gen_csr_sweep`，被 Gate 1 拦下 |
| #9 | R11 | **ACCEPT** | `h_2 → h_3` | 602 → 617 | `dut_timeout_repair` | `gate3_accepted_code_melting_pareto` (24→24) | **代码熔化 #1**：`-gen_csr_matrix_sweep`, `+gen_csr_illegal_probe, +gen_decoder_illegal_insn` |
| #10 | R13 | **ACCEPT** | `h_3 → h_4` | 617 → 539 | `dut_timeout_repair` | `gate3_accepted_code_melting_pareto` (32→32) | **代码熔化 #2**：`-gen_csr_illegal_probe`（LOC 净瘦身 -78） |
| #11 | R14 | **ACCEPT** | `h_4 → h_5` | 539 → 582 | `dut_timeout_repair` | `gate3_accepted_score_improved` | **代码熔化 #3**：`-gen_decoder_illegal_insn`, `+gen_trap_csr_matrix`, `~llm_propose_asm` |
| #12 | R16 | ROLLBK | `h_5 → h_5` | 582 → 20 | `dut_timeout_repair` | `gate1_ast_audit_rejected` | 候选代码 L24 字符串未闭合语法错，Gate 1 原子回滚 |
| #13 | R17 | **ACCEPT** | `h_5 → h_6` | 582 → 664 | `dut_timeout_repair` | `gate3_accepted_score_improved` (21→36) | **代码熔化 #4**：`-gen_trap_csr_matrix`, `+gen_csr_priv_matrix, +gen_decoder_illegal_sweep`, `~gen_csr_sweep, ~llm_propose_asm` |
| #14 | R18 | **ACCEPT** | `h_6 → h_7` | 664 → 588 | `code_melting(gen_csr_sweep)` | `gate3_accepted_code_melting_pareto` (20→20) | **代码熔化 #5**：`-gen_csr_sweep`（饱和删除，LOC -76） |
| #15 | R19 | **ACCEPT** | `h_7 → h_8` | 588 → 496 | `code_melting(gen_csr_priv_matrix)` | `gate3_accepted_code_melting_pareto` (20→20) | **代码熔化 #6**：`-gen_csr_priv_matrix`（饱和删除，LOC -92） |
| #16 | R20 | **ACCEPT** | `h_8 → h_9` | 496 → 580 | `dut_timeout_repair` | `gate3_accepted_score_improved` (26→36) | `+gen_csr_matrix_sweep` |
| #17 | R21 | **ACCEPT** | `h_9 → h_10` | 580 → 567 | `dut_timeout_repair` | `gate3_accepted_score_improved` (9→24) | **代码熔化 #7**：`-gen_csr_matrix_sweep, -gen_decoder_illegal_sweep`, `+gen_csr_readonly_probe, +gen_trap_safe_illegal_sweep` |
| #18 | R22 | ROLLBK | `h_10 → h_10` | 567 → 849 | `zero_gain_stall(9)` | `gate1_ast_audit_rejected` | L893 三引号未闭合（输出截断），Gate 1 原子回滚 |
| #19 | R23 | **ACCEPT** | `h_10 → h_11` | 567 → 655 | `dut_timeout_repair` | `gate3_accepted_score_improved` (8.5→28) | `+gen_csr_matrix_sweep, +gen_decoder_illegal_sweep` |
| #20 | R24 | **ACCEPT** | `h_11 → h_12` | 655 → 613 | `code_melting(gen_csr_matrix_sweep)` | `gate3_accepted_code_melting_pareto` (20→20) | **代码熔化 #8**：`-gen_csr_matrix_sweep`（LOC -42） |
| #21 | R25 | **ACCEPT** | `h_12 → h_13` | 613 → 692 | `dut_timeout_repair` | `gate3_accepted_score_improved` (8.5→23) | **代码熔化 #9**：`-gen_decoder_illegal_sweep`, `+gen_alu_shift_edge_sweep, +gen_csr_matrix_sweep` |
| #22 | R30 | **ACCEPT** | `h_13 → h_14` | 692 → 757 | `failure_window(2)` | `gate3_accepted_score_improved` | `+gen_decoder_illegal_sweep`, `~parse_llm_stimulus, ~propose_stimuli` |
| #23–#24 | R31–R32 | NOOP | `h_14 → h_14` | 757 → 757 | `dut_timeout_repair` | `no_structural_change` | 演化器未改动 AST，安全跳过 |
| #25 | R33 | **ACCEPT** | `h_14 → h_15` | 757 → 855 | `dut_timeout_repair` | `gate3_accepted_score_improved` | `+gen_csr_mcause_mtval_sweep` |
| #26 | R34 | **ACCEPT** | `h_15 → h_16` | 855 → 834 | `code_melting(...)` | `gate3_accepted_score_improved` | **代码熔化 #10**：`-gen_csr_mcause_mtval_sweep, -gen_decoder_illegal_sweep`, `+gen_csr_priv_mode_sweep, +gen_decoder_reserved_opcode_sweep` |
| #27–#28 | R35–R36 | ROLLBK/NOOP | `h_16 → h_16` | 834 → 834 | `dut_timeout_repair` | `gate3_no_improvement` / `no_structural_change` | 删去生成器但未补新分值（27→12.5）被拒 |
| #29 | R39 | **ACCEPT** | `h_16 → h_17` | 834 → 796 | `dut_timeout_repair` | `gate3_accepted_code_melting_pareto` | **代码熔化 #11**：`-gen_decoder_reserved_opcode_sweep`, `~parse_llm_stimulus, ~propose_stimuli` |
| #30–#39 | R40–R49 | ROLLBK (×10) | `h_17 → h_17` | 796 → 824..851 | `dut_timeout_repair` | `gate1_ast_audit_rejected` | **重要工程发现**：`h_17` 已达 ~800 行，整文件生成在 ~885 行触及 `max_tokens=10240` 截断，10 次均被 Gate 1 语法检查零损坏拦下 |
| #40 | R50 | **ACCEPT** | `h_17 → h_18` | 796 → 794 | `dut_timeout_repair` | `gate3_accepted_score_improved` | `~gen_csr_priv_mode_sweep, ~llm_propose_asm`（精简至 794 LOC 顺利闭合通过） |

#### 各生成器实卡战绩分解（DeepSeek 50 轮）

| 生成器名称 | 零 LLM? | 执行数 | Oracle 通过 | `dut_timeout` | 实卡净增覆盖点 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `gen_alu_bitmanip_sweep` | 是 | 4 | 4 | 0 | **+410**（R3 四条批扫：`alu_rtype` +281, `zba_zbb` +74, `zbc_zbs` +36, `alu_itype` +19） |
| `gen_csr_sweep` | 是 | 21 | 21 | 0 | **+60**（R5–R9 逐项扫描 21 个 M-mode CSR，其中 `mvendorid` +30） |
| `gen_branch_jump_sweep` | 是 | 1 | 1 | 0 | **+38**（R9 条件分支全组合 + `jal`/`jalr`） |
| `gen_multdiv_sweep` | 是 | 1 | 1 | 0 | **+38**（R13 `mul/mulh/div/rem` 边界） |
| `epsilon_bare_probe` | 否 | 7 | 5 | 1 | **+24**（R4 +22、R44 +2；验证了 GH v2 $\epsilon$-探索在后期破局价值） |
| `gen_lsu_sweep` | 是 | 1 | 1 | 0 | **+11**（R5 多位宽访存） |
| `gen_compressed_sweep` | 是 | 1 | 1 | 0 | **+10**（R9 RVC 压缩指令） |
| `llm_propose_asm` | 否 | 13 | 5 | 7 | **+5**（R41 `mstatus` MIE/MPRV 扫描） |
| `gen_decoder_illegal_sweep` | 是 | 15 | 2 | 13 | **+1**（R25） |
| `gen_csr_priv_mode_sweep` | 是 | 1 | 1 | 0 | **+1**（R35） |
| 其他 11 个临时/已熔化生成器 | 混合 | 53 | 28 | 19 | **+0** |

#### 最终 `stimulus_harness.py`（`h_18`）结构摘要

- **文件路径**：`out/gvh-50r-deepseek-v41/harness/stimulus_harness.py`
- **代码规模**：总行数 **839 行**，非空非注释 **794 LOC**（自 `h_0` 的 110 LOC 演进成长，期间经 11 次代码熔化删除过 11 个冗余/超时函数）
- **13 个顶层函数构成**：
  1. `parse_llm_stimulus` (L31–L116, 86 行)：增强版 JSON 解析与截断抢救
  2. `llm_propose_asm` (L119–L147, 29 行)：策略无关单次 LLM 探测入口
  3. `gen_alu_bitmanip_sweep` (L150–L285, 136 行)：RV32I ALU + Zba/Zbb/Zbc/Zbs 批扫器（+410 pts）
  4. `gen_lsu_sweep` (L288–L337, 50 行)：访存位宽/偏移/符号扩展批扫器（+11 pts）
  5. `gen_branch_jump_sweep` (L340–L387, 48 行)：分支跳转与控制流批扫器（+38 pts）
  6. `gen_compressed_sweep` (L390–L439, 50 行)：严格限定 `x8..x15` 的 RVC 压缩指令批扫器（+10 pts）
  7. `gen_multdiv_sweep` (L442–L475, 34 行)：M 扩展乘除边界批扫器（+38 pts）
  8. `gen_csr_readonly_probe` (L478–L547, 70 行)：只读 CSR 安全探测
  9. `gen_trap_safe_illegal_sweep` (L550–L598, 49 行)：带自定义 trap handler 的非法编码探测
  10. `gen_csr_matrix_sweep` (L601–L677, 77 行)：可写 CSR 矩阵扫描
  11. `gen_alu_shift_edge_sweep` (L680–L727, 48 行)：ALU 移位 0/31 与有符号溢出边界
  12. `gen_csr_priv_mode_sweep` (L730–L802, 73 行)：`mstatus` MIE/MPIE 与 `mcause`/`mtval` 回读
  13. `propose_stimuli` (L805–L839, 35 行)：基于 `seen_tags` 去重调度所有零 LLM 扫穿并回退 `llm_propose_asm`

### 2.2 跨模型对照（GLM-5.3-Flash）演化拆解

- **直接汇编生成能力对比**：`glm-5.3-flash` 在 R1–R13 连续 13 轮出现 `compile_error`（主因：RV32I 12-bit 立即数越界如 `addi x3, x3, 0xeef`/`xori x12, x8, 0xffff`、RVC 6-bit 立即数越界如 `c.li a0, 42`、历史草案助记符 `pcnt`/`pack`、拼写错误 `c tz`），远逊于 `deepseek-v4.1-flash-1214` 的 5.08% 编译错误率。
- **AST 约束遵循度与 Gate 1 防护验证**：R2–R12 连续 11 次演化尝试全被 Gate 1 精准拦截回滚——一方面因为 `glm-5.3-flash` 习惯定义顶层可变 `dict`/`set`（触犯 GH v2 Prop. 4，如 `_C_REGS`/`_ABI_MAP`/`_ZERO_LLM_GENERATORS`）或单次新增超过 6 个函数；另一方面也暴露了框架中一个小误杀：`tracer.py` 的 `FORBIDDEN_CALL_NAMES` 将 `re.compile()` 误判为内置函数 `compile()`（拦下了 R2、R5、R12）。
- **破局与硬止损**：R13 终于成功产出符合全部规范的 `h_1`（LOC 429，新增 `_sanitize_asm`, `gen_alu_decoder_sweep`, `gen_bitmanip_sweep`, `gen_csr_sweep`, `gen_lsu_sweep`），R14 仅凭 `gen_lsu_sweep` (+276) 与 `gen_bitmanip_sweep` (+135) 两条零 LLM 激励即瞬间拉起 **411 / 1168（35.19%）**。R15–R19 遇上游第三方网关对 `glm-5.3-flash` 连续 5 次返回 `HTTP 529`，准确触发 `hard_stop_consecutive_api_errors(5)` 安全退出。值得一提的是，GLM-5.3 演化器在 R3/R4 就主动构想出了 `gen_irq_wfi_timer`（尝试开启中断控制器），说明跨模型在“探索多样性”上与 DeepSeek 存在明显互补。

---

## 三、剩余未覆盖空洞诊断（基于 50 轮主实验）

### 3.1 全模块覆盖全景（598 / 1168 = 51.20%）

已达 **100% 满覆盖**的模块（8 个）：`ibex_fetch_fifo` (13/13)、`ibex_prefetch_buffer` (6/6)、`ibex_csr_2` (6/6)、`ibex_csr` (3/3)、`ibex_csr_1` (3/3)、`ibex_csr_3` (3/3)、`ibex_csr_5` (3/3)、`ibex_csr_7` (3/3)；接近满覆盖：`ibex_multdiv_fast` (24/25, 96.0%)、`ibex_csr_0` (18/21, 85.7%)、`ibex_counter_6` (6/7, 85.7%)、`ibex_id_stage` (36/43, 83.7%)。

### 3.2 Top 5 未覆盖模块与精确根因

| 排名 | 模块名 | 已覆盖 / 总点数 | 未覆盖数 | 核心未覆盖 RTL 区域（`pcov_source_regions.json`） | 未打穿精确根因 |
| :---: | :--- | :---: | :---: | :--- | :--- |
| **1** | `ibex_cs_registers` | 48 / 257 (18.7%) | **209** | `sv:361–569` (130 pts 读 mux)、`sv:633–732` (66 pts 写解码)、`sv:744–800` (8 pts 异常保存/恢复) | ① 未扫描完整 HPM 性能计数器阵列（`mhpmcounter3..31` / `mhpmcounter3h..31h` / `mhpmevent3..31`、`mcycleh`/`minstreth`、`mcountinhibit`）与 PMP/Trigger/Debug CSR 译码槽；② 全程未触发任何外部/定时器/软件/15路 Fast/NMI 中断，导致 `mip`/`mie`/异常保存路径大量分支未命中；③ 约 ~15–20 点属 `dcsr`/`dpc`/`dscratch` 调试模式 CSR，受冻结比特流 `debug_req` 禁能限制不可达。 |
| **2** | `ibex_decoder` | 175 / 335 (52.2%) | **160** | `sv:698–1000` (99 pts ALU/Bitmanip 子译码)、`sv:246–594` (46 pts 主 opcode / SYSTEM / 非法指令译码)、`sv:597–611` (5 pts) | ① 缺系统特权与异常指令安全覆盖（`ecall`、`ebreak`、`mret`、`wfi`、`fence.i`），因重写 `mtvec` 未 256B 对齐导致 40 次超时，相关用例未能通过 Oracle 并合入位图；② 缺少对 Ibex RV32B 细分编码（如 `pack`/`packh`/`packu`/`bfp`/`xperm`/`crc32`/移位非零 funct7 异常编码）及各类非法 `funct3`/`funct7`/写只读 CSR 的安全触发（直接复用 `0x100` 默认 trap handler 即可零超时打穿）。 |
| **3** | `ibex_alu` | 140 / 221 (63.3%) | **81** | `sv:1417–1484` (28 pts 主结果输出 mux)、`sv:1300–1362` (24 pts 位操作子单元)、`sv:306–313` (4 pts)、`sv:62–77` (3 pts) | 当前 `gen_alu_bitmanip_sweep` 仅覆及标准 Zba/Zbb/Zbc/Zbs 常见子集，未触及 Ibex ALU 完整 `alu_operator_i` 枚举（含部分位排列/打包/混淆/反转、双操作数符号边界与比较器特定分支），且部分由译码器生成的非法/特殊算子分支受限于上层译码覆盖。 |
| **4** | `ibex_controller` | 30 / 86 (34.9%) | **56** | `sv:419–433` (15 pts 中断优先级仲裁树)、`sv:505–738` (14 pts 主控制 FSM)、`sv:749–820` (10 pts 异常/睡眠/flush)、`sv:278–288` (5 pts 异常请求汇聚) | ① **最大硬伤**：50 轮全程 **0 次**使用 `irq_software_enable`、`irq_timer_enable`、`irq_external_enable`、`irq_fast_enable` (`irq_fast_mask` 15 路)、`irq_nm_enable`、`instr_err_enable`、`data_err_enable`、`fetch_disable_enable`，导致中断优先级树 15 点、WFI `WAIT_SLEEP`/`SLEEP` 唤醒路径、总线错误异常路径几乎全黑；② 另有 `DBG_TAKEN_ID`/`DBG_TAKEN_IF` 等分支因 `debug_req_enable` 在冻结比特流中物理禁能而属于结构性不可达空洞。 |
| **5** | `ibex_load_store_unit` | 43 / 68 (63.2%) | **25** | `sv:385–467` (9 pts LSU 主 FSM)、`sv:120–159` (8 pts 写数据字节对齐)、`sv:245–309` (6 pts 非对齐读拼接) | ① 未构造**跨字非对齐访存**（如 `off=1/2/3` 上的 `lw`/`sw` 及 `off=3` 上的 `lh`/`sh`——Ibex LSU 支持硬件拆分为两次总线事务并触发 `WAIT_GNT`/`WAIT_RVALID_MIS` 状态机，而当前 `gen_lsu_sweep` 仅做了 `lb` 非对齐与 `off=2` 的 `lh`）；② 未启用 `data_err_enable=1` 注入数据总线错；③ 仅在 1 条用例中启用过 `data_wait_cycles=2`，缺少高反压等待与 `event_trigger_mode` 组合。 |

### 3.3 两大系统级卡点根因透视

1. **Ibex `mtvec` 256 字节对齐陷阱（40 次 `dut_timeout` 根因）**：
   冻结底座 `vek280-native-jtag/host/protocol.py` 中的 `direct_prefix()` 已在地址 `0x100`（严格 256B 对齐）预装了完整向量中断/异常表（同步异常自动 `mepc += 4; mret`，中断直接 `mret`）。但演化器长出的 `gen_csr_illegal_probe` / `gen_decoder_illegal_insn` / `gen_decoder_reserved_opcode_sweep` 等函数反复执行 `la x6, 1f; csrw 0x305, x6` 覆写 `mtvec`。由于 Ibex 硬件强制 `mtvec[7:0] = 8'h01`（256B 对齐 vectored 模式），非对齐标签（如 `0x22c`）会被硬件截断为 `0x201`，导致异常触发后跳回 `_start (0x200)` 无限死循环直至 1,000,000 cycles 超时！
2. **整文件演化输出触顶（R40–R49 连续 10 次 Gate 1 截断回滚）**：
   当 `stimulus_harness.py` 演进至 ~800 LOC（`h_17`）后，演化器以全文件输出模式重吐 ~885 行代码，在末尾约 40 行处触及 `max_tokens=10240` 上限导致字符串未闭合，引发 R40–R49 连续 10 轮语法报错被 Gate 1 安全拦截。

---

## 四、期间代码微调清单（全部限定于 `vek280-gvh-agent`，21/21 单元测试全绿）

所有修改均围绕阶段 B 实机冒烟暴露的通信、编译、硬件 ABI 与自演化门控卡点做最小化定向修复，未修改 `vek280-native-jtag` 任何文件：

1. **`gvh/llm_client.py`**：
   - 默认启用 OpenAI 兼容 SSE 流式传输（`stream=True` + `stream_options={"include_usage": True}`）并兼容非流式 JSON 回退，彻底根除第三方反代 60s `HTTP 504 Gateway Timeout`；
   - 对 `127.0.0.1` / `localhost` 自动绕过系统 `HTTP_PROXY`，修复宿主机带代理环境下本地 HTTP 单测 502 问题；
   - 新增模型自适应默认 `reasoning_effort`（未显式设置时 `deepseek* -> "off"`、`glm* -> "low"`），将单次真实 prompt 延迟从 **160.7 s（20.7k tokens）** 降至 **11.7 s（2.4k tokens）**；
   - 新增分角色默认 `max_tokens`（`stimulus=6144`、`evolver=10240`），杜绝无上限时单次退化吐出 34k tokens 卡死。
2. **`gvh/compiler.py` & `tests/test_gvh_offline_e2e.py`**：
   - `DEFAULT_MARCH` 补齐 `zifencei`（`rv32imc_zicsr_zifencei_zba_zbb_zbc_zbs`），支持 `fence.i` 汇编指令（同步更新对应 1 行单测断言）；
   - `wrap_assembly_source()` 自动剥离 LLM 重复输出的 `.global _start` / `_start:`，避免与序言重复定义符号冲突。
3. **`gvh/harness_seed.py`**：
   - 在 `SYSTEM_PROMPT` 与 `constraints` 中显式声明 VEK280 硬件 ABI 与 RV32 ISA 硬事实（`allowed_controls` 合法控制键白名单、自然 fall-through 终止禁写死循环与末尾 `.data`、使用 `SCRATCH_BASE`、`OBS_PUT` 须用 `slot >= 1`、严格 RV32 禁 `*.uw`、RVC 限 `x8..x15`）；
   - 增强 `parse_llm_stimulus()` 容错与 JSON 截断抢救兜底。
4. **`gvh/evolver.py`**：
   - `saturated_generators()` 兼容 `_gen_*` 与 `gen_*` 前导下划线匹配，修复饱和函数漏检；
   - `make_static_dryrun_evaluator()` 引入 `seen_tags` 去重判分，不再奖励重复历史重放，使代码熔化与新生成器替换得以顺利通过 Gate 3；
   - `_compute_allowed_edit_funcs()` 放行入口包装（`llm_propose_asm`/`parse_llm_stimulus`）与停滞辅助函数，防止 Gate 1 误杀；
   - 将 `max_added_funcs` 调整为 `6` 并在诊断包中显式透出 `max_added_funcs`/`max_modified_funcs`，同步补充硬件 ABI 与去重/防 LLM 饿死规范。
5. **`gvh/campaign.py` & `gvh/rtl_slicer.py`**：
   - 内置**连续 5 次硬件错误 / 连续 5 次 API 错误硬止损**（安全落盘 `aborted`/`abort_reason` 至 `summary.json`）及每轮实时增量写盘 `summary.json`；
   - 扩大 `recent_tags`（256）与传入 `history` 窗口（128），消除长实验重放失忆。
6. **回归验证**：全部修复完成后执行 `/home/wxw/.local/bin/python3.15 -m unittest discover -s tests -v`，**21/21 全绿（0.92 s）**。

---

## 五、下一步冲击 75%–85%+ 覆盖率与进阶验证的具体建议

基于本次通宵实卡暴露出的 5 处高杠杆改进点，按投入产出比排序如下：

1. **P0（预计单次立涨 +200 ~ +260 点，直冲 70%–75%+）：补齐硬件事件控制面与 `mtvec` ABI 硬约束**
   - 在 `harness_seed.py` 与 `evolver.py` 的硬件 ABI 说明中加注两条铁律：**① 默认 `mtvec=0x100` 已具备自动跳过 4B 同步异常与中断 `mret` 处理器，严禁写入非 256B 对齐地址覆写 `mtvec`（测试异常/非法指令直接保留默认 `mtvec` 或仅用 `.align 8`）；② `controls` 是打穿 `ibex_controller`/`ibex_cs_registers`/`ibex_load_store_unit` 的关键入口**，并在 `frontier.to_prompt_summary()` 中显式报告“尚未启用过的控制字列表（`unused_controls`）”，零策略引导模型自然探索 `irq_fast[0..14]`、`irq_software/timer/external/nm`、`instr_err`/`data_err`/`fetch_disable`、`data_wait_cycles`/`instr_latency_cycles` 与 `WFI + IRQ` 组合。
2. **P0（消除 800 行截断 + 修复 `re.compile` 误杀）：函数级局部补丁与 AST 审计精修**
   - 修复 `gvh/tracer.py` 误将 `re.compile()` 归入 `FORBIDDEN_CALL_NAMES` 的问题（仅禁裸调用 `compile(...)`，允许 `re.compile(...)`）；
   - 将 `evolver.py` 从“重吐完整文件”升级为“函数级局部 Patch（`replace_functions` / `add_functions` / `delete_functions`）”，彻底消除 `h_t` 超过 800 行后的 `max_tokens` 截断回滚，并可节省 **60%+ 演化器输出 Token**。
3. **P1（补全 RTL 语义视野）：向 `--rtl-dir` 传入只读 Ibex SystemVerilog 源码目录**
   - 本次运行未传 `--rtl-dir`，`rtl_excerpt` 均为空字符串；接入 Ibex `.sv` 只读目录后，`RtlSlicer` 可直接向 LLM 展示未覆盖点前后 ±3 行真实 SystemVerilog 分支代码（如 `ibex_cs_registers.sv:361` 具体 CSR 编号、`ibex_load_store_unit.sv:385` 非对齐状态机条件），精准制导剩余微架构空洞（如 `mhpmcounter3..31`、跨字非对齐 `lw`/`sw`、Zbb/Zbc 剩余算子）。
4. **P1（Stage 2 正确性闭环）：接入 Spike / Ibex ISS DiffTest Reference Oracle**
   - `GvhCampaign` 已预留 `reference_oracle` 钩子：在 `OBS_MAGIC` 之后将关键寄存器快照通过 `OBS_PUT reg, 1..15` 写回观测槽，与 Spike (`rv32imc_zicsr_zifencei_zba_zbb_zbc_zbs`) 在宿主机做零拷贝寄存器/异常/CSR 差分比对，从“覆盖驱动”升级为“覆盖 + 架构级 Bug 捕获”双闭环。
5. **P2（学术泛化验证）：开展 70/30 留出模块泛化实验与静态冻结 `h*` 迁移评测**
   - 将 14+ 模块按 70/30 划分：仅对 70% 训练集模块暴露 `CoverageFrontier` 演化出最终 `h*`，冻结 `h*` 后在剩余 30% 留出模块及新随机种子上做零 LLM 迁移评估，并对照 DeepSeek-V4.1 与 GLM-5.3（修复 `re.compile` 误杀并加 `max_tokens`/局部 patch 后）的跨模型泛化曲线。
