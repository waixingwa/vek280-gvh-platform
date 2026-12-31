# VEK280 自演化硬件验证框架（`vek280-gvh-platform`）

面向 **AMD Versal VEK280 + Ibex RISC-V（1168 个 PCOV 控制路径覆盖点）** 的自演化硬件验证平台，核心实现位于 [`vek280-gvh-agent/`](vek280-gvh-agent/)。

框架不依赖人工预先编写的测试脚本或芯片专属规则，而是从一个约 **110 行的无策略空白种子（`h_0`）** 起步：边在真实 VEK280 板卡上执行激励、边结合未覆盖 RTL 源码和硬件执行反馈，让大模型逐步长出、优化并自动精简**参数化的零大模型 RISC-V 汇编（`.S`）生成器**，在半小时内将单次覆盖率推至接近传统 4.6 小时静态基线的水平。

---

## 核心工作闭环

```text
  ┌─────────────────────────────────────────────────────────────────────┐
  │                        每轮验证循环（Round t）                        │
  └─────────────────────────────────────────────────────────────────────┘
        │
        ▼
  1. 覆盖率与源码切片 (gvh/rtl_slicer.py)
     读取当前累计 1168 位覆盖率位图，将未覆盖点按「模块 × 相近行号」聚合，
     切出带 `>>` 标记的 SystemVerilog 源码片段，并统计 17 路硬件控制引脚使用次数
        │
        ▼
  2. 激励生成 (Living Harness: stimulus_harness.py)
     ├─ 已蒸馏出的参数化 Python 生成器 (gen_*) ──▶ 零 LLM 批量产出标准 .S 汇编
     └─ 大模型按未覆盖源码做定向探索 (llm_propose_asm) ──▶ 攻克新区域与新组合
        │
        ▼
  3. 编译与实卡执行 (gvh/compiler.py + host/)
     自动拼接启动脚手架与观测宏 → riscv-none-elf-gcc 编译为机器码
     → 下发 VEK280 FPGA 执行 → 回传新增覆盖点、异常与超时信息
        │
        ▼
  4. 触发自演化 (gvh/evolver.py + gvh/tracer.py)
     满足任一条件触发：执行超时修复 / 高收益样本蒸馏 / 连续停滞探索 / 饱和函数删减
     → 输出全量代码或函数级增量补丁 (# PATCH_MODE)
        │
        ▼
  5. 三道门控验收与原子回滚
     Gate 1 (AST 安全与改动范围审计)
       → Gate 2 (固定样本回放 + 干跑编译校验)
         → Gate 3 (帕累托收益比较；打平时实卡短跑探针按真机新增点裁决)
     全部通过则升级为 h_{t+1}；任意失败立即回滚，原版本不受影响
```

---

## `vek280-gvh-agent` 核心机制与特点

### 1. 纯标准 RISC-V 汇编（`.S`）直出，配合 17 路硬件事件控制
- 所有激励统一以标准 RISC-V 汇编（`RV32IMC` + `Zba/Zbb/Zbc/Zbs` + `Zicsr` + `Zifencei`）搭配外部硬件事件字典（中断注入、总线错误、等待周期等 17 项控制引脚）输出，明确拒绝 C 源码，保证对指令序列、流水线冒险和 CSR 时序的精确控制。
- `gvh/compiler.py` 自动注入启动前缀与观测宏（`OBS_MAGIC`、`OBS_PUT`），处理 16-bit 压缩指令（RVC）对齐填充，调用 `riscv-none-elf-gcc` / `objcopy` 编译并校验 8 KiB 镜像上限。
- 按 RISC-V ISA 规范向模型开放通用机器态 CSR 读写与自定义 trap handler 能力（约定测试结束前恢复 `mtvec = 0x100`、恢复计数器与 `wfi` 退出路径），**框架内不硬编码任何 Ibex 专属测试逻辑**。

### 2. 自生长、零 LLM 蒸馏与代码自动精简（Living Harness）
- **空白起步**：初始版本 `h_0`（`gvh/harness_seed.py`）仅包含最基础的提示词调用与 JSON 解析，不含预设测试用例。
- **高收益样本蒸馏**：当大模型在实卡上打出一批高新增覆盖点的激励时，演化器会将其抽象为参数化 Python 生成器（`gen_*`）；此后直接以本地 Python 速度批量横扫同类指令、CSR 或中断通道，不再重复消耗模型调用。
- **饱和自动删减（Code Melting）**：运行时追踪每个生成器的命中记录；当某个生成器连续多轮不再带来新增覆盖点时，演化器会将其自动删除，保持 `stimulus_harness.py` 始终精炼。

