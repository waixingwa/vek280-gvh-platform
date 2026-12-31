# `vek280-gvh-agent`

VEK280 自演化硬件验证框架的核心工程目录，完整架构说明、演化机制与实卡跑分请参见仓库根目录的总文档 [`../README.md`](../README.md)。

## 快速命令

### 离线单元测试（36 项，无需硬件与网络）

```bash
python3 -m unittest discover -s tests -v
```

### VEK280 实卡运行

```bash
export GVH_API_BASE_URL="https://<your-endpoint>/v1"
export GVH_API_KEY="<your-api-key>"
export GVH_MODEL="deepseek-v4.1-flash-1214"
export GVH_EVOLVER_MODEL="deepseek-v4.1-flash-1214"
export GVH_REASONING_EFFORT="high"

ROUNDS=50 STIMULI_PER_ROUND=4 bash run_on_g10_example.sh
```

完整启动参数见 [`run_on_g10_example.sh`](run_on_g10_example.sh)。
