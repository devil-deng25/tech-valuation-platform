# API 使用说明

Base URL：`http://127.0.0.1:8000`（本地）  ·  交互文档：`/docs`（Swagger）与 `/redoc`

## 1. 启动

```bash
# 本地（dev，使用内置演示 Token）
PYTHONPATH=services/api .venv/bin/python -m uvicorn app.main:app --port 8000

# 生产（prod，必须注入 Token，否则启动失败；多 worker 建议外置状态见 7.4）
VALUATION_ENV=prod \
VALUATION_TOKENS='{"s3cr3t-admin":{"user_id":"u-admin","tenant_id":"t-acme","role":"admin"}}' \
VALUATION_REDIS_URL=redis://127.0.0.1:6379/0 \
VALUATION_CHECKPOINT_BACKEND=postgres \
VALUATION_CHECKPOINT_DSN=postgresql://user:pass@127.0.0.1:5432/valuation \
PYTHONPATH=services/api .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4
```

> 可选依赖按需安装：`pip install -e "services/api[postgres,redis,observability,auth,s3]"`。完整 extras 见 `services/api/pyproject.toml`。

## 2. 认证

所有请求除 `/healthz`、`/metrics`（未配置 Token 时）外均需：

```
Authorization: Bearer <token>
```

认证模式由 `VALUATION_AUTH_MODE` 控制（P1-10）：`token`（默认，静态表）/ `oidc`（OIDC JWT：`VALUATION_OIDC_ISSUER`、`VALUATION_OIDC_AUDIENCE`、`VALUATION_OIDC_JWKS_URL` 或 `VALUATION_OIDC_JWKS_FILE`，可用 `VALUATION_OIDC_ALGORITHMS` 白名单，默认 `RS256`，禁用 `none`；校验 `iss/aud/exp/sub`，`role`/`tenant_id` 声明可经 `VALUATION_OIDC_ROLE_CLAIM`、`VALUATION_OIDC_TENANT_CLAIM` 映射）/ `hybrid`（先静态 Token 再 OIDC）。`prod` 下 `token`/`hybrid` 仍必须注入 `VALUATION_TOKENS`；纯 `oidc` 无需静态 Token。失败统一 `401` + `WWW-Authenticate: Bearer`。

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
| GET | `/healthz` | 免认证 | 健康检查（含 `version`、engine/data 版本、`observability`、`limiter_backend`、`checkpointer_backend`、`auth_mode`、`object_store`） |
| GET | `/metrics` | 可匿名（内网）；设置 `VALUATION_METRICS_TOKEN` 后需 `Authorization: Bearer <token>` 或 `X-Metrics-Token` | Prometheus 指标（Prometheus text 格式） |
| GET | `/api/v1/meta` | 任意认证 | 版本、质量状态、参数覆盖、当前角色权限 |
| GET | `/api/v1/params/{dataset}?month=YYYY-MM` | `param:query` | `price_index` / `lpr_5y` / `nuclear` 精确查询 |
| POST | `/api/v1/evaluations/calc` | `calc:run` | 纯计算，不落评估记录 |
| POST | `/api/v1/evaluations` | `eval:create` | 创建评估记录（`draft`），body 为 `{"input": {...}}` |
| GET | `/api/v1/evaluations` | `eval:read:own` / `eval:read:tenant` | 列表（analyst 仅自己） |
| GET | `/api/v1/evaluations/{id}` | 同上 + 归属校验 | 详情；跨租户 404 |
| POST | `/api/v1/evaluations/{id}/confirm` | `eval:review` | `draft → confirmed`（重复确认 409） |
| GET | `/api/v1/audit-logs` | `audit:read` | 审计日志 + 哈希链校验 |
| GET | `/api/v1/dq/issues` | `dq:read` | 数据质量问题（可按 severity 过滤） |
| GET | `/api/v1/alerts` | `alert:read` | 安全告警；admin/auditor 额外可见系统级告警（`tenant_id=NULL`，如 `OUTBOX_BACKLOG` / `OUTBOX_DEAD_LETTER`） |
| POST | `/api/v1/agent/runs` | `agent:run`（analyst / reviewer / admin） | 提交 Agent 全流程（校验 → 规划 → 工具调用 → 反思 → 评估 → 报告）；可带 `doc_text` 走文档抽取；阻断时 `status=blocked` 且无 `report_id` |
| GET | `/api/v1/agent/runs` | `agent:read:own` / `agent:read:tenant` | 当前租户的 Agent 运行列表（analyst 仅自己） |
| GET | `/api/v1/agent/runs/{run_id}` | `agent:read:own` / `agent:read:tenant` | 运行详情：`summary` + `detail.{steps, reflections, plan_snapshots, report}`；跨租户 404 |
| POST | `/api/v1/agent/runs/{run_id}/resume` | `agent:run`（仅运行发起人） | 从最近检查点续跑（进程崩溃后恢复）；非 `running/failed` 状态 409 |
| GET | `/api/v1/reports/{report_id}/download` | `report:read:own` / `report:read`（归属校验） | 下载 HTML 报告；响应头 `X-Report-Sha256`、`X-Report-Status`；阻断/未生成 404 |
| GET | `/api/v1/tool-calls` | `tool_call:read` | 工具调用审计流水（actor / tool / args 摘要 / outcome / 耗时）；analyst 403 |
| POST | `/api/v1/param-releases` | `param:publish` | 创建参数发布单（`draft`）；写审计 `param.release.create` |
| GET | `/api/v1/param-releases` | `param:query` | 发布单列表 |
| GET | `/api/v1/param-releases/active?month=YYYY-MM` | `param:query` | 查询指定月份生效中的参数发布（`effective_from <= month <= effective_until`，忽略已撤回/过期的生效单） |
| GET | `/api/v1/param-releases/{id}` | `param:query` | 发布单详情（含候选报告摘要 `report_json` 与候选路径） |
| POST | `/api/v1/param-releases/{id}/approve` | `param:approve` | 批准发布单；**创建人不可自批（409 `SELF_APPROVAL_FORBIDDEN` + 审计 denied + 告警）**；达到双人复核后执行 **参数发布门禁**（DQ 严格门禁 + 67 条黄金用例按候选参数重算对齐 + 差异报告，失败 `gate_failed` 并告警 `PARAM_RELEASE_GATE_FAILED`），门禁通过方为 `effective`；生效窗口 `effective_from/effective_until` 非法 422；返回含 `gate` 摘要；终态 409 |
| POST | `/api/v1/param-releases/{id}/reject` | `param:approve` | 驳回发布单（终态，不可再批准） |
| POST | `/api/v1/param-releases/{id}/revoke` | `param:approve` | 撤回生效中的发布单（写审计，仅 `effective` 可撤回） |
| GET | `/api/v1/outbox` | `audit:read`（可选 `?status=pending|done|dead`） | 事务外补偿队列 + `stats`（pending/dead/oldest_pending_age_s 等） |
| GET | `/api/v1/dead-letters` | `audit:read` | 超过最大重试次数（默认 3）的补偿任务死信列表（含 `payload` 与重放状态）+ `stats` |
| POST | `/api/v1/dead-letters/{dead_letter_id}/replay` | `dead_letter:replay`（仅 admin） | 重放 `outbox:report_upload` 死信（校验报告租户，跨租户 404 + `CROSS_TENANT_ACCESS` 告警；不支持来源/已重放 409；失败 502 保留死信并告警 `DEAD_LETTER_REPLAY_FAILED`；成功写 `dead_letter.replay` 审计） |
| GET | `/` | 免认证 | 302 → `/ui/`（轻量前端，静态资源由 FastAPI 托管） |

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

