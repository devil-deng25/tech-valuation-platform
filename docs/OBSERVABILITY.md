# 可观测性（P1-7）：OpenTelemetry + Prometheus + Grafana + SLO 告警

> 目标：任何一次请求 / Agent 运行 / 工具调用都能沿 `request_id` 与 `trace_id` 追溯到链路与指标；
> 满足验收指标 **单次计算 P95 < 300ms**、**端到端 < 60s**、**outbox 积压 / 死信 / 审计链异常可告警**。
> 所有埋点均可降级：未安装 `prometheus-client` 或未开启 OTel 时业务不受影响。

## 1. 快速启用

```bash
# 依赖（services/api 的 observability extra）
.venv/bin/pip install -e "services/api[observability]"

# 生产环境变量
export VALUATION_OTEL_ENABLED=1
export VALUATION_OTEL_SERVICE_NAME=valuation-api
export VALUATION_OTEL_SAMPLE_RATIO=1.0
# 可选：OTLP/HTTP 上报（需额外安装 opentelemetry-exporter-otlp-proto-http；未安装时仅保留 trace 上下文与 trace_id）
export VALUATION_OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318/v1/traces

# 可选：保护 /metrics（默认不鉴权，建议仅内网暴露或配置 Token）
export VALUATION_METRICS_TOKEN=change-me
```

验证：

```bash
curl -s http://127.0.0.1:8000/healthz | python -m json.tool
# 关注 observability / limiter_backend / checkpointer_backend
curl -s http://127.0.0.1:8000/metrics | grep -E '^valuation_' | head
# 开启 OTel 后，任意响应头带 X-Trace-Id（32 位 hex），并与请求头 traceparent 的 trace-id 一致
curl -si -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' http://127.0.0.1:8000/healthz | grep -i x-trace-id
```

`/healthz` 新增字段：

```json
{
  "status": "ok",
  "version": "0.5.0",
  "observability": {"otel_enabled": true, "prometheus": true, "metrics_path": "/metrics"},
  "limiter_backend": "redis",
  "checkpointer_backend": "postgres"
}
```

## 2. Prometheus 指标口径

| 指标 | 类型 | 标签 | 含义 / 用途 |
|---|---|---|---|
| `valuation_http_requests_total` | Counter | `method, path, status` | HTTP 请求数；`path` 使用路由模板（如 `/api/v1/evaluations/{ev_id}`、`/ui`、`/__unmatched__`）控制基数 |
| `valuation_http_request_duration_seconds` | Histogram | `method, path` | HTTP 延迟；SLO 单次计算 P95 < 300ms |
| `valuation_agent_runs_total` | Counter | `status` | Agent 终态计数（succeeded / blocked / rejected / failed / waiting_human） |
| `valuation_agent_run_duration_seconds` | Histogram | `status` | Agent 端到端耗时；SLO < 60s |
| `valuation_agent_phase_duration_seconds` | Histogram | `phase` | planner / executor / tools / critic / report 等阶段耗时 |
| `valuation_tool_calls_total` | Counter | `tool, status, error_code` | 工具调用结果（含拒绝 / 限流 / 超时 / 失败错误码） |
| `valuation_tool_latency_seconds` | Histogram | `tool` | 工具调用耗时（`ToolGateway` 统一封装） |
| `valuation_reflection_blocks_total` | Counter | `layer` | 反思 High 级发现阻断次数（L1 / L2，按命中规则层） |
| `valuation_llm_fallbacks_total` | Counter | `reason` | LLM 回退模板次数（`LLM_FALLBACK` / `PLAN_FALLBACK`） |
| `valuation_rate_limit_degraded_total` | Counter | `reason` | 限流后端降级次数（`connect_failed` / `redis_error`） |
| `valuation_authz_denied_total` | Counter | `action` | 越权 / 拒绝访问次数（权限依赖 + 工具网关） |
| `valuation_param_release_gate_total` | Counter | `result` | 参数发布候选门禁（pass / fail） |
| `valuation_outbox_pending` | Gauge | — | outbox 待补偿任务数（/metrics 抓取时与 drain 后刷新） |
| `valuation_outbox_dead` | Gauge | — | outbox 已转死信任务数 |
| `valuation_dead_letters` | Gauge | — | `dead_letter` 表记录数 |
| `valuation_audit_chain_valid` | Gauge | — | 审计哈希链校验结果（1 有效 / 0 无效；/metrics 抓取时实时校验） |

