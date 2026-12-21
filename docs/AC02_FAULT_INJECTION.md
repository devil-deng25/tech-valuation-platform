# AC-02 故障注入演练报告（Fault Injection Drill）

> 验收口径（规划文档 11.2.1）：**故障注入 100% 按预期降级** —— 故障场景清单 ≥ 10 类，每类重复 3 次，实际行为与预期完全一致：正确重试 / 熔断 / 降级 / 报错、无脏数据、状态合法、告警与审计齐全。
>
> 结论（v0.4.0）：**本仓库 30 类故障场景 × 3 次 = 90 次执行，100% 按预期降级**（进程级 21 类 63 次 + 数据源/DQ 9 类 27 次）。规划清单 12 类全部落地对应证据（v0.3.0 时「暂不适用」的 LLM / OCR / 对象存储 / 报告渲染 / Agent 检查点 5 类已在 v0.4.0 补齐为 F15–F21）。

## 1. 怎么复现

```bash
make ac02                                  # 进程级演练：21 类 × 3 次，产出 var/ac02_result.json（约 12–15 分钟，21×3 次独立进程）
.venv/bin/python -m pytest services/api/tests/test_fault_injection.py tests/test_data_source_resilience.py
```

- 进程级演练脚本：`scripts/ac02_fault_injection.py`（真实拉起 uvicorn 子进程 + 独立进程组回收，含 `SIGKILL`）
- 进程内回归：`services/api/tests/test_fault_injection.py`（12 类 API 故障 × 3）、`tests/test_data_source_resilience.py`（9 类数据源/DQ × 3）
- 结果留档：`var/ac02_result.json`（逐类逐次的观测值、耗时、恢复耗时）

## 2. 降级契约（断言点固定，可回归）

| # | 契约 | 说明 |
|---|---|---|
| 1 | **稳定错误码 + 合理状态码** | `E1001/E1002 → 422`；`E2001/E2002/E2003 → 409`；`E3001`（存储不可用）、`E4001`（审计不可写）、`E4002`（幂等存储不可用）→ 503；`E3002`（计算超预算）→ 504；全部带 `Retry-After`，**禁止 500** |
| 2 | **不泄漏内部细节** | 降级响应体不得出现 `Traceback`、`sqlite3.`、文件路径、SQL 语句 |
| 3 | **写操作 fail-closed** | 业务写入与审计写入**同事务**（`create_evaluation_atomic` / `confirm_evaluation_atomic`）：审计不可写则整体回滚，绝不允许「有记录、无审计」 |
| 4 | **允许继续的降级必须显式标记** | 幂等存储不可用 → 业务继续但回 `X-Idempotency-Degraded: true`；数据源不可用 → 产出标记 `data_source_degraded: true` + `data_source_events.jsonl` 事件 |
| 5 | **慢 ≠ 挂** | 注入延迟只影响当次请求，不阻塞其他请求（同步路由交线程池），不残留 |
| 6 | **启动期配置错误 fail-fast** | 参数文件损坏 → 进程直接退出（不带病上线）；`VALUATION_ENV=prod` 下设置 `VALUATION_FAULTS` → 启动即抛错 |

## 3. 进程级演练：21 类 × 3 次（`scripts/ac02_fault_injection.py`）

