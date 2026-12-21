# 验收汇总 · v0.4.0

- 版本：v0.4.0（commit `e6ae30b`）
- CI 运行：https://github.com/devil-deng25/tech-valuation-platform/actions/runs/50725918767 （8 个 job 全部通过）
- 固定口径：`ENGINE_VERSION=cost-2026.1`、`data_version=params-2026.07.2`

| 验收项 | 结果 | 关键证据 |
|---|---|---|
| AC-01 数据溯源与可复现 | 通过 | `data_version=params-2026.07.2`，`check_data_reproducible` 通过；CI data gate 绿 |
| AC-02 故障注入（21 类 ×3） | **通过** 21/21 类，63 次 | `ac02_result.json`（生成 2026-12-21T04:07:04Z） |
| AC-03 反思自检拦截（10 类 ×3） | **通过** 30/30，命中率 100%；正常误判率 1.59% ≤5% | `ac03_result.json`（生成 2026-12-21T03:30:09Z） |
| AC-04 越权拒绝与告警 | 通过 | `ENFORCE_AUTH=prod` 矩阵 164 条、默认拒绝；越权 403 + 审计 denied + SECURITY_ALERT；CI 绿 |
| AC-05 单次计算延迟 | **通过** P95 2.25 ms (<300)，错误率 0% | `perf_ac05_result.json`（500 请求 / 并发 50，吞吐 325.2 rps） |
| AC-06 端到端 | **通过** 20/20；P95 155.8 ms (<60s)，表单路径 100% ≤10s；阻断路径 4 项断言全过 | `ac06_result.json`（真实浏览器 Playwright） |

## 附件

- `ac02_result.json`：21 类故障 × 3 次逐项观测（含 Agent 崩溃续跑）
- `ac03_result.json`：10 类注入错误 × 3 变体逐项命中 + 正常用例误判检查
- `ac06_result.json`：20 次真实浏览器提交 + 阻断场景断言
- `perf_ac05_result.json`：AC-05 压测原始结果（服务端 handler 耗时口径）