> 说明：`/metrics` 本身不计入 HTTP 指标，避免抓取噪声；`/healthz`、未知路径分别聚合到 `/healthz`、`/__unmatched__`。

## 3. 链路追踪（OpenTelemetry）

- **根 span**：HTTP 中间件创建 `HTTP <METHOD> <path>`（`SpanKind.SERVER`），从请求头自动提取 W3C `traceparent`，支持上游网关/前端透传；
  属性：`http.method`、`http.target`、`http.route`、`http.status_code`、`valuation.request_id`、`valuation.trace_id`，路径含 `run_id` 时写 `valuation.run_id`。
- **子 span**：
  - Agent 运行：`start_run` 把 `valuation.run_id`、`valuation.agent.intent`、`valuation.tenant_id` 写入当前 span（与 HTTP 请求同一 trace）；
  - 工具调用：`ToolGateway.call` 创建 `tool.<tool_name>`，属性含 `valuation.tool`、`valuation.run_id`、`valuation.tenant_id`、`valuation.role`、结果状态与错误码；
- **响应头**：`X-Trace-Id`（启用且采样时为 32 位 hex trace-id）、`X-Request-Id`、`X-Elapsed-Ms`。日志/审计/告警中可用 `trace_id == X-Trace-Id` 关联。
- **降级**：`VALUATION_OTEL_ENABLED` 未开启、缺少 SDK、exporter 不可用、span 创建失败都不会影响业务；业务异常会记录到 span 后原样抛出。

## 4. SLO 与告警规则

规则文件：[`deploy/prometheus/alerts.yml`](../deploy/prometheus/alerts.yml)（`promtool check rules deploy/prometheus/alerts.yml` 校验）。

| SLO / 风险 | 指标条件 | 阈值 / 持续时间 | 级别 | 关联验收 |
|---|---|---|---|---|
| 单次计算延迟 | `valuation_http_request_duration_seconds` 按 `path` 求 P95 | > 300ms / 5m | warning | AC-02：单次计算 P95 < 300ms |
| 端到端 Agent 延迟 | `valuation_agent_run_duration_seconds` P95 | > 60s / 10m | warning | 端到端 < 60s |
| 可用性 | `valuation_http_requests_total{status=~"5.."}` 比例 | > 1% / 5m | critical | 错误预算 |
| 服务存活 | `up{job="valuation-api"} == 0` | 1m | critical | — |
| 工具错误率 | `valuation_tool_calls_total{status!="succeeded"}` 比例 | > 5% / 5m | warning | AC-02 降级 / 容错 |
| LLM 回退率 | `valuation_llm_fallbacks_total` / `valuation_agent_runs_total` | > 30% / 15m | warning | 回退模板可用性 |
| 反思阻断激增 | `increase(valuation_reflection_blocks_total[1h])` | > 10 / 10m | warning | AC-03：10 类注入 100% 命中 |
| 限流降级 | `increase(valuation_rate_limit_degraded_total[10m])` | > 0 / 5m | warning | P1-5 Redis 降级内存 |
| 越权拒绝激增 | `increase(valuation_authz_denied_total[5m])` | > 20 / 5m | high | AC-04：越权 100% 拒绝并告警 |
| outbox 积压 | `valuation_outbox_pending` | > 5 / 10m（与 `VALUATION_OUTBOX_BACKLOG_THRESHOLD` 默认一致） | warning | AC-02 F20 / P1-8 |
| 新死信 | `increase(valuation_dead_letters[10m])` | > 0 / 1m | critical | P1-8 死信重放 |
| 审计链无效 | `valuation_audit_chain_valid == 0` | 1m | critical | AC-04 / P1-8 归档校验 |
| 参数发布门禁失败 | `increase(valuation_param_release_gate_total{result="fail"}[1h])` | > 0 / 5m | warning | P1-6 参数发布闭环 |

