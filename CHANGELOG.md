# 更新日志（Changelog）

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.2.0] - 2026-12-20

首个可开源发布的版本：确定性内核 + 数据治理闭环 + 服务化底座 + 权限矩阵与安全告警。

### Added
- **计算引擎** `valuation_engine`（`packages/engine`）：纯函数、零 IO、全程 `Decimal`，覆盖自主研发/共同研发/委外研发三类取得方式与转让/许可/每股价格三类定价目的，输出 `detail`/`steps`/`warnings`/`requires_confirmation`。
- **数据治理**：`scripts/refresh_lpr.py`（LPR 勘误 + 权威快照）、`scripts/run_dq_pipeline.py`（DQ-001~DQ-006 六类规则、豁免清单、`--strict` 门禁）、`data/quality/dq_waivers.json`。
- **服务化** `services/api`：FastAPI 11 个端点，SQLite（WAL）+ 哈希链审计 + 幂等键 + 统一错误体 + `X-Request-Id`。
- **权限与告警**：声明式策略矩阵 42 条规则（角色×权限/工具×资源×对象归属×状态，默认拒绝）；越权/跨租户访问落审计并触发 `SECURITY_ALERT`（落库 `alert_log` + 结构化日志 + 可选 Webhook）。
- **验收资产**：67 组黄金用例（AC-01）、AC-05 压测脚本与结果留档、162 项自动化测试。
- **工程化**：MIT 协议、GitHub Actions（lint / 数据可复现 / 黄金用例版本一致性 / 测试 / 性能门禁）、Dockerfile + compose、Makefile、`docs/`（架构、数据治理、API）。

### Changed
- 数据版本 `params-2026.07.1` → **`params-2026.07.2`**（LPR 勘误，见下）。
- 数据质量状态 `review_required`（1 high + 9 medium）→ **`passed`**（9 条 medium 经复核登记豁免）。
- 路由处理函数改为同步 `def`，交 FastAPI 线程池执行，修复异步事件循环被同步计算与 SQLite 写入阻塞的问题（客户端 P95 由 821ms 降至 ~360ms，服务端 P95 2.08ms）。
- `elapsed_ms` 口径明确为「处理器入口 → 响应体就绪」，另设 `calc_ms` 单列引擎计算耗时，避免把 0.14ms 的纯计算当作端到端指标。

### Fixed
- **LPR 三处错值**（依据东方财富 `RPTA_WEB_RATE` 公开报价，快照见 `data/raw/eastmoney_lpr_snapshot.json`）：
  - `2024-01`：0.035 → **0.042**（5Y LPR 4.20%，原表 3.50%，偏低 70bp）
  - `2024-02`：0.035 → **0.0395**（3.95%，偏低 45bp）
  - `2024-09`：0.035 → **0.0385**（3.85%，偏低 35bp）
  影响：起始月或基准月落在这三个月的资金成本测算结果会变化（安居原表会导致资金成本被低估）。
- 修正旧版 HTML 的年费分段倒置、`ok` 字段缺失、缺月静默取旧值、`innerHTML` XSS、年限越界、超寿命无上限等问题（详见 README「缺陷修复对照表」）。
- 压测脚本预热顺序与 uvicorn 进程组回收（`killpg`），消除残留 worker 占用端口导致的 `ReadError`。

### Security
- `VALUATION_ENV=prod` 时禁用内置演示 Token，缺失 `VALUATION_TOKENS` 直接启动失败。
- 越权访问返回 403 且落 `outcome=denied` 审计；跨租户访问返回 404 掩蔽资源存在性。

## [0.1.0] - 2026-12-20

内部里程碑（未公开发布）：完成旧版单文件 HTML 的参数抽取（ODS）与首版确定性引擎、67 组黄金用例、152 项测试与 AC-05 压测。
