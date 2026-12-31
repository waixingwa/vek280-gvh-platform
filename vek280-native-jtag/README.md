# VEK280 Native JTAG Platform（JTAG 默认主力，XDMA/QDMA 平级保留）

面向 AMD Versal VEK280（`xcve2802-vsvh1760-2MP-e-S`）的独立、轻量 Ibex-PCOV（1168 控制路径点）验证底座。

## 设计原则
1. **彻底消除“JTAG 继承假装 XDMA”的耦合**：软件侧抽象出统一基类 `AxiTransport`（`host/transport.py`），下挂两个平级实现：
   - `JtagTransport`（**默认启用**）：长驻 `xsdb -quiet` → MicroBlaze/MDM → `mwr`/`mrd`；
   - `XdmaTransport`（**完整保留**）：`/dev/xdma0_h2c_0` & `/dev/xdma0_c2h_0`，加 `--transport xdma` 即可无缝切换回 PCIe DMA 板卡。
2. **硬件侧默认纯 JTAG 无 QDMA，同时保留双主 QDMA 模式**：
   - `hw/scripts/build_vek280_pdi.py --mode jtag`（默认）：不例化 QDMA/PCIe，50 MHz 极简 `CIPS + MicroBlaze + MDM + SmartConnect(1主3从) + XPM BRAM + Ibex-PCOV`；
   - `hw/scripts/build_vek280_pdi.py --mode dual-qdma`（保留）：启用 `QDMA 5.0 (S00) + JTAG MicroBlaze (S01)` 双主互联。
3. **内置 4 条 Versal 防死锁护栏**：保留最小 `versal_cips`（缝合 MDM + 50 MHz 时钟）、使用自清零 `vek280_pl_reset`、使用电平应答 `vek280_mb_lmb_rom`（`bri 0; nop`）、强制校验双口 BRAM 字节地址位宽。
4. **为后续 Growing Harness 预留干净的第 0 层外核 API**：`Vek280Runner.run_program(words, controls) -> RunResult`。

## 目录结构
- `hw/scripts/create_vek280_bd.tcl` / `build_vek280_pdi.py`：VEK280 BD 与构建入口
- `hw/rtl/`、`hw/constraints/`：板级自包含 RTL 与 PCIe 约束（`dual-qdma` 模式用）
- `host/transport.py`：`AxiTransport` 基类、`JtagTransport`（默认）、`XdmaTransport`（保留）
- `host/protocol.py`：与 `avp_csr.sv` 逐比特一致的镜像打包、18 字段控制 ABI 与 256B 响应编解码
- `host/coverage.py`：1168 点 `pcov_bitmap_map.json` 解码与并集 OR 统计
- `host/vek280_runner.py`：传输无关的统一执行器与 CLI
- `tests/`：硬件模拟器、新旧协议逐字节差分测试、Tcl 静态审计与 `g10` 实机验收脚本

## 4 级验证命令
```bash
# Level 1（本机离线，零硬件依赖：新旧协议逐字节差分 + JTAG/XDMA 平级验证 + Tcl 静态审计）
python -m unittest discover -s tests -v

# Level 2（上传 g10 后，2 分钟 Vivado BD 静态校验，不综合不碰板）
bash tests/verify_on_g10.sh level2

# Level 3（上传 g10 后，用现有已验证 PDI 测试新纯 JTAG 软件，核对 wait2 260/1168 与黄金 SHA-256）
bash tests/verify_on_g10.sh level3

# Level 4（上传 g10 后，生成无 QDMA 纯 JTAG 新 PDI，烧板后复跑 level3 终审）
bash tests/verify_on_g10.sh level4
```