| ID | 注入方式 | 预期降级（断言） | 结果 |
|---|---|---|---|
| F01 | `params_io` 参数层读失败 | `GET /params/...` → **409 `E2001`**，非 500、无空值、不泄漏 | ✅ ×3 |
| F02 | 参数缺失月份（自然故障，2010-01） | **409 `E2003`**，`details.dataset` 指明数据集 | ✅ ×3 |
| F03 | 参数过期（基准 2026-12 > 参数最新 2026-07） | **409 `E2002`**，`details.latest=2026-07`，不静默取旧值 | ✅ ×3 |
| F04 | 过期 + `allow_stale=true` | **200** + `DATA_STALE/high` 告警 + `requires_confirmation=true` | ✅ ×3 |
| F05 | `db_locked`（SQLite 写锁） | `POST /evaluations` → **503 `E3001`** + `Retry-After: 1`；随后读接口恢复 200 且 **0 条记录**（无半条） | ✅ ×3 |
| F06 | `db_io`（磁盘 IO 错误） | `GET /evaluations` → **503 `E3001`**，不泄漏 SQLite 原文 | ✅ ×3 |
| F07 | `audit_fail`（审计链不可写） | `POST /evaluations` → **503 `E4001`** fail-closed；业务回滚（0 条记录）、审计链仍 `valid=true` | ✅ ×3 |
| F08 | `idem_fail`（幂等键写入失败） | **201** 业务成功 + `X-Idempotency-Degraded: true` | ✅ ×3 |
| F09 | `calc_slow_ms:800`（单次延迟） | 当次 **200** 且 `calc_ms ≥ 800`（如实上报）；下一次请求 < 800ms（不残留） | ✅ ×3 |
| F10 | `calc_slow_ms:900` + `VALUATION_CALC_BUDGET_MS=300` | **504 `E3002`** + `Retry-After: 1` + 审计 `outcome=timeout` + **0 条业务记录** | ✅ ×3 |
| F11 | `alert_hang`（告警 Webhook 挂起） | 跨租户访问仍 **404** 且响应 < 1000ms（后台线程被挂起不阻塞业务）；`CROSS_TENANT_ACCESS` 告警已落库 | ✅ ×3 |
| F12 | 同一提交重复 10 次（同一 `Idempotency-Key`） | **仅 1 条记录**，9 次 `X-Idempotent-Replay: true` 回放同一 `id`，审计链有效 | ✅ ×3 |
| F13 | 参数文件损坏（截断 JSON） | 进程启动即退出（**fail-fast**），不带病上线 | ✅ ×3 |
| F14 | `SIGKILL` 进程被杀 | 重启后记录数不变、审计链 `valid=true`、幂等键仍可回放同一 `id`；观测恢复耗时见 `var/ac02_result.json` 的 `recovery_ms` | ✅ ×3 |
| F15 | `llm_timeout`（外部 LLM 超时） | 不阻断：模板规划回退 `plan_version=2`，run 成功且评估值=黄金值 `1093.672188`；`LLM_FALLBACK` 告警（reason `TimeoutError`）；无泄漏 | ✅ ×3 |
| F16 | `llm_5xx`（外部 LLM 返回 5xx） | 同上，告警 reason 含 `5xx`；evaluation/report 正常产出且计数为 1 | ✅ ×3 |
| F17 | `llm_bad_json`（外部 LLM 返回非法 JSON） | 同上，告警 reason `bad_json->bad_json`；不抛 500 | ✅ ×3 |
| F18 | `ocr_fail`（文档抽取/OCR 失败） | `doc_text` 路径 → **blocked**；反思 `RF-L1-009-OCR` High / `escalate_human`；**无** eval、**无** report | ✅ ×3 |
| F19 | `report_slow_ms:1500:9` + `VALUATION_TOOL_TIMEOUT_MS=400`（报告渲染持续超时） | **blocked** `RF-GATE-TIMEOUT` High；无 report；已完成的 **`ev_id` 保留**（evaluations total=1，不回滚评估） | ✅ ×3 |
| F20 | `object_store_fail::1`（对象存储写失败） | 首轮：报告可下载 + `outbox` pending=1 + 对象文件不存在；第二轮触发 `drain_outbox` 补偿 → outbox `done` + 对象文件落盘且 sha256 匹配；analyst 访问 outbox 403 | ✅ ×3 |
| F21 | `agent_crash_step:3`（Agent 第 3 步真 `os._exit(9)`） | 重启后 `GET /agent/runs` 存在唯一 `running` run；`detail.steps` 成功工具=`["input_validate","param_query"]`；`POST /resume` → `succeeded`、步骤补齐 7 步、evaluations total=1（不重复写）、报告可下载 | ✅ ×3 |

> 观测留档（`var/ac02_result.json`）：`ac02_pass=true`、`classes_passed=21`、`classes_failed=0`、`executions=63`（逐类逐次观测值、耗时、`recovery_ms` 见文件）。
> - 每次 trial 的 `duration_ms` 是「拉起一次独立 uvicorn 子进程 → 执行场景 → 回收」的整段耗时（约 10–20s，服务启动占绝大部分），用于演练隔离，**不代表请求延迟**；请求级延迟见各场景 `observed`。
> - F14 `recovery_ms`（`SIGKILL` → `/healthz` 恢复）三次为 **1340.2 / 829.8 / 827.2 ms**（首次含解释器冷启动）。

## 4. 数据源与 DQ 门禁：9 类 × 3 次（`tests/test_data_source_resilience.py`）