- 语法 `kind[:value][:count]`，`count` 缺省 `always`（一次性故障写 `kind::1`，不要写成 `kind:1`——后者表示 value=1、无限次）；支持 `params_io`、`db_locked`、`db_io`、`audit_fail`、`idem_fail`、`alert_hang`、`calc_slow_ms`、`tool_slow_ms`、`report_fail`、`report_slow_ms`、`ocr_fail`、`llm_timeout`、`llm_5xx`、`llm_bad_json`、`agent_crash_step`、`object_store_fail`；
- `VALUATION_ENV=prod` 下设置 `VALUATION_FAULTS` → 进程拒绝启动；
- 启用时 `/healthz` 会多返回一个 `faults` 字段便于确认注入状态（非生产且启用时才出现）。

## 7. 权限矩阵（170 条矩阵规则，默认拒绝）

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
| `param:approve` | ❌ | ❌ | ✅ | ❌ |
| `agent:run` / `agent:read:own` / `report:read:own` | ✅ | ❌ | ✅ | `agent:read:own` ✅ / `report:read:own` ✅ |
| `agent:read:tenant` / `report:read` / `tool_call:read` | ❌ | ✅ | ✅ | ❌ |
| `tool:*`（网关鉴权，逐工具声明） | 见 `policy.TOOL_PERMISSIONS` | ✅ 只读工具 | ✅ 全部 | ❌ |