### Prometheus 抓取配置示例

```yaml
scrape_configs:
  - job_name: valuation-api
    metrics_path: /metrics
    scrape_interval: 15s
    bearer_token: change-me            # 仅当设置 VALUATION_METRICS_TOKEN 时
    static_configs:
      - targets: ["valuation-api:8000"]
rule_files:
  - /etc/prometheus/alerts.yml
```

## 5. Grafana 看板

导入 [`deploy/grafana/valuation-platform-dashboard.json`](../deploy/grafana/valuation-platform-dashboard.json)（Grafana 9+，数据源选择 Prometheus，uid 变量 `DS_PROMETHEUS`）。面板：

1. 服务存活实例数 / HTTP P95（阈值 300ms）/ Agent P95（阈值 60s）/ 审计链状态（VALID/INVALID）
2. HTTP 请求速率（按 path/status）与 5xx 比例
3. Agent 运行终态（5m 增量，按 status）
4. 工具 / Agent 阶段 P95 耗时
5. 质量与安全信号：反思阻断（layer）、LLM 回退（reason）、限流降级（reason）、越权拒绝（action）
6. outbox pending / dead / dead_letters 与工具调用结果分布

### 本地一键观测栈（可选）

```bash
# 仅启动平台
docker compose up -d api
# 追加 Prometheus + Grafana（仅示例；生产请持久化数据卷并使用环境变量注入 Token）
docker run -d --name valuation-prom --network host \
  -v "$PWD/deploy/prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro" \
  prom/prometheus:v2.54.1 --config.file=/etc/prometheus/prometheus.yml
docker run -d --name valuation-grafana --network host grafana/grafana:11.2.0
```

## 6. Runbook（告警处置）

### Runbook：服务不可达
1. `curl -s http://<host>:8000/healthz` 检查进程/容器与反向代理；
2. `docker logs` 或 systemd journal 查看启动异常（参数文件、DB 连接、checkpointer 初始化）；
3. 多 worker 场景确认 PG / Redis 可用（`VALUATION_DB_URL`、`VALUATION_REDIS_URL`、`VALUATION_CHECKPOINT_BACKEND`）。

### Runbook：HTTP P95 升高
1. 看板「工具 / Agent 阶段耗时 P95」定位 `valuation_calc` / `param_query` / 报告渲染；
2. 检查 DB 慢查询与 Redis 限流是否降级（`valuation_rate_limit_degraded_total`）；
3. 确认是否冷启动 / 压测流量脉冲；持续超阈值时扩容 worker 或排查下游。

### Runbook：5xx 比例升高
1. 在 `/metrics` 查 `valuation_http_requests_total{status=~"5.."}` 的 path 维度；
2. 检索结构化日志中的 `request_id` 与错误码；SQLite/PG 存储错误、对象存储不可用、未捕获异常分别处理；
3. 对象存储故障时确认 outbox 已入队（`valuation_outbox_pending`），恢复后自动补偿或走死信重放。

### Runbook：Agent P95 升高
1. 看 `valuation_agent_phase_duration_seconds` 哪个 phase 变慢（planner 等 LLM 超时 / tools 外部调用 / report 渲染）；
2. 检查 `valuation_llm_fallbacks_total` 是否升高、LLM 熔断是否打开；
3. 检查 checkpointer（SQLite 单写锁 vs PostgreSQL）与工具超时配置（`VALUATION_AGENT_TOOL_TIMEOUT_MS`）。

### Runbook：工具错误率升高
1. 按 `tool`、`error_code` 分组定位：`E4103` 越权（检查策略/角色）、`E2001` 参数异常（参数版本/月份）、超时/限流（扩容或调阈值）；
2. 结合 `GET /api/v1/tool-calls` 与审计日志确认是否集中来自某个租户或注入样本。