| ID | 故障 | 预期降级（断言） | 结果 |
|---|---|---|---|
| D1 | 上游超时（连续 2 次 `TimeoutError`） | 重试：第 3 次成功；退避 `0.5×2^(n-1)` 叠加 0.5–1.0 抖动；记录 sleep 序列 | ✅ ×3 |
| D2 | 上游 5xx（502/503/500） | 尝试 3 次后抛 `FetchError(attempts=3)`，由上层降级 | ✅ ×3 |
| D3 | 上游 429 + `Retry-After: 2` | 遵守 `Retry-After`（上限 `MAX_DELAY_S=8`），第 2 次成功 | ✅ ×3 |
| D4 | 上游其它 4xx（404） | **不重试**，立即 `FetchError(attempts=1)` | ✅ ×3 |
| D5 | 上游返回非 JSON（502 HTML） | 视为瞬时故障重试，第 3 次成功 | ✅ ×3 |
| D6 | 上游空数据 / 缺月 / 缺 `lpr_5y` 字段 / 数值越界 | `validate_snapshot` 抛 `SnapshotRejected`，**拒绝覆盖**快照 | ✅ ×3 |
| D7 | `--fetch` 重试耗尽 | 返回码 0（降级继续）；既有快照**字节不变**；产出 `data_source_degraded=true`；写 `data_source_events.jsonl` | ✅ ×3 |
| D8 | DQ：上游缺月（删 `2023.06`） | `DQ-001` high → `--strict` 返回 1，`publish_blocked=true`，**不覆盖** `params_clean.json` | ✅ ×3 |
| D9 | DQ：非数值（`lpr_5y 2022.03 = "N/A"`） | `DQ-006` high → `--strict` 返回 1，**不覆盖**生效参数 | ✅ ×3 |

## 5. 与规划清单（11.2.1 的 12 类）的逐项对照

| 规划 # | 规划场景 | 本仓库状态 | 对应证据 |
|---|---|---|---|
| 1 | 东财 LPR/CPI 接口超时 → 重试 → 降级为最近生效参数版本 + `DATA_STALE` + 告警 | ✅ 已实现 | D1/D2/D7（数据源重试耗尽 → 沿用既有快照、不覆盖、标记降级）；F03/F04（服务侧过期参数的拒绝 / `allow_stale` + `DATA_STALE/high`） |
| 2 | 东财 5xx / 429 → 5xx 重试后降级；429 遵守 `Retry-After` | ✅ 已实现 | D2 / D3 / D4 |
| 3 | 东财返回缺月 / schema 破坏 → DQ 隔离，不发布生效版本，沿用旧版本 + 告警 | ✅ 已实现 | D6（快照校验拒绝）/ D8 / D9（`--strict` 拦截发布，`publish_blocked=true`） |
| 4 | LLM 超时 / 5xx → 重试 → 模板计划 + 规则版 Critic | ✅ 已实现（v0.4.0） | F15（超时）/ F16（5xx）：模板规划回退 + `LLM_FALLBACK` 告警 + L1/L2 规则 Critic 照常把关 |
| 5 | LLM 返回非法 JSON → 修复重试 → 回退默认模板 | ✅ 已实现（v0.4.0） | F17（`bad_json->bad_json` → 模板回退，run 成功） |
| 6 | OCR / 文档解析失败 → 标记文件失败、提示人工录入 | ✅ 已实现（v0.4.0） | F18（`RF-L1-009-OCR` High / escalate_human → blocked，无评估无报告）+ `tests/test_prompt_injection.py` |
| 7 | 对象存储上传失败 → outbox 补偿 | ✅ 已实现（v0.4.0） | F20（首轮 pending → 次轮 drain 补偿 → done；`GET /api/v1/outbox` / `dead-letters`；analyst 403） |
| 8 | PostgreSQL 短暂不可用 → 快速失败/重试、无脏数据、恢复后自动正常 | ✅ 已实现（SQLite 主路径 + v0.4.0 PG 适配层） | F05/F06（503 `E3001` + `Retry-After`、无半条记录、随后恢复 200）；F07（审计不可写 fail-closed）；F14（重启后数据/审计/幂等完整）；`services/api/tests/test_pg_adapter.py`（PG 16 集成） |
| 9 | 报告渲染超时 → 标记 `REPORT_FAILED`，不回滚评估结果 | ✅ 已实现（v0.4.0） | F19（`RF-GATE-TIMEOUT` blocked、无 report、`ev_id` 保留、evaluations total=1） |
| 10 | 进程在 Agent 第 3 步被杀 → 按检查点续跑，不重复写 | ✅ 已实现（v0.4.0） | F21（`agent_crash_step:3` 真 `os._exit(9)` → 重启识别 running run → `/resume` 续跑 succeeded、7 步完整、评估仅 1 条）+ F14（进程级 `SIGKILL`） |
| 11 | 同一提交重复点击 10 次 → 仅 1 条结果 | ✅ 已实现 | F12（10 次请求 → 1 条记录、9 次回放） |
| 12 | 外部调用被限流（429）→ 遵守 `Retry-After` 重试，超限后降级并提示可重试 | ✅ 数据源侧已实现 | D3（`Retry-After` 优先于指数退避，上限 8s） |

