# API 使用说明

Base URL：`http://127.0.0.1:8000`（本地）  ·  交互文档：`/docs`（Swagger）与 `/redoc`

## 1. 启动

```bash
# 本地（dev，使用内置演示 Token）
PYTHONPATH=services/api .venv/bin/python -m uvicorn app.main:app --port 8000

# 生产（prod，必须注入 Token，否则启动失败）
VALUATION_ENV=prod \
VALUATION_TOKENS='{"s3cr3t-admin":{"subject_id":"u-admin","tenant_id":"t-acme","role":"admin"}}' \
PYTHONPATH=services/api .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
```

## 2. 认证

所有请求除 `/healthz` 外均需：

```
Authorization: Bearer <token>
```

| 演示 Token（仅 dev/staging） | 角色 | 租户 |
|---|---|---|
| `dev-analyst-token` | analyst | t_demo |
| `dev-analyst2-token` | analyst | t_demo |
| `dev-reviewer-token` | reviewer | t_demo |
| `dev-admin-token` | admin | t_demo |
| `dev-viewer-token` | viewer | t_demo |
| `dev-other-tenant-token` | analyst | t_other |

## 3. 一次最小测算

```bash
curl -s http://127.0.0.1:8000/api/v1/evaluations/calc \
  -H 'Authorization: Bearer dev-analyst-token' \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-0001' \
  -d '{
    "name": "某固态电池正极材料技术",
    "achievement_type": "发明专利",
    "acquisition_way": "自主研发",
    "transaction_purpose": "转让实施一次性定价",
    "license_type": "普通许可",
    "base_date": "2026-07",
    "apply_date": "2024-05",
    "start_date": "2023-03",
    "end_date": "2025-10",
    "life_years": 20,
    "rd_expense": "560",
    "material_cost": "40",
    "travel_cost": "20",
    "other_cost": "20",
    "staff_total": "260",
    "items_count": 4,
    "implementation_times": 4
  }'
```

响应关键字段：

```json
{
  "ok": true,
  "pricing": {"share": "1.000000", "transfer": "1081.700642", "per_use": null, "license_ordinary": null},
  "detail": {"eval_value": "1081.700642", "decay": "0.10", "used_years": 2, "k1": "...", "...": "..."},
  "steps": ["...20 步带公式说明的计算过程..."],
  "warnings": [],
  "requires_confirmation": false,
  "engine_version": "cost-2026.1",
  "data_version": "params-2026.07.2",
  "calc_ms": 0.116,
  "elapsed_ms": 1.681,
  "request_id": "...",
  "audit_id": 42
}
```

> `eval_value` 位于 `detail.eval_value`（评估值，万元），定价结果在 `pricing`：`transfer`（转让一次性）、`per_use`（每次价格）、`license_*`（许可）按所选定价目的返回，未涉及为 `null`。

> 金额单位：输入输出均为**万元**；`spec_pages`/`items_count` 为页/项；`staff_monthly_salary`、`agent_fee` 为**元**。

## 4. 端点一览

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/healthz` | 免认证 | 健康检查（含 engine/data 版本） |
| GET | `/api/v1/meta` | 任意认证 | 版本、质量状态、参数覆盖、当前角色权限 |
| GET | `/api/v1/params/{dataset}?month=YYYY-MM` | `param:query` | `price_index` / `lpr_5y` / `nuclear` 精确查询 |
| POST | `/api/v1/evaluations/calc` | `calc:run` | 纯计算，不落评估记录 |
| POST | `/api/v1/evaluations` | `eval:create` | 创建评估记录（`draft`），body 为 `{"input": {...}}` |
| GET | `/api/v1/evaluations` | `eval:read:own` / `eval:read:tenant` | 列表（analyst 仅自己） |
| GET | `/api/v1/evaluations/{id}` | 同上 + 归属校验 | 详情；跨租户 404 |
| POST | `/api/v1/evaluations/{id}/confirm` | `eval:review` | `draft → confirmed`（重复确认 409） |
| GET | `/api/v1/audit-logs` | `audit:read` | 审计日志 + 哈希链校验 |
| GET | `/api/v1/dq/issues` | `dq:read` | 数据质量问题（可按 severity 过滤） |
| GET | `/api/v1/alerts` | `alert:read` | 安全告警（越权、跨租户等） |

## 5. 错误码与状态映射

统一错误体：

```json
{"error": {"code": "E2002", "message": "参数过期：基准月 2026-12 超出参数覆盖 2026-07", "field": "base_date", "details": {}},
 "request_id": "..."}
