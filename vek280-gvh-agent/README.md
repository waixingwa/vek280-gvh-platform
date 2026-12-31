# VEK280 Growing Verification Harness (`vek280-gvh-agent`)

面向 **AMD Versal VEK280 + Ibex RISC-V（PCOV 1168 控制路径点）** 的自演化硬件验证框架。

## 核心设计

1. **纯标准 RISC-V 汇编（`.S`）激励**：
   - 所有激励直接以标准 RISC-V 汇编（RV32IMC + Zba/Zbb/Zbc/Zbs + Zicsr + Zifencei）+ 硬件事件控制字典输出，拒绝 C 源码；
   - `gvh/compiler.py` 自动附带启动脚手架与观测宏，处理 RVC 16-bit 对齐，调用 `riscv-none-elf-gcc` + `riscv-none-elf-objcopy` 生成机器码并校验镜像大小。
2. **源码驱动的自演化与精简**：
   - 从极简无策略种子 `h_0` 起步，`gvh/rtl_slicer.py` 按区域聚合未覆盖点并可选切出对应 SystemVerilog 源码；
   - `gvh/tracer.py` 基于 `sys.setprofile` 做函数级调用归因与 AST 安全审计；
   - `gvh/evolver.py` 支持函数级增量补丁、3 道门控验收（AST 审计 → 样本回放与干跑 → 帕累托与真机打平裁决）以及自动回滚。
3. **内置板卡通信与通用 OpenAI-compatible HTTP 客户端**：
   - `host/` 内置板卡通信协议与运行器（支持 `--transport jtag` 与 `--transport xdma`）；
   - `gvh/llm_client.py` 零外部依赖，端点与密钥全部通过环境变量注入。

## 环境变量配置（实机运行）

```bash
export GVH_API_BASE_URL="https://<your-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash-1214"
export GVH_EVOLVER_MODEL="deepseek-v4.1-flash-1214"
export GVH_REASONING_EFFORT="high"   # DeepSeek 思考强度默认为 high（高）
```

## 离线测试

```bash
cd vek280-gvh-agent
python3 -m unittest discover -s tests -v
```

## 实卡启动

详见 [`run_on_g10_example.sh`](run_on_g10_example.sh)。