> 说明：v0.3.0（Phase 0-1）时 #4/#5/#6/#7/#9 因对应层尚未建设标注为「暂不适用」；v0.4.0 补齐 Agent 编排、文档抽取、对象存储、报告渲染后，这 5 类均以真实故障注入验证通过（F15–F21），未伪造任何结果。

## 6. 实现说明

### 6.1 故障控制器（`services/api/app/faults.py`）

- 进程级单例，语法 `kind[:value][:count]`，多条用 `;` 分隔：
  - `count` 缺省 `always`；正整数表示「只消耗 N 次」（如 `calc_slow_ms:800:1`）；
  - 支持（16 种）：`params_io`、`db_locked`、`db_io`、`audit_fail`、`idem_fail`、`alert_hang`、`calc_slow_ms`、`tool_slow_ms`、`report_fail`、`report_slow_ms`、`ocr_fail`、`llm_timeout`、`llm_5xx`、`llm_bad_json`、`agent_crash_step`、`object_store_fail`。
  - 注意一次性故障写 `kind::1`（`count=1`）；写成 `kind:1` 表示 `value=1` 且次数无限。
- 入口：环境变量 `VALUATION_FAULTS`（仅 dev/staging/CI）或 `create_app(fault_spec=...)`；测试可用 `faults.configure(...)`。
- **生产熔断**：`VALUATION_ENV=prod` 下设置 `VALUATION_FAULTS` → `RuntimeError`，进程拒绝启动。`/healthz` 仅在启用注入时回显 `faults` 字段。
- 初始化顺序：`create_app()` 先清空控制器 → `db.init_db()` → `drain_outbox()`（补偿上次未完成的对象存储上传）→ **最后**配置注入，保证启动期不被注入打断，也不消耗一次性故障配额（否则 F05/F06 的 `db_locked::1` / `db_io::1` 会被启动期补偿吃掉）。

### 6.2 关键改动点

| 文件 | 改动 |
|---|---|
| `services/api/app/errors.py` | `ServiceUnavailable` 体系：`DbUnavailable(E3001/503)`、`AuditUnavailable(E4001/503)`、`IdempotencyUnavailable(E4002)`、`CalcTimeout(E3002/504)`，统一 `Retry-After: 1` |
| `services/api/app/db.py` | `_append_audit_in_tx` + `create_evaluation_atomic` + `confirm_evaluation_atomic`：业务写入与审计同事务（fail-closed）；`connect/append_audit/save_idempotency` 注入钩子 |
| `services/api/app/main.py` | `ServiceUnavailable` / `sqlite3.OperationalError` / 兜底 `Exception` 三个异常处理器（不透出底层报文）；计算预算 `VALUATION_CALC_BUDGET_MS`（超出 → 504 + 审计 `outcome=timeout`）；幂等写入降级标记 |
| `services/api/app/alerts.py` | `alert_hang`：告警通道挂起只发生在后台线程，不阻塞业务响应 |
| `services/api/app/config.py` | `calc_budget_ms()`（`VALUATION_CALC_BUDGET_MS`，≤0 不限制） |
| `scripts/refresh_lpr.py` | `fetch_json`：3 次尝试、指数退避 + 抖动、429 遵守 `Retry-After`、非 JSON 视为瞬时故障；`validate_snapshot`：空/缺月/缺字段/越界拒绝；失败降级沿用既有快照并写事件 |
| `scripts/run_dq_pipeline.py` | `--strict` 下存在未豁免 high 级问题时**不覆盖** `params_clean.json`（`publish_blocked=true` + 退出码 1） |

### 6.3 错误码新增

| code | HTTP | 含义 | 调用方处置 |
|---|---|---|---|
| `E3001` | 503 | 存储层暂不可用（写锁/IO 错误） | 按 `Retry-After` 重试；幂等键可安全重放 |
| `E3002` | 504 | 计算超出耗时预算（`details.calc_ms` / `details.budget_ms`） | 重试或缩小输入范围 |
| `E4001` | 503 | 审计不可写，写操作已 fail-closed | 稍后重试；不得绕过审计 |
| `E4002` | 503 | 幂等存储不可用（业务侧转为 `X-Idempotency-Degraded: true`） | 调用方自行去重 |