```

| code | HTTP | 含义 | 处理建议 |
|---|---|---|---|
| `E1001` | 422 | 必填字段缺失 | 按 `field` 补齐 |
| `E1002` | 422 | 业务校验失败（区间越界、日期顺序等） | 按 `field` + `message` 修正 |
| `E2001` | 409 | 参数文件缺失/不可读（服务端配置问题） | 检查 `VALUATION_CLEAN_DIR` / `VALUATION_PARAMS_PATH` |
| `E2002` | 409 | 参数过期（请求月份晚于参数最新月） | 发布新参数版本，或显式 `allow_stale: true`（会出 high 告警并要求确认） |
| `E2003` | 409 | 参数缺失（早于覆盖起点 / 该月无数据） | 调整日期或补参数 |
| — | 401 | Token 无效/缺失 | 检查 `Authorization` |
| — | 403 | 角色无权限（已落审计 + 告警） | 申请权限或换角色 |
| — | 404 | 资源不存在或跨租户（掩蔽） | 确认 `tenant_id` 归属 |
| — | 409 | 幂等冲突（同 key 不同请求体） / 状态冲突 | 换 `Idempotency-Key` 或查询当前状态 |
| `E3001` | 503 | 存储层暂不可用（写锁 / IO 错误） | 按 `Retry-After` 重试；幂等键可安全重放 |
| `E3002` | 504 | 计算耗时超出预算（`details.calc_ms` / `details.budget_ms`） | 重试或缩小输入范围 |
| `E4001` | 503 | 审计不可写，写操作已 fail-closed 回滚 | 稍后重试；不得绕过审计 |
| `E4002` | 503 | 幂等存储不可用（业务侧转为 `X-Idempotency-Degraded: true` 继续） | 调用方自行去重 |

> 降级响应统一带 `Retry-After: 1`，且**不包含**堆栈、文件路径或 SQL 原文。完整降级契约见 [AC02_FAULT_INJECTION.md](AC02_FAULT_INJECTION.md)。

## 6. 幂等与追踪

- `Idempotency-Key: <uuid>`：同键同体 → 回放首次结果并回 `X-Idempotent-Replay: true`；同键异体 → `409 IDEMPOTENCY_CONFLICT`；
- `X-Request-Id: <uuid>`：不传则服务端生成，响应头与错误体均回显，可贯穿日志与审计；
- 幂等键按 `(tenant_id, endpoint, key)` 隔离并持久化在 `idempotency_keys` 表；当前**未实现自动过期**（长期运行建议定期归档清理）。
- 幂等存储写入失败时业务不失败：响应带 `X-Idempotency-Degraded: true`（调用方需自行去重）。
- 同一 `Idempotency-Key` 重复提交 10 次 → 仅 1 条记录、9 次回放（AC-02 F12 已验证）。

## 6.1 故障注入（仅 dev / staging / CI）

```bash
VALUATION_FAULTS="db_locked::1;calc_slow_ms:800:1" VALUATION_CALC_BUDGET_MS=300 PYTHONPATH=services/api .venv/bin/python -m uvicorn app.main:app --port 8000
```

- 语法 `kind[:value][:count]`，`count` 缺省 `always`；支持 `params_io`、`db_locked`、`db_io`、`audit_fail`、`idem_fail`、`alert_hang`、`calc_slow_ms`；
- `VALUATION_ENV=prod` 下设置 `VALUATION_FAULTS` → 进程拒绝启动；
- 启用时 `/healthz` 会多返回一个 `faults` 字段便于确认注入状态（非生产且启用时才出现）。

## 7. 权限矩阵（42 条规则，默认拒绝）

| 权限 | analyst | reviewer | admin | viewer |
|---|:--:|:--:|:--:|:--:|
| `calc:run` | ✅ | ✅ | ✅ | ❌ |
| `eval:create` | ✅ | ❌ | ✅ | ❌ |
| `eval:read:own` | ✅ | ❌ | ✅ | ✅ |
| `eval:read:tenant` | ❌ | ✅ | ✅ | ❌ |
| `eval:review`（仅 draft） | ❌ | ✅ | ✅ | ❌ |
| `audit:read` | ❌ | ✅ | ✅ | ❌ |
| `dq:read` | ❌ | ✅ | ✅ | ❌ |
| `alert:read` | ❌ | ✅ | ✅ | ❌ |
| `param:query` | ✅ | ✅ | ✅ | ❌ |
| `param:publish` | ❌ | ❌ | ✅ | ❌ |

状态维度补充规则：`eval:review` 对 `confirmed` 状态显式 `deny`（reviewer / admin 各 1 条），防止重复确认。

## 8. 健康检查与探针

```bash
curl -s http://127.0.0.1:8000/healthz
# {"status":"ok","service":"valuation-api","engine_version":"cost-2026.1","data_version":"params-2026.07.2"}
# 质量状态请查 GET /api/v1/meta（免登录不可见）
```