状态维度补充规则：`eval:review` 对 `confirmed` 状态显式 `deny`（reviewer / admin 各 1 条），防止重复确认。
P1-8 新增权限 `dead_letter:replay`（资源 `dead_letter`，仅 admin allow），矩阵从 164 条扩展到 170 条；`auditor` 可读审计/告警/工具调用但不含重放。

## 7.1 Agent 编排接口

```bash
# 提交一次 Agent 全流程（纯表单路径）
curl -s localhost:8000/api/v1/agent/runs \
  -H 'Authorization: Bearer dev-analyst-token' -H 'Content-Type: application/json' \
  -d '{"input": { /* 同 /evaluations/calc 的输入体 */ }}' | jq '{run_id, status, eval_value, report_id}'

# 查步骤/反思/报告；续跑崩溃的 run
curl -s localhost:8000/api/v1/agent/runs/$RUN_ID -H 'Authorization: Bearer dev-analyst-token'
curl -s -X POST localhost:8000/api/v1/agent/runs/$RUN_ID/resume -H 'Authorization: Bearer dev-analyst-token'
```

响应要点：

| 字段 | 说明 |
|---|---|
| `status` | `succeeded` / `blocked` / `failed` / `running` |
| `eval_value` | 成功时的评估值（万元，字符串 Decimal）；阻断时为 `null` |
| `report_id` / `report_download_url` | 成功时给出；阻断时均为 `null` |
| `error` | 失败/阻断原因摘要（如反思规则命中说明） |
| `detail.steps[]` | 每步 `seq / tool / thought / status(ok|error|skipped) / latency_ms / phase_ms` |
| `detail.reflections[]` | `round / rule_id / severity / action / issue / resolved` |
| `detail.report` | `report_id / sha256 / object_store`（`stored` 或 `pending_outbox`） |

可选 `doc_text`（≤20000 字）走文档抽取：命中 10 类提示注入话术 → 反思 `RF-L1-009-INJECTION` High → `blocked`，不产出评估与报告（详见 `tests/test_prompt_injection.py`）。

## 7.2 参数发布审批流

- 状态机：`draft` →（两位不同 `param:approve` 主体批准）→ `effective`；`draft` → `reject` → `rejected`（终态）。
- 创建人自批 → `409 {"error": {"code": "SELF_APPROVAL_FORBIDDEN"}}` + 审计 `outcome=denied` + `SELF_APPROVAL_FORBIDDEN` 告警。
- 审计动作：`param.release.create`、`param.release.approve`、`param.release.reject`（失败记 `denied`）；Agent 工具 `param_publish` 同样经网关鉴权并审计 `tool.param_publish`。
- 参数生效需走 `scripts/refresh_lpr.py → run_dq_pipeline.py --strict` 产出新 `data_version`（定时任务 `.github/workflows/etl.yml` 每月自动开 PR）。

## 7.3 PostgreSQL 后端

- 设置 `VALUATION_DB_URL=postgresql://user:pass@host:5432/db` 即切到 PostgreSQL（需 `pip install -e "services/api[postgres]"`），未设置时默认 SQLite。
- 适配层 `services/api/app/pg.py` 负责：`?` → `%s`、`AUTOINCREMENT` → `BIGSERIAL`、`INSERT OR IGNORE` → `ON CONFLICT DO NOTHING`、INSERT 自动 `RETURNING id`、`BEGIN IMMEDIATE` → `BEGIN`、异常映射到 `sqlite3.OperationalError / IntegrityError`；业务层与 SQLite 完全一致。
- 集成验证：`VALUATION_TEST_PG_DSN=postgresql:///valuation_test pytest services/api/tests/test_pg_adapter.py`（CI `postgres` job 使用 PG 16 service）。