### 3. 按区域聚合的 RTL 源码切片（`gvh/rtl_slicer.py`）
- 按「模块 × 50 行代码区间」将未覆盖点聚合成热点块，直接输出整块上下文并用 `>>` 标出未命中的决策行，方便模型一次写出成片扫描的生成器，而不是零敲碎打地补单点。
- 持续统计 17 路外部硬件控制引脚的使用频次，优先把从未触发过的控制引脚提示给模型。
- 对明确依赖已禁用外部引脚（如 `debug_req`）的未覆盖块仅作标注和排序降权，**绝不从 1168 总分母中扣除**，保证不同实验的覆盖率口径完全一致。

### 4. 函数级增量补丁、调用归因与三道门控（`gvh/evolver.py` & `gvh/tracer.py`）
- **函数级增量补丁**：当 `stimulus_harness.py` 生长到较大规模时，自动切换 `# PATCH_MODE`（配合 `# DELETE_FUNCTIONS`）只修改或增删相关函数，避免整文件重写导致的输出截断。
- **执行归因与安全审计**：通过 `sys.setprofile` 记录每个激励经过的函数调用链，限制演化改动范围；AST 审计禁止危险导入、动态执行和模块级可变全局状态。
- **防死锁与真机裁决**：失败窗口具备 TTL 与连续修复次数上限，避免卡死在单一故障上；Gate 2 采用真实样本回放完整走通解析与编译流程；Gate 3 在静态打分持平时自动在板卡上短跑新生成器，以真实新增覆盖点决定是否采纳，未通过则原子回滚。

---

## VEK280 实卡实验结果（单次 50 轮，统一分母 1168）

以下均为真实 VEK280 FPGA 板卡上的**单次独立运行**结果（模型：`deepseek-v4.1-flash-1214`）：

| 实验轮次 | 配置说明 | 单次覆盖率 | 总耗时 | 硬件 / API 错误 | 产物归档 |
| :--- | :--- | ---: | ---: | ---: | :--- |
| 传统静态基线 | 静态双 Agent 白盒脚本 | 821 / 1168 (70.29%) | 4.63 h | R44 WFI 超时 | — |
| **第 1 轮** | 空白 `h_0` 冷启动，无 RTL 源码 | 598 / 1168 (51.20%) | 45.5 min | 0 / 0 | [`2026-12-30-overnight-v1/`](experiments/2026-12-30-overnight-v1/) |
| **第 2 轮** | 空白 `h_0` 冷启动，无 RTL 源码（复现） | 616 / 1168 (52.74%) | 27.6 min | 0 / 0 | [`2026-12-31-run2-blackbox/`](experiments/2026-12-31-run2-blackbox/) |
| **第 3 轮** | 开启 RTL 源码切片 + 引脚反馈 + 热启动（`h_15`） | 679 / 1168 (58.13%) | 44.9 min | 0 / 0 | [`2026-12-31-run3-whitebox/`](experiments/2026-12-31-run3-whitebox/) |
| **第 4 轮** | 按区域聚合源码 + 函数级补丁 + 门控修复 + 热启动（`h_003`） | **813 / 1168 (69.61%)** | **29.5 min** | **0 / 0** | [`2026-12-31-run4-whitebox-813pts/`](experiments/2026-12-31-run4-whitebox-813pts/) |

> **说明**：以上第 1–4 轮实测数据均在 `reasoning_effort="off"` 下完成；当前代码已将 DeepSeek 默认思考强度升级为 **`high`**（`GVH_REASONING_EFFORT=high`），用于后续更深层次的未覆盖逻辑攻坚。

---

## 从空白代码到 813 点：四轮演化成长对比

为了直观展示 `stimulus_harness.py` 是如何“从零长出来”的，下面将初始空白种子 [`h_000_seed.py`](experiments/2026-12-30-overnight-v1/h_000_seed.py) 与经过四轮实卡演化后的 [`h_004_evolved.py`](experiments/2026-12-31-run4-whitebox-813pts/h_004_evolved.py) 做直接对照（均为单次 50 轮实测归档数据）：

### 1. 起点与终点整体对比

