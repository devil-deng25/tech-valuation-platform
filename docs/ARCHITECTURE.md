# 系统架构（Architecture）

## 1. 分层与依赖方向

```
┌──────────────────────────────────────────────────────────────────┐
│  调用方：Web 前端 / 批处理 / Agent 工具网关（后续 Phase）            │
└───────────────────────────────┬──────────────────────────────────┘
                                │ HTTP + Bearer Token
┌───────────────────────────────▼──────────────────────────────────┐
│  services/api（FastAPI）                                          │
│  ├─ 认证鉴权：token → Principal → policy.decide()（默认拒绝）        │
│  ├─ 幂等：Idempotency-Key + 请求体规范化哈希                        │
│  ├─ 编排：校验 → 引擎计算 → 持久化 → 审计（哈希链）→ 告警            │
│  └─ 统一错误体 + X-Request-Id                                      │
└───────┬───────────────────────────────┬──────────────────────────┘
        │ 只读参数（ParamStore）          │ 写入（SQLite / 未来 PG）
┌───────▼───────────────┐      ┌────────▼─────────────────────────┐
│ packages/engine        │      │ data/clean/params_clean.json      │
│ 纯函数 · 零 IO · Decimal│      │ 由 DQ 流水线产出，带 data_version  │
└────────────────────────┘      └──────────────────────────────────┘
                                        ▲
                                        │ ODS → 勘误 → DQ → Clean
                              ┌─────────┴──────────────────────────┐
                              │ scripts/（离线数据流水线）           │
                              └────────────────────────────────────┘
```

依赖方向严格单向：`api → engine`，`engine` 不反向依赖任何服务；数据由离线流水线写入 `data/clean/`，运行时只读。

## 2. 一次测算的调用链

1. `POST /api/v1/evaluations/calc`，中间件注入 `request_id`；
2. 认证：`Authorization: Bearer <token>` → `Principal(user_id, tenant_id, role)`；
3. 鉴权：`require_permission("calc:run")` → `policy.decide()`，拒绝则 `403` + 审计 `outcome=denied` + `SECURITY_ALERT`；
4. 幂等预检：`Idempotency-Key` + 请求体规范化 JSON 的 SHA-256；命中同键同体则回放（`X-Idempotent-Replay: true`），同键异体 `409 IDEMPOTENCY_CONFLICT`；
5. 计算：`calculate(input, store)` → 校验错误 `E1001/E1002`、参数过期 `E2002`、参数缺失 `E2003`；
6. 持久化（`/evaluations` 系列）与审计追加：`prev_hash → entry_hash` 链式串联；
7. 响应：`CalculationResult` + `request_id` / `audit_id` / `calc_ms` / `elapsed_ms`。

> 计时口径：`calc_ms` 只含引擎计算；`elapsed_ms` 为「处理器入口 → 响应体就绪」，含计算 + 落库 + 序列化，是 AC-05 的考核口径。

## 3. 计算内核设计

- **两套路径**：委外研发（合同价格口径）与自主研发/共同研发（成本法口径：账面成本 → 资金成本 → 合理利润 → 技术系数 → 衰减）。
- **可追溯**：`detail` 给全部中间量（`k/k1/k2`、`decay`、`fund_cost`、`profit`、`tech_factor`…），`steps` 给带公式说明的步骤序列，`warnings` 给口径假设与风险提示。
- **失效显式化**：任何「算不准」的情形（缺月、过期、超寿命、跨口径假设）都表现为错误码或 high/medium 告警 + `requires_confirmation`，绝不静默取近似值。
- **版本绑定**：结果同时携带 `engine_version`（公式口径）与 `data_version`（参数快照），历史记录持久化两者，可完整重放。

## 4. 数据层

`ODS(raw) → 勘误(refresh_lpr) → DQ(规则+豁免) → Clean(唯一消费层)`

- 引擎只认 `data/clean/params_clean.json`，带 `data_version`、血缘（原始文件 sha256、快照 sha256）、质量摘要；
- 数据质量状态：`passed` / `review_medium` / `review_required`；`--strict` 下存在未豁免 high 级问题即失败，用作发布门禁；
- 详见 [DATA_GOVERNANCE.md](DATA_GOVERNANCE.md)。

## 5. 安全模型