### Runbook：LLM 回退率升高
1. 查 `valuation_llm_fallbacks_total` 的 reason 分布（bad_json / bad_plan / timeout / circuit_open）；
2. 检查上游 LLM 服务健康与 `VALUATION_LLM_URL`；模板回退保证业务仍成功，但需关注计划质量；
3. 若出现非预期回退，核对 `llm` 日志与计划快照 `plan_snapshots.source=template`。

### Runbook：反思阻断升高
1. 按 layer 查看阻断分布，检索 `reflection_log` 的规则号与租户；
2. 确认是批量异常输入、参数错误还是上游注入攻击；保留审计证据并按安全事件流程处理；
3. 属正常拦截时记录基线说明，避免误调告警阈值。

### Runbook：限流降级
1. 检查 Redis 连通性（`VALUATION_REDIS_URL`、`redis-cli ping`）；
2. 降级期间各 worker 独立计数，总放行量 = 单 worker 限额 × worker 数；恢复后自动切回 Redis 滑动窗口；
3. 不允许长期运行在降级状态：修复 Redis 或调整部署为单 worker。

### Runbook：越权拒绝激增
1. 按 `action` 拆分 `valuation_authz_denied_total`，查 `AUTHZ_DENIED` 告警中的 `actor_id/tenant_id/request_id`；
2. 区分客户端配置错误（Token 角色不符）与恶意探测；必要时封禁 Token / 源 IP 并升级安全事件。

### Runbook：outbox 积压
1. `GET /api/v1/outbox?status=pending` 查看 `last_error` 与 `attempts`；同时看 `OUTBOX_BACKLOG` 告警 detail；
2. 修复对象存储后，重启 API 或等待定时 `drain_outbox` 自动重放 pending；
3. 超 `max_attempts` 的任务会转 `dead_letter` 并触发 `OUTBOX_DEAD_LETTER` 告警，进入死信流程。

### Runbook：死信重放
1. 确认下游对象存储已恢复；
2. `GET /api/v1/dead-letters` 查看死信 payload（`report_id` / `sha256`）；
3. 由 admin 调用 `POST /api/v1/dead-letters/{id}/replay`；成功返回 `status=replayed`，同步 outbox 为 done 并写审计 `dead_letter.replay`；
4. 失败返回 502 且保留死信，`last_replay_error` 记录原因并触发 `DEAD_LETTER_REPLAY_FAILED` 告警；重复重放返回 409。

### Runbook：审计链无效
1. 立即执行 `python scripts/audit_archive_verify.py --db "<DSN>" --require-nonempty --out var/audit_archive/verify_report.json`，读取 `chain.broken_id`；
2. 保护数据库与归档目录现场，禁止继续写入；
3. 按安全事件流程核查 `broken_id` 前后审计记录、DB 访问日志与备份；恢复后重新校验并用 HMAC/外部锚（WORM）留档。

### Runbook：参数发布门禁失败
1. 查看 `PARAM_RELEASE_GATE_FAILED` 告警与 `var/param_candidates/<release_id>/release_report.json`；
2. `dq.passed=false`：处理 high 级数据质量问题（或走豁免流程）；`golden.passed=false`：逐条复核 `changed_vs_baseline`；
3. 失败候选状态为 `gate_failed`，不会生效；修正后重新提交审批。

## 7. 自动化验证

```bash
# 观测性单测（/metrics 暴露、HTTP/Agent/工具/反思/回退指标、OTel X-Trace-Id、Token 保护）
.venv/bin/pytest -q tests/test_observability.py
# 多 worker 状态外置验收（Redis 限流 + PG checkpointer + 崩溃续跑）
VALUATION_TEST_PG_DSN=postgresql:///valuation_test .venv/bin/python scripts/verify_multiworker.py
# 告警规则语法
promtool check rules deploy/prometheus/alerts.yml
```