| 对比维度 | 初始空白种子 `h_0` | 经 4 轮演化后的最终形态 `h_004` |
| :--- | :--- | :--- |
| 代码体量（非空行 / 总行） | `111 / 121` 行 | **`761 / 804` 行**（含多轮生长与饱和删减） |
| 函数构成 | 3 个通用骨架函数，**0 个本地生成器** | **12 个函数**，含 **9 个自动长出的零 LLM 汇编生成器** |
| 激励生成方式 | 100% 依赖每次调用大模型现写 | **84.9%（118 / 139 条）由本地生成器零 LLM 直接产出** |
| 零 LLM 生成器覆盖贡献 | 0 点 | **563 个新增覆盖点**（整轮 50 轮仅调用 LLM 51 次） |
| 17 路硬件控制引脚激活 | 仅默认控制（无中断/异常注入逻辑） | **17 / 17 路全部激活** |
| 单次 50 轮总覆盖率 | —（第 1 轮冷启动终点为 598 / 1168） | **813 / 1168（69.61%）**，耗时 **29.5 分钟** |

### 2. 代码结构变化（骨架对比）

```python
# 初始空白种子 h_0 (111 LOC, 仅 3 个基础函数，零测试策略)
├── parse_llm_stimulus()          # 解析模型返回的 JSON 汇编与控制字典
├── llm_propose_asm()             # 发起单次大模型调用
└── propose_stimuli()             # 只调一次 llm_propose_asm，没有任何本地生成器

# 经 4 轮实卡自演化后 h_004 (761 LOC, 12 个函数，自动长出 9 个参数化汇编生成器)
├── parse_llm_stimulus()
├── llm_propose_asm()             # 仅在探索新缺口时触发
├── gen_alu_bitmanip_sweep()      # 算术逻辑与 Zba/Zbb/Zbc/Zbs 位操作扫描
├── gen_multdiv_sweep()           # 乘除法与除零/溢出边界扫描
├── gen_decoder_illegal_mix_sweep() # 合法/非法指令混合译码扫描
├── gen_rvc_safe_sweep()          # 16-bit 压缩指令（RVC）安全序列扫描
├── gen_lsu_unaligned_mix_sweep() # 字节/半字/字及非对齐访存与等待周期扫描
├── gen_irq_fast_prio_sweep()     # 快速中断通道与优先级仲裁扫描
├── gen_hw_control_channel_sweep()# 17 路外部硬件控制与总线异常注入扫描
├── gen_csr_matrix_sweep()        # 机器态 CSR 读写矩阵扫描
├── gen_csr_cluster_sweep()       # 结合 RTL 源码块长出的 CSR 写使能与 Trap 往返扫描
└── propose_stimuli()             # 统一调度 9 个零 LLM 生成器 + 定向 LLM 探索
```

### 3. 四轮增长轨迹与关键模块覆盖率跃迁

- **第 1 轮（冷启动无源码 → `598 / 1168`，51.20%）**：从 111 行空白 `h_0` 出发，纯靠实卡覆盖率反馈经历 18 次接受演化与 11 次代码精简，自己摸索出 ALU、乘除、分支跳转、访存、RVC 和基础只读 CSR 扫描器；其中 92 / 118 条激励已摆脱大模型依赖。
- **第 2 轮（冷启动复现 → `616 / 1168`，52.74%）**：独立重跑稳定复现 50%+ 水平，通过 14 次饱和删减把最终代码压缩到更精炼的 401 非空行，同时把 `ibex_load_store_unit` 从 43/68 推高到 59/68。
- **第 3 轮（引入 RTL 源码切片 + 硬件引脚反馈 → `679 / 1168`，58.13%）**：模型首次直接读到未覆盖 `.sv` 源码与未用控制引脚统计，长出 `gen_irq_fast_prio_sweep` 和 `gen_hw_control_channel_sweep`，**首次点亮全部 17 / 17 路硬件控制引脚**，`ibex_controller`（30 → 40）和 `ibex_compressed_decoder`（18 → 26）明显抬升。
- **第 4 轮（按块聚合 RTL 源码 + 函数级补丁 + 放开通用 CSR/Trap 权限 → `813 / 1168`，69.61%）**：解除旧版本遗留的保守 CSR 限制后，模型读懂成片未覆盖的 CSR 写使能逻辑，长出 `gen_csr_cluster_sweep`，单模块 `ibex_cs_registers` 一举从第 1 轮的 **48 / 257（18.7%）** 冲到 **212 / 257（82.5%）**，整轮 29.5 分钟实现 **+134 点**单次跃升。