| 机制 | 实现位置 | 说明 |
|---|---|---|
| 认证 | `security.load_tokens` | 生产必须 `VALUATION_TOKENS` 注入；prod 下无此变量即启动失败 |
| 授权 | `policy.POLICY_MATRIX` | 42 条规则，四维（角色 / 权限 / 资源归属 / 状态），默认拒绝 |
| 对象级隔离 | `main.py` 各详情端点 | 跨租户 404（不暴露存在性）、同租户非本人 403 |
| 审计 | `db.append_audit` | SHA-256 哈希链，`GET /api/v1/audit-logs` 返回 `chain` 校验结果 |
| 告警 | `alerts.emit_alert` | 落 `alert_log` + 结构化日志 + 可选 Webhook |
| 输入安全 | `models.py` | `extra=forbid`、文本去标签、限长 200 |

## 6. 并发与性能

- 路由处理函数为同步 `def`，由 FastAPI 线程池调度；避免同步计算/DB 写入阻塞事件循环（这正是 0.2.0 修复的性能缺陷）。
- 压测（`scripts/perf_ac05.py`，50 并发 × 500 次，单 worker）：服务端 P50 1.06ms / P95 2.25ms / P99 2.60ms、max 11.0ms，错误率 0%。
- 多进程：`uvicorn --workers N` 可直接扩容；SQLite 已开 WAL，读并发良好；写并发放大需迁移 PostgreSQL。

## 7. 容错与降级（AC-02）

```
请求 ──► 路由（同步 def，线程池）
          │  依赖调用：db.connect / append_audit / save_idempotency / alerts.emit_alert
          │  故障注入控制器（仅 dev/staging/CI；prod 设置即拒绝启动）
          ▼
    ┌─────────────────────────────┬──────────────────────────────────────┐
    │ 可继续的降级（显式标记）      │ 不可继续的故障（fail-fast / fail-closed）│
    │ 幂等存储失败 → X-Idempotency- │ 存储写锁/IO → 503 E3001 + Retry-After  │
    │   Degraded: true             │ 审计不可写   → 503 E4001，业务同事务回滚 │
    │ 告警通道挂起 → 后台线程        │ 计算超预算   → 504 E3002，不落业务记录   │
    │ 数据源不可用 → 沿用旧快照      │ 参数损坏     → 启动即退出（fail-fast）    │
    └─────────────────────────────┴──────────────────────────────────────┘
```

- 契约：稳定错误码 + `Retry-After`；不泄漏堆栈/路径/SQL；写操作与审计同事务（`db.create_evaluation_atomic` / `confirm_evaluation_atomic`）。
- 注入语法：`VALUATION_FAULTS="kind[:value][:count]"`；`params_io | db_locked | db_io | audit_fail | idem_fail | alert_hang | calc_slow_ms`。
- 上游数据源：`scripts/refresh_lpr.py::fetch_json` 3 次尝试 + 退避抖动 + 429 `Retry-After`；`validate_snapshot` 拒绝空/缺月/缺字段/越界；耗尽后沿用既有快照并写 `data_source_events.jsonl`。
- DQ 门禁：`--strict` 遇到未豁免 high 问题不覆盖 `params_clean.json`。
- 演练：`scripts/ac02_fault_injection.py`（14 类 × 3 次，含 `SIGKILL`）→ `var/ac02_result.json`；逐类证据见 [AC02_FAULT_INJECTION.md](AC02_FAULT_INJECTION.md)。

## 8. 演进路线（与 AC 对应）

| 阶段 | 内容 | 对应验收 |
|---|---|---|
| Phase 0-1（已完成） | 确定性引擎、数据流水线、API 底座、黄金用例、压测、权限矩阵 + 告警 | AC-01 / AC-04 / AC-05 |
| Phase 1+（已完成） | 故障注入与降级（API 14 类进程级 + 数据源/DQ 9 类，×3 次） | AC-02 |
| Phase 2 | 定时 ETL 与参数发布审批流、PostgreSQL 迁移；LLM/OCR/对象存储/报告渲染层的故障场景随 Phase 3-4 补齐 | AC-02 余项 |
| Phase 3 | Agent 编排层（Plan-and-Solve + ReAct）、反思 L1/L2/L3、工具网关（鉴权/限流/幂等/审计） | AC-03 |
| Phase 4 | 前端表单 + 报告渲染 + Playwright E2E | AC-06 |