## 7.4 可观测性与多 worker（P1-5 / P1-7）

- **HTTP 响应头**：所有响应带 `X-Request-Id`、`X-Elapsed-Ms`；启用 OTel 且请求带 `traceparent`（或服务端生成 trace）时带 `X-Trace-Id`（32 位 trace-id）。
- **指标**：`GET /metrics` 输出 `valuation_http_*`、`valuation_agent_*`、`valuation_tool_calls_total`、`valuation_reflection_blocks_total`、`valuation_llm_fallbacks_total`、`valuation_authz_denied_total`、`valuation_rate_limit_degraded_total`、`valuation_outbox_pending`、`valuation_audit_chain_valid` 等；路由标签使用路由模板防高基数，`/metrics` 自身不计入。设置 `VALUATION_METRICS_TOKEN` 后抓取需要 Bearer 或 `X-Metrics-Token`。
- **OTel**：`VALUATION_OTEL_ENABLED=1` 启用；`VALUATION_OTEL_EXPORTER_OTLP_ENDPOINT`、`VALUATION_OTEL_SAMPLE_RATIO`、`VALUATION_OTEL_SERVICE_NAME` 可配。
- **多 worker 状态外置**：`VALUATION_REDIS_URL` 启用 Redis 滑动窗口限流（Lua ZSET，不可用时降级内存并计数 `valuation_rate_limit_degraded_total`）；`VALUATION_CHECKPOINT_BACKEND=postgres` + `VALUATION_CHECKPOINT_DSN` 使用 `PostgresSaver` 跨 worker 持久化 LangGraph 检查点（显式 PG 失败 fail-fast；自动推断失败降级 SQLite）。验收：`VALUATION_TEST_PG_DSN=postgresql:///valuation_test python scripts/verify_multiworker.py`。
- 告警阈值：`VALUATION_OUTBOX_BACKLOG_THRESHOLD`（默认 5）、`VALUATION_OUTBOX_MAX_AGE_S`（默认 3600）；`VALUATION_AUDIT_ANCHOR_HMAC_KEY`、`VALUATION_AUDIT_ARCHIVE_COPY_CMD` 用于审计归档锚定。
- 部署与 Runbook 见 [OBSERVABILITY.md](OBSERVABILITY.md)、[SECURITY.md](../SECURITY.md)。

## 7.5 对象存储与企业存储（P1-10）

- 默认 `VALUATION_OBJECT_STORE=local`（`VALUATION_OBJECT_STORE_DIR/reports/{id}.html` + `.sha256`）。
- `VALUATION_OBJECT_STORE=s3` 切换 S3 兼容适配器（`VALUATION_S3_BUCKET`、`VALUATION_S3_ENDPOINT_URL`、`VALUATION_S3_ACCESS_KEY_ID`、`VALUATION_S3_SECRET_ACCESS_KEY`、`VALUATION_S3_REGION` 默认 `us-east-1`、`VALUATION_S3_PREFIX` 默认 `reports/`、`VALUATION_S3_PATH_STYLE` 默认 `true`、`VALUATION_S3_TIMEOUT_S` 默认 5；依赖 `services/api[s3]`）。写失败仍走 outbox → 死信 → admin 重放；下载端点对已有记录在 `content` 为空时回退读取对象存储。
- 参数发布候选/报告写入 `var/param_candidates/{release_id}/`；审计归档脚本 `scripts/audit_archive_verify.py` 用法见 `docs/DATA_GOVERNANCE.md`。

## 7.6 健康检查与探针

```bash
curl -s http://127.0.0.1:8000/healthz
# {"status":"ok","service":"valuation-api","version":"1.0.0","engine_version":"cost-2026.1","data_version":"params-2026.07.2",
#  "observability":{"otel_enabled":false,"prometheus":true,"metrics_path":"/metrics"},
#  "limiter_backend":"memory","checkpointer_backend":"sqlite","auth_mode":"token","object_store":{"backend":"local",...}}
# 质量状态请查 GET /api/v1/meta（免登录不可见）
```