| 核心 RTL 模块 | 总点数 | 第 1 轮（冷启动） | 第 2 轮（复现） | 第 3 轮（源码+引脚） | 第 4 轮（按块源码+补丁） |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `ibex_cs_registers` | 257 | 48 (18.7%) | 42 (16.3%) | 60 (23.3%) | **212 (82.5%)** |
| `ibex_load_store_unit` | 68 | 43 (63.2%) | 59 (86.8%) | 59 (86.8%) | **61 (89.7%)** |
| `ibex_compressed_decoder` | 38 | 20 (52.6%) | 18 (47.4%) | 26 (68.4%) | **27 (71.1%)** |
| `ibex_controller` | 86 | 30 (34.9%) | 30 (34.9%) | 40 (46.5%) | **42 (48.8%)** |
| `ibex_decoder` | 335 | 175 (52.2%) | 181 (54.0%) | **194 (57.9%)** | 181 (54.0%) |
| `ibex_alu` | 221 | 140 (63.3%) | 144 (65.2%) | **159 (71.9%)** | 144 (65.2%) |
| **全芯片合计** | **1168** | **598 (51.20%)** | **616 (52.74%)** | **679 (58.13%)** | **813 (69.61%)** |

---

## 仓库结构

```text
vek280-gvh-platform/
├── vek280-gvh-agent/
│   ├── gvh/
│   │   ├── campaign.py       # 50 轮主循环编排、板卡执行与实卡打平探针
│   │   ├── harness_seed.py   # 空白种子 h_0 与通用 RISC-V ABI 约束模板
│   │   ├── evolver.py        # 演化触发器、函数级增量补丁、三道门控与回滚
│   │   ├── rtl_slicer.py     # 1168 位覆盖率前沿、按区域聚簇切片与引脚统计
│   │   ├── compiler.py       # .S 启动脚手架、RVC 对齐与 RISC-V GCC 编译封装
│   │   ├── tracer.py         # sys.setprofile 函数归因与 AST 安全审计
│   │   ├── llm_client.py     # 零依赖 OpenAI-compatible 客户端、思考强度与缓存统计
│   │   └── types.py          # 核心数据结构定义
│   ├── host/                 # VEK280 板卡通信与运行封装（JTAG / XDMA）
│   ├── data/                 # 1168 点 PCOV 位图映射与模块位置元数据
│   ├── tests/                # 36 项离线单元测试与端到端演化回归测试
│   └── run_on_g10_example.sh # 实卡启动脚本模板
└── experiments/              # 第 1–4 轮 VEK280 真机实验报告与演化产物归档
```

---

## 快速开始

### 1. 运行离线测试（无需板卡或 API Key）

```bash
cd vek280-gvh-agent
python3 -m unittest discover -s tests -v
```

### 2. 配置环境变量并启动 VEK280 实卡验证

```bash
export GVH_API_BASE_URL="https://<your-openai-compatible-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash-1214"
export GVH_EVOLVER_MODEL="deepseek-v4.1-flash-1214"
export GVH_REASONING_EFFORT="high"            # DeepSeek 默认 high（可选 low / medium / high / off）
export GVH_PROMPT_CACHE_KEY="vek280-gvh-cache" # 启用固定路由键，稳定命中服务端前缀缓存

cd vek280-gvh-agent
ROUNDS=50 STIMULI_PER_ROUND=4 bash run_on_g10_example.sh
```

常用环境变量说明：

| 变量名 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `GVH_API_BASE_URL` | OpenAI-compatible API 地址 | 必填 |
| `GVH_API_KEY` | API 密钥（仅通过环境变量传入，严禁写入代码） | 必填 |
| `GVH_MODEL` | 激励生成阶段使用的模型 | `deepseek-v4.1-flash-1214` |
| `GVH_EVOLVER_MODEL` | 代码演化阶段使用的模型 | 跟随 `GVH_MODEL` |
| `GVH_REASONING_EFFORT` | 推理思考强度 | DeepSeek 默认 `high` |
| `GVH_PROMPT_CACHE_KEY` | 前缀缓存路由键（自动追加角色后缀，设空关闭） | 脚本默认 `vek280-gvh-cache` |
| `GVH_API_STREAM` | 是否启用 SSE 流式返回（`1` / `0`） | `1` |
| `RTL_DIR` | Ibex `.sv` 源码目录（存在即开启源码切片） | `./data/rtl` |
| `SEED_HARNESS` | 热启动起始 `stimulus_harness.py` 路径 | 空（从 `h_0` 冷启动） |
