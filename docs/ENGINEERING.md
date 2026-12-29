# 工程细节与验收档案（Engineering Reference）

> 本文件由原 README 的工程部分迁移而来，保留完整架构、验收指标、安全与边界说明。
> 产品视角请先看 [README](../README.md)、[PRODUCT_OVERVIEW.md](PRODUCT_OVERVIEW.md) 与 [CASE_STUDY.md](CASE_STUDY.md)。

---

# 科技成果评估平台（Tech Valuation Platform）

[![CI](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](../LICENSE)
[![version](https://img.shields.io/badge/version-1.0.0-informational.svg)](../CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg)](../pyproject.toml)
[![data_version](https://img.shields.io/badge/data_version-params--2026.07.2-informational.svg)](../data/clean/params_clean.json)
[![tests](https://img.shields.io/badge/tests-436%20passed%20%7C%205%20skipped-brightgreen.svg)](../tests)

把「一个能算的网页」改造成「**算得对、可追溯、可审计、可服务化、可被 Agent 安全调用、可多 worker 上线运行**」的评估平台。**v1.0.0 正式版**：在 v0.5.0 企业上线硬化（多 worker 状态外置、参数发布门禁闭环、可观测性、审计归档与死信重放、安全工程化、OIDC/SSO 与 S3 对象存储）基础上，完成仓库治理与软件安全基线（分支保护、必需检查、Squash-only、CODEOWNERS、CI 最小权限、Dependabot 安全更新与私有漏洞报告）。

> 起点是一个 WorkBuddy 分享版单文件 HTML（《科技成果评估_成本法自动测算工具 v1.7》，内嵌 45KB JS + 硬编码参数表）。本仓库是把它工程化的落地实现：确定性计算内核 + 数据治理闭环 + FastAPI 服务 + 权限矩阵与安全告警 + **LangGraph Agent 编排（Plan-and-Solve + ReAct）+ 反思硬门槛（L1 规则 + L2 交叉校验）+ 报告渲染与轻量前端** + 可验收的测试资产。

---

## 1. 能力总览

| 能力 | 位置 | 状态 |
|---|---|---|
| 确定性计算引擎（纯函数 / 零 IO / 全程 `Decimal`） | `packages/engine/` | ✅ 覆盖 3 类取得方式 × 3 类定价目的 × 7 类成果 |
| 数据治理闭环（ODS → 勘误 → DQ → Clean，带版本与血缘） | `scripts/`、`data/` | ✅ 质量状态 `passed`（9 条已复核豁免） |
| API 服务（FastAPI，29 个端点，SQLite / **PostgreSQL 16** 双后端 + 哈希链审计 + 幂等） | `services/api/` | ✅ |
| **Agent 编排**（LangGraph StateGraph：Plan-and-Solve → ReAct 工具调用 → 反思 → 报告） | `services/api/app/{orchestrator,planner,reflection,gateway,llm,doc_extract,reporting}.py` | ✅ 检查点续跑 + 熔断 + 工具鉴权/限流/超时 |
| **多 worker 状态外置**（Redis Lua 滑动窗口限流 + PostgreSQL `PostgresSaver` 检查点） | `services/api/app/{limiter,orchestrator}.py` | ✅ 双 worker SIGKILL 续跑 + 共享限流（P1-5） |
| **参数发布门禁闭环**（DQ 严格门禁 + 67 黄金用例重算对齐 + 差异报告 + 生效窗口/撤回） | `services/api/app/param_pipeline.py`、`scripts/param_release_check.py`、`etl.yml` | ✅ 双人复核后自动门禁（P1-6） |
| **可观测性**（Prometheus 指标 + OpenTelemetry span + Grafana 看板 + 告警规则 + Runbook） | `services/api/app/{metrics,otel}.py`、`deploy/`、`docs/OBSERVABILITY.md` | ✅ `/metrics`、`/healthz` 后端状态、traceparent 透传（P1-7） |
| **审计与补偿加固**（outbox 积压/超龄告警 + 死信重放 + 审计归档校验/外部锚） | `services/api/app/reporting.py`、`scripts/audit_archive_verify.py`、`audit-verify.yml` | ✅ 仅 admin 重放、租户校验、失败保留原因（P1-8） |
| **安全工程化**（pip-audit / CodeQL / gitleaks / Dependabot + 50 恶意×10 类红队语料） | `.github/workflows/security.yml`、`.github/dependabot.yml`、`tests/fixtures/redteam_docs.jsonl` | ✅ 注入命中行全量剥离、完整威胁模型见 `SECURITY.md`（P1-9） |
| **SSO 与企业存储**（OIDC/JWT：JWKS URL 或离线文件、hybrid 过渡；对象存储 local / S3·MinIO·OSS） | `services/api/app/{security,storage}.py` | ✅ 18 项认证测试 + S3 适配器/真实 S3 端点 CI 回归（P1-10） |
| **反思机制**（L1 规则 + L2 交叉校验，High 一票否决，≤2 次重试后阻断转人工） | `services/api/app/reflection.py` | ✅ AC-03 **30/30 命中（100%）**，误报 1.59% |
| **前端与报告**（静态 HTML/JS 由 FastAPI 托管 + Jinja2 报告渲染 + Playwright E2E） | `services/api/static/`、`services/api/app/reporting.py` | ✅ AC-06 **20/20 通过，E2E P95 155.8ms** |
| **Phase 2 遗留**（定时 ETL、参数发布双人审批、PostgreSQL、提示注入防护） | `.github/workflows/etl.yml`、`param_releases`、`app/pg.py`、`doc_extract.py` | ✅ |
| 权限矩阵（170 条矩阵规则，四维：角色/权限/资源归属/状态，默认拒绝；含 Agent/报告/工具/死信重放权限） | `services/api/app/policy.py` | ✅ 越权 100% 拒绝 + 审计 + 告警 |
| 黄金用例（AC-01） | `tests/golden/cases.json` | ✅ **67/67 对齐**（含中间量与步骤） |
| 性能验收（AC-05） | `scripts/perf_ac05.py` | ✅ 服务端 **P95 = 2.25ms**（阈值 300ms） |
| 故障注入与降级（AC-02） | `services/api/app/faults.py`、`services/api/app/errors.py`、`scripts/ac02_fault_injection.py` | ✅ **30 类 ×3 次 = 90 次全部按预期降级**（进程级 21 类 + 数据源/DQ 9 类） |
| 自动化测试 | `packages/engine/tests/`、`services/api/tests/`、`tests/` | ✅ **436 passed / 5 skipped**（441 项收集；PG 集成 4 项与真实 MinIO 1 项在 CI 专项 job 执行） |
| CI / 容器化 / 一键脚本 | `.github/workflows/ci.yml`、`Dockerfile`、`Makefile` | ✅ |

---

## 2. 快速开始

```bash
git clone https://github.com/devil-deng25/tech-valuation-platform.git
cd tech-valuation-platform
make setup     # 建 venv、装 engine + api + 测试/lint/可选能力依赖
make check     # ruff + 数据层重放（DQ 严格门禁）+ 全量 pytest
make api       # http://127.0.0.1:8000/docs
```

> 手动安装可选能力：`pip install -e "services/api[postgres,redis,observability,auth,s3]"`（默认安装仍以 SQLite + 本地存储 + 静态 Token 运行）。本地一键验收新增能力：
>
> ```bash
> .venv/bin/pytest -q tests/test_multiworker_state.py tests/test_param_release_pipeline.py tests/test_observability.py \
>   tests/test_audit_ops.py tests/test_oidc_auth.py tests/test_storage_s3.py tests/test_redteam_corpus.py
> VALUATION_TEST_PG_DSN=postgresql:///valuation_test .venv/bin/python scripts/verify_multiworker.py
> .venv/bin/python scripts/audit_archive_verify.py --self-test
> ```

调一次测算：

```bash
export VALUATION_TOKEN=dev-analyst-token  # 本地演示 Token
curl -s localhost:8000/api/v1/evaluations/calc \
  -H "Authorization: Bearer $VALUATION_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"某固态电池正极材料技术","achievement_type":"发明专利","acquisition_way":"自主研发",
       "transaction_purpose":"转让实施一次性定价","base_date":"2026-07","apply_date":"2024-05",
       "start_date":"2023-03","end_date":"2025-10","life_years":20,
       "rd_expense":"560","material_cost":"40","travel_cost":"20","other_cost":"20",
       "staff_total":"260","items_count":4,"implementation_times":4}' | jq '.detail.eval_value, .pricing'
# "1081.700642"   → 评估值 1081.70 万元
```

走一遍 Agent 全流程（规划 → 工具调用 → 反思 → 报告，浏览器打开 `http://127.0.0.1:8000/ui/` 也可操作）：

```bash
export VALUATION_TOKEN=dev-analyst-token  # 本地演示 Token
curl -s localhost:8000/api/v1/agent/runs \
  -H "Authorization: Bearer $VALUATION_TOKEN" -H 'Content-Type: application/json' \
  -d '{"input":{"name":"某固态电池正极材料技术","achievement_type":"发明专利","acquisition_way":"自主研发",
       "transaction_purpose":"转让实施一次性定价","base_date":"2026-07","apply_date":"2024-05",
       "start_date":"2023-03","end_date":"2025-10","life_years":20,
       "rd_expense":"560","material_cost":"40","travel_cost":"20","other_cost":"20",
       "staff_total":"260","items_count":4,"implementation_times":4}}' | jq '{run_id,status,report_id,run}'
```

容器部署（生产必须注入 Token，否则**按设计拒绝启动**）：

```bash
export VALUATION_TOKENS='{"s3cr3t-admin":{"user_id":"u-admin","tenant_id":"t-acme","role":"admin"}}'
docker compose up --build     # http://localhost:8000
# 可选 profile：--profile state（Redis）、--profile s3（MinIO）、--profile obs（Prometheus + Grafana）
docker compose --profile obs up -d --build   # http://localhost:3000 看板 / http://localhost:9090 告警
```

> 需要 `make`？Windows 可用 `docker compose` 或手动执行 `Makefile` 里的命令。详细接口见 [docs/API.md](API.md)。

---

## 3. 目录结构

```
valuation-platform/
├── packages/engine/                 # 可独立发布的计算内核（valuation-engine）
│   └── src/valuation_engine/
│       ├── constants.py             # ENGINE_VERSION、法定寿命、年费分段表
│       ├── errors.py                # 错误码 E1001/E1002/E2001/E2002/E2003
│       ├── months.py                # 月份归一、月差、Decimal HALF_UP
│       ├── models.py                # Pydantic 模型（extra=forbid、文本清洗）
│       ├── params.py                # ParamStore：精确月份查询，不猜值
│       ├── patent_fees.py           # 年费分段累进（表驱动）+ 专利规费
│       └── calculator.py            # 主流程：成本法 / 委外 + 定价 + steps + warnings
├── services/api/                    # FastAPI 服务（valuation-api）
│   ├── app/{main,security,policy,alerts,faults,errors,db,config,pg}.py
│   ├── app/{orchestrator,planner,gateway,reflection,llm,doc_extract,reporting}.py
│   ├── app/{limiter,metrics,otel,param_pipeline,storage}.py   # P1 企业上线硬化
│   └── static/                      # 轻量前端（HTML/JS，由 FastAPI 托管于 /ui/）
├── scripts/
│   ├── extract_legacy_data.py       # 旧 HTML → data/raw/legacy_params_v1.7.json
│   ├── refresh_lpr.py               # LPR 勘误 + 上游重试/快照校验/降级（权威快照，可离线复现）
│   ├── run_dq_pipeline.py           # DQ 六类规则 + 豁免 + --strict 发布门禁 → data/clean/
│   ├── check_data_reproducible.py   # 数据层可复现语义校验（忽略时间戳）
│   ├── generate_golden_cases.py     # 独立参考实现 → 67 组黄金用例
│   ├── ac02_fault_injection.py      # AC-02 进程级故障演练（21 类 ×3 次，含 SIGKILL / Agent 崩溃续跑）
│   ├── ac03_catalog.py              # AC-03 10 类注入错误 ×3 变体目录 + 补丁栈
│   ├── ac03_reflection.py           # AC-03 反思命中率演练（30 例 + 误报率检查）
│   ├── e2e_ac06.py                  # AC-06 Playwright 端到端（真实 uvicorn + Chromium）
│   ├── perf_ac05.py                 # AC-05 压测（自带 uvicorn 起停）
│   ├── verify_multiworker.py        # P1-5 多 worker 状态外置验收（Redis 限流 + PG 检查点 + SIGKILL 续跑）
│   ├── param_release_check.py       # P1-6 参数发布候选门禁 CLI
│   └── audit_archive_verify.py      # P1-8 审计归档清单校验（哈希链 + SHA-256 + HMAC 锚）
├── data/
│   ├── raw/                         # ODS：旧版原始参数 + LPR 权威快照 + 勘误后参数
│   ├── quality/dq_waivers.json      # 已复核豁免清单（每条带理由与审批人）
│   └── clean/                       # 引擎唯一消费层（params_clean.json + dq_issues.json）
├── tests/                           # 黄金用例 + DQ + 数据源韧性 + Agent 编排 + AC-03 + 提示注入
├── deploy/                          # Prometheus 规则 / Grafana 看板 / compose 观测栈
├── docs/                            # ARCHITECTURE / DATA_GOVERNANCE / API / OBSERVABILITY / AC02 / AC03 / AC06
├── var/                             # 验收留档：perf / ac02 / ac03 / ac06 / 多 worker 结果 JSON
├── .github/workflows/               # ci.yml（test/security 相关 job/etl/audit-verify）+ security.yml + audit-verify.yml
└── Dockerfile · docker-compose.yml · Makefile · LICENSE
```

---

## 4. 核心设计

### 4.1 计算内核：确定性优先

- **纯函数、零 IO**：不连数据库、不发网络请求，参数经 `ParamStore` 注入；可嵌入 API、批处理或 Agent 工具。
- **全程 `Decimal` + `ROUND_HALF_UP`**：`k/k1/k2` 4 位、`decay` 2 位、金额 6 位（万元），金额以字符串序列化，杜绝浮点误差。
- **两条口径与旧版一致**：
  - 委外研发：`合同价格 × k × (1+17.15%) × (1-衰减率)`；
  - 自主研发 / 共同研发：`账面成本 × k1² + 规费 × k2/10000` → LPR 资金成本（周期 ≤1 一次计息，>1 均匀）→ 合理利润 21.01% → 技术交易修正系数（转让/每次价格取 `convert`，许可取 `license`）→ `×(1-衰减率)`。
- **可追溯**：每次测算返回 `detail`（全部中间量）、`steps`（带公式的步骤序列）、`warnings`、`requires_confirmation`、`engine_version`、`data_version`。
- **显式失败，不静默兜底**：缺月/过期/越界一律给错误码或 high 级告警，绝不「找不到就取最近值」。

### 4.2 相对旧版 v1.7 的缺陷修复

| 旧版问题 | 本仓库处理 |
|---|---|
| `annualFees()` 年费分段公式倒置（发明 f=4 得 5100，应为 3900） | 表驱动分段累进，单测覆盖发明 f=3/4/5/6/7/8/9/12/15/20 与非发明 f=6/7/8/10 全部边界 |
| `calc()` 从不设 `ok`，历史记录/渲染分支失效 | 结果统一带 `ok`，并持久化为 `draft/confirmed` 评估记录 |
| `lookup()` 缺月静默取旧值；基准 2026-12 仍出数；LPR 缺失按 0 算；nuclear 缺失得 NaN | 精确月份查询 + `E2002/E2003`；`allow_stale` 显式开关（high 告警 + 人工确认） |
| `f_name`/`f_unit` 直接拼 `innerHTML`（XSS） | Pydantic 层去标签、去尖括号、限长 200 |
| 参数与公式硬编码、无版本 | `ENGINE_VERSION=cost-2026.1` + `data_version=params-2026.07.2` 写入结果与审计 |
| 年限可超法定上限；`period`/`usedYears` 无防护 | 按类型校验上限（发明 20 / 实用新型 10 / 外观 15）；超寿命封顶 `decay=1.00` + `ASSET_OVER_LIFE` |
| 内置 LPR 表 3 个月错值 | 用东财公开报价勘误（见 4.3），升 `data_version` 并留快照 |
| localStorage 仅存 100 条、JSONP 直连东财 | 服务端 SQLite / PostgreSQL 持久化 + 定时 ETL（每月抓取快照 → DQ 门禁 → PR）+ 参数发布双人审批流 |

### 4.3 数据治理：勘误可追溯，阈值经校准

```
data/raw/legacy_params_v1.7.json    ODS（sha256 锁定，永不改写）
   │ refresh_lpr.py  ← data/raw/eastmoney_lpr_snapshot.json（权威快照：抓取时间/URL/行数）
   ▼
data/raw/params_v1.8.json           含 corrections：[{month, old, new, source}]
   │ run_dq_pipeline.py（DQ-001~006 + dq_waivers.json）
   ▼
data/clean/params_clean.json        引擎唯一消费层：data_version + 血缘 + 质量摘要
data/clean/dq_issues.json           问题明细（含 waived 标记）
```

- **已完成勘误**：`lpr_5y` 的 2024-01 `0.035 → 0.042`、2024-02 `0.035 → 0.0395`、2024-09 `0.035 → 0.0385`（依据东方财富 `RPTA_WEB_RATE` 5Y LPR 报价，快照入库）。原表在这三个月低估资金成本，凡项目区间覆盖者评估值会上升。
- **阈值是校准出来的**：`nuclear` 环比阈值初设 30% 命中 41 条（18 个月）明显过噪，按实际历史分布调整为 50% 后命中 9 条（4 个月），与「市场指数天然波动」事实吻合。
- **豁免不是改绿灯**：9 条 medium 全部登记理由与审批人，`dq_issues.json` 同时保留含豁免与不含豁免两套统计。
- **门禁**：`run_dq_pipeline.py --strict` 在存在未豁免 high 级问题时返回非零，CI 直接拦截。

细节见 [docs/DATA_GOVERNANCE.md](DATA_GOVERNANCE.md)。

### 4.4 服务层：鉴权、审计、幂等

| 机制 | 说明 |
|---|---|
| 认证 | Bearer Token → `Principal(user_id, tenant_id, role)`；`VALUATION_ENV=prod` 下禁用演示 Token，缺失 `VALUATION_TOKENS` 即启动失败；P1-10 支持 `VALUATION_AUTH_MODE=token|oidc|hybrid`（OIDC/JWT 校验签名、`iss/aud/exp/sub`、算法白名单、角色与租户声明，JWKS URL 或离线文件） |
| 授权 | `policy.POLICY_MATRIX` 170 条矩阵规则（v0.3.0 为 42 条，v0.4.0 扩展 agent / report / tool / approve 权限，v0.5.0 新增 `dead_letter:replay`），四维匹配，**默认拒绝**；越权 → 403 + 审计 `outcome=denied` + `SECURITY_ALERT` |
| 隔离 | 跨租户 404（掩蔽存在性）；同租户非本人 analyst 403 |
| 审计 | `audit_log` 用 `prev_hash → entry_hash` SHA-256 链，`GET /api/v1/audit-logs` 直接返回链校验结果 |
| 幂等 | `Idempotency-Key` + 请求体规范化哈希；同键同体回放（`X-Idempotent-Replay`），同键异体 409 |
| 追踪 | `X-Request-Id` 贯穿日志、错误体与审计；HTTP 响应统一带 `X-Elapsed-Ms`；OTel 启用时带 `X-Trace-Id`（32 位 trace-id）并透传 `traceparent` |
| 可观测 | `GET /metrics`（Prometheus，可选 `VALUATION_METRICS_TOKEN`）、OTel span、`/healthz` 暴露 `limiter_backend / checkpointer_backend / auth_mode / object_store`；看板与 SLO 告警见 [docs/OBSERVABILITY.md](OBSERVABILITY.md) |
| 补偿与取证 | outbox 积压/超龄/死信系统级告警；死信仅 admin 可重放（`dead_letter:replay`，租户校验 + 审计 + 失败告警）；审计归档校验脚本支持 HMAC 锚与外部复制钩子 |
| 并发 | 路由为同步 `def`，由线程池调度；避免同步计算/DB 写入阻塞事件循环 |

端点、错误码、权限矩阵见 [docs/API.md](API.md)；分层与调用链见 [docs/ARCHITECTURE.md](ARCHITECTURE.md)。

### 4.5 故障注入与降级（AC-02）

故障注入是**可开关、不可带上线**的（`VALUATION_FAULTS` 仅 dev/staging/CI；`VALUATION_ENV=prod` 下设置即拒绝启动）。

```bash
make ac02     # 真实进程级演练：21 类 × 3 次，产出 var/ac02_result.json
make ac03     # 反思演练：10 类 ×3 变体 30 例 + 误报率检查，产出 var/ac03_result.json
make ac06     # Playwright E2E：20 次真实浏览器提交，产出 var/ac06_result.json
```

| 契约 | 实现 |
|---|---|
| 稳定错误码 + `Retry-After`，禁止 500、不泄漏堆栈/路径/SQL | `E3001` 存储不可用 503、`E3002` 超预算 504、`E4001` 审计不可写 503、`E4002` 幂等存储 503；`sqlite3.OperationalError` 与兜底异常统一翻译 |
| 写操作 fail-closed | 业务写入 + 审计**同事务**（`create_evaluation_atomic` / `confirm_evaluation_atomic`），审计不可写整体回滚 |
| 降级必须显式标记 | 幂等存储不可用 → `X-Idempotency-Degraded: true`；数据源不可用 → 产出 `data_source_degraded: true` + `data_source_events.jsonl` |
| 慢 ≠ 挂 | 同步路由交线程池；`calc_slow_ms` 只拖慢当次请求；告警通道挂起只在后台线程 |
| 超预算中止 | `VALUATION_CALC_BUDGET_MS`（默认 0=不限）：超出 → 504 `E3002` + 审计 `outcome=timeout`，不落业务记录 |
| 上游数据源韧性 | 3 次尝试、指数退避 + 抖动、429 遵守 `Retry-After`、非 JSON 视为瞬时故障；快照校验（空/缺月/缺字段/越界）拒绝覆盖；失败降级沿用既有快照 |
| DQ 发布门禁 | `--strict` 下存在未豁免 high 问题 → 只落 `dq_issues.json`，**不覆盖** `params_clean.json`，退出码 1 |
| 启动 fail-fast | 参数文件损坏 → 进程直接退出；prod 下注入开关 → 直接退出 |
| LLM 降级 | 外部 LLM 超时 / 5xx / 非法 JSON → 模板规划回退（`plan_version=2`）+ `LLM_FALLBACK` 告警，run 继续成功；全局熔断器 5 次失败/60s → open 120s |
| OCR 失败 | `ocr_fail` → `RF-L1-009-OCR` High / escalate_human 阻断，不产出评估与报告 |
| 报告渲染超时 | `report_slow_ms` + `VALUATION_TOOL_TIMEOUT_MS` → `RF-GATE-TIMEOUT` 阻断出报告，但已完成的评估记录保留（`ev_id` 不丢） |
| 对象存储失败 | 报告落库后写对象存储失败 → 写 outbox（`report_upload`）→ 下次渲染/启动期 `drain_outbox` 补偿；超 3 次进 dead-letter（`GET /api/v1/outbox`、`/api/v1/dead-letters`） |
| Agent 进程崩溃 | `agent_crash_step:3` 真 `os._exit(9)` → 重启后由 SQLite 检查点恢复，`POST /agent/runs/{id}/resume` 续跑成功，不重复计算、不重复落评估 |

演练结果（`var/ac02_result.json`）：**进程级 21 类 × 3 次 = 63 次全部 PASS**（含 `SIGKILL` 重启恢复、Agent 第 3 步硬杀断点续跑、LLM 三种降级、OCR 失败、报告渲染超时、对象存储 outbox 补偿）、**数据源/DQ 9 类 × 3 次全部 PASS**。逐类清单、断言与「规划 12 类 vs 本仓库 30 类」的逐项对照见 [docs/AC02_FAULT_INJECTION.md](AC02_FAULT_INJECTION.md)。

### 4.6 Agent 编排：Plan-and-Solve + ReAct（LangGraph）

```
POST /api/v1/agent/runs
   │
   ▼
┌──────────── LangGraph StateGraph（SQLite checkpointer，可断点续跑） ───────────┐
│  planner ──► executor ──► critic/reflect ──► report ──► END                  │
│    │            │               │                                             │
│  规则/LLM      ReAct 循环        L1 规则 + L2 交叉校验                          │
│  出计划        Thought→Action     High 一票否决；可重试 ≤2 次                    │
│               →Observation      仍失败 → blocked + escalate_human               │
└───────────────────────────────────────────────────────────────────────────────┘
```

- **Plan-and-Solve**：先产出结构化计划（步骤 + 工具 + 参数），再逐步执行；任一步失败或反思不通过可回到规划；LLM 不可用自动回退到确定性模板计划（`plan_version=2`），保证无外部依赖也能跑通。
- **ReAct**：每一步由 `executor` 以「思考（thought）→ 行动（tool）→ 观察（observation）」循环推进，全部步骤落库（`run_steps`），`GET /agent/runs/{id}` 可逐步回放。
- **工具网关**（`gateway.py`）：所有工具调用统一经过「鉴权（actor 角色 × 工具权限）→ 限流（滑动窗口，默认 120/60s）→ 幂等/幂等键 → 超时（长工具受 `VALUATION_TOOL_TIMEOUT_MS` 约束）→ 审计（`tool-calls` 端点）」。
- **工具清单**：`input_validate`、`param_query`、`doc_extract`（含提示注入防护）、`eval_create`、`report_render`、`param_publish`。
- **检查点续跑**：`langgraph-checkpoint-sqlite` 持久化每一步状态；进程被 `SIGKILL` 后 `POST /agent/runs/{id}/resume` 从未完成步骤继续，已成功的工具调用不会重复执行。
- **可观测**：每步记录 `phase_ms`、工具耗时、`thought`；`GET /agent/runs/{id}` 返回 `summary + detail.{steps,reflections,plan_snapshots,report}`。

### 4.7 反思机制：L1 规则 + L2 交叉校验（AC-03）

| 层 | 规则示例 | 说明 |
|---|---|---|
| **L1 规则（硬门槛）** | `RF-L1-002-STAFF/BOOK/REPLACE/PROFIT`、`RF-L1-004-MAGNITUDE/RATIO`、`RF-L1-005-MISSING`、`RF-L1-007-FEE`、`RF-L1-008-DATE/LIFE/SHARE/INPUT/NAN`、`RF-L1-009-CONFIDENCE/OCR/VOUCHER/INJECTION`、`RF-L1-010-STALE` | 确定性校验：量级、比例、缺失、费率、日期/寿命、份额、置信度、凭证/OCR、参数时效 |
| **L2 交叉校验** | `RF-L2-001-CROSS` | 输入/抽取/测算三方之间的交叉一致性（如费用明细求和与总额、账面成本与明细、评估值区间） |
| **闸门** | `RF-GATE-RATE`、`RF-GATE-TIMEOUT` | 限流/超时等运行时闸门，命中同样阻断并留痕 |
| **动作** | `block`（1 次即可）/ `retry`（≤2 次）/ `escalate_human` | 仅 `severity=low/info` 可放行；**任一 High 即不可出具报告** |

- 阻断时：`report_id=null`、`report_download_url=null`、不落评估记录；`reflection_log` 记录 `rule_id / severity / action / issue / resolved=false`，并可经 `GET /api/v1/agent/runs/{id}` 的 `detail.reflections` 查证。
- **AC-03 实测**：10 类注入错误 × 3 变体 = **30/30 命中（100%）**；67 组正常黄金用例误报 **1/63 = 1.59%**（G60 `STAFF_COST_MISMATCH`，属已知口径假设告警，上限 5%）。详情见 [docs/AC03_REFLECTION.md](AC03_REFLECTION.md)。

### 4.8 前端与报告渲染（AC-06）

- **前端**：`services/api/static/`（原生 HTML/JS，无构建步骤），由 FastAPI 直接托管于 `/ui/`；表单 → 提交 Agent run → 实时展示步骤表/反思结果/评估值与定价 → 下载报告；阻断态显示规则号并隐藏下载链接。
- **报告**：Jinja2 服务端渲染自包含 HTML（内联样式，无外部资源），落 `reports` 表 + 对象存储摘要（`X-Report-Sha256`、`X-Report-Status`）；对象存储失败时由 outbox 补偿。
- **E2E 实测**（`scripts/e2e_ac06.py`，真实 uvicorn 子进程 + Playwright Chromium，20 轮纯表单+报告渲染路径）：**20/20 通过**，E2E **P50 106.6ms / P95 155.8ms / max 303.7ms**（阈值 60s，纯表单内控目标 10s）；浏览器侧 UI P50 67.2ms / P95 101.9ms；阻断路径（基准月 2026-12）正确返回 `blocked` + `RF-L1-010-STALE` 且隐藏下载。详见 [docs/AC06_E2E.md](AC06_E2E.md)。

---

## 5. 验收指标（AC-01 ~ AC-06）

| 编号 | 门槛 | 状态 | 证据 |
|---|---|---|---|
| AC-01 | 黄金用例 100% 对齐（评估值 + 定价 + 全部中间步骤） | ✅ **达成** | 67 组（`tests/golden/cases.json`），覆盖 7 类成果 × 3 类取得方式 × 3 类定价目的 × 8 个基准月 × 年费分段 4–13 年 × 规费附加 × 超寿命 × 过期参数；参考实现与引擎**互为独立**（不复用引擎代码） |
| AC-02 | 故障注入 100% 按预期降级（≥10 类 ×3 次） | ✅ **达成** | **30 类 × 3 次 = 90 次全部按预期降级**：进程级 21 类（`scripts/ac02_fault_injection.py`，含 Agent 层 LLM 超时/5xx/非法 JSON 模板回退、OCR 失败、报告渲染超时、对象存储 outbox 补偿、Agent 第 3 步 `os._exit(9)` 断点续跑、`SIGKILL` 重启、10 次重复提交幂等、审计 fail-closed、DB 写锁/IO、超预算 504、告警挂起）+ 数据源/DQ 9 类（超时重试退避抖动、5xx、429 `Retry-After`、非 JSON、缺月/schema 拒绝覆盖、降级沿用旧快照、DQ `--strict` 拦截发布）；逐类证据 `var/ac02_result.json` 与 [docs/AC02_FAULT_INJECTION.md](AC02_FAULT_INJECTION.md) |
| AC-03 | 反思拦截 10 类注入错误 100% 命中 | ✅ **达成** | 10 类 × 3 变体 = **30/30 命中（100%）**，全部 High + `blocked` + `reflection_log` 留痕 + 无评估/报告；误报 **1/63 = 1.59%**（≤5%）；证据 `var/ac03_result.json`、[docs/AC03_REFLECTION.md](AC03_REFLECTION.md) |
| AC-04 | 越权 100% 拒绝并告警（矩阵 ≥30 条） | ✅ **达成** | 170 条声明式矩阵规则（角色 × 权限 × 资源 × 归属 × 状态，默认拒绝）+ 越权审计 + 告警落库/日志/Webhook；用例覆盖 4 角色 × 10 权限 + 跨租户 + 状态维度；工具网关层另有逐工具鉴权 + 参数发布自批 409 + `SELF_APPROVAL_FORBIDDEN` 告警 |
| AC-05 | 单次计算 P95 < 300ms、P99 < 600ms、错误率 0% | ✅ **达成** | 50 并发 × 500 次：500/500 `200`，错误率 0%，服务端 **P50 1.06 / P95 2.25 / P99 2.60 / max 11.0 ms**（口径：处理器入口→响应体就绪，含计算+落库+序列化）；留档 `var/perf_ac05_result.json` |
| AC-06 | 端到端 < 60s P95 | ✅ **达成** | 真实浏览器 → FastAPI → LangGraph → 渲染报告 → 下载：**20/20 通过，E2E P50 106.6 / P95 155.8 / max 303.7 ms**（阈值 60s，纯表单目标 10s）；报告 `X-Report-Sha256` 校验通过；阻断路径正确；证据 `var/ac06_result.json`、[docs/AC06_E2E.md](AC06_E2E.md) |

> 计时口径已固定：`calc_ms` 只含引擎计算，`elapsed_ms` 才是 AC-05 的服务端口径。旧版曾误把 0.14ms 的纯计算当端到端指标，已纠正。同次客户端往返 P95 484ms 受压测客户端自身开销影响，仅作参考。

---

## 6. 版本与约定

- `ENGINE_VERSION`：**公式/费率口径**，`cost-2026.1`
- `data_version`：**参数快照**，`params-2026.07.2`（2026-07 为参数最新月；`price_index` 151 期、`lpr_5y` 151 期、`nuclear` 150 期）
- 每个结果、每条评估记录、每条审计都绑定这两个版本，历史测算可完整重放。
- 参数更新必须走 `refresh_lpr → run_dq_pipeline → generate_golden_cases → pytest → perf` 五步，禁止直改 `data/clean/`。

---

## 7. 路线图

| 阶段 | 内容 | 交付 |
|---|---|---|
| Phase 0-1（已完成） | 确定性内核、数据流水线、API 底座、黄金用例、压测、权限矩阵 + 告警 | AC-01 / AC-04 / AC-05 |
| Phase 1+（已完成） | 故障注入与降级：进程级 21 类 + 数据源/DQ 9 类，×3 次 | AC-02 |
| Phase 2（已完成） | 定时 ETL（`.github/workflows/etl.yml` + `make etl`）、参数发布双人审批流、PostgreSQL 16 适配（`VALUATION_DB_URL`）、提示注入防护（10 类） | Phase 2 遗留 |
| Phase 3（已完成） | Agent 编排（LangGraph：Plan-and-Solve + ReAct）、工具网关（鉴权/限流/幂等/超时/审计）、反思 L1+L2（L3 LLM 复核为可选增强） | AC-03 |
| Phase 4（已完成） | 轻量静态前端（FastAPI 托管 `/ui/`）+ Jinja2 报告渲染 + 对象存储/outbox + Playwright E2E | AC-06 |
| Phase 5 / P1（已完成，v0.5.0） | 多 worker 状态外置（Redis 限流 + PostgreSQL 检查点）、参数发布门禁闭环、Prometheus/OTel/Grafana 可观测性、审计归档与死信重放、安全工程化（依赖/静态/密钥扫描 + 红队语料）、OIDC/SSO 与 S3 对象存储 | 企业上线硬化 |
| Phase 6 / v1.0.0（已完成，正式版） | 仓库治理与软件安全基线：main 分支保护 + 14 项必需检查 + 线性历史 + Squash-only、CODEOWNERS、CI 工作流最小权限、Dependabot 安全更新、私有漏洞报告、Secret scanning + Push protection | v1.0.0 GA |
| 后续可选 | LLM 语义反思 L3（语义复核）、PDF 报告导出、文档 OCR 抽取适配器（已留接口 `doc_extract`）、数据契约增量、WORM/可信时间戳外部存证 | — |

---

## 8. 已知限制（诚实声明）

1. **反思为 L1 规则 + L2 交叉校验（硬门槛），L3 LLM 复核为可选增强未启用**：确定性、可回归、无误判漂移，但语义级「看似合理实则荒谬」的注入依赖规则覆盖；新增规则须同步 `scripts/ac03_catalog.py` 与回归测试。
2. **文档抽取默认走启发式适配器**（不依赖外部 OCR/LLM）；配置 `VALUATION_LLM_*` 后可接外部模型，但任何抽取结果都必须过反思 High 门槛，抽取不确认时置信度 0.6 并保留原文。
3. **外部 LLM 仅用于规划与抽取，不参与数值计算**：计算永远由确定性内核完成；LLM 故障自动模板回退，不影响出数口径。
4. **两个模型假设沿用旧版口径**（为保持 100% 回归对齐，已作为 medium 告警显式提示）：① 「申请项数」同时作权利要求附加费与优先权费；② 软件著作权/自主开发的新技术/其他 沿用非发明专利费率表。业务确认后可拆字段并升模型版本。
5. **2019-08 之前的 LPR 为旧版简化的统一基准利率口径**（4.85%），已标注 `benchmark_note`，未按历史分段还原。
6. **演示 Token、SQLite 与本地目录存储仅适用于本地/CI**：生产必须设置 `VALUATION_ENV=prod` 并注入 `VALUATION_TOKENS` 或接入 OIDC；设置 `VALUATION_DB_URL` / `VALUATION_CHECKPOINT_BACKEND=postgres` 走 PostgreSQL；设置 `VALUATION_OBJECT_STORE=s3` 使用 S3/OSS/MinIO；多 worker 配置 `VALUATION_REDIS_URL`；开启 TLS、`/metrics` 鉴权与审计归档外部锚，详见 [SECURITY.md](../SECURITY.md)。
7. **参数表来源**：原始参数表从公开分享版单文件 HTML 抽取，仅用于工程演示与算法回归；原始 HTML 未随仓库分发，其版权归原作者。**本仓库不构成任何资产评估或投资建议**（见 [LICENSE](../LICENSE) 末尾提示）。

---

## 9. 参与贡献

见 [CONTRIBUTING.md](../CONTRIBUTING.md)（硬性约束、口径变更流程、提交规范）与 [SECURITY.md](../SECURITY.md)（部署安全边界与漏洞报告）。变更记录见 [CHANGELOG.md](../CHANGELOG.md)。

## 10. 许可

[MIT](../LICENSE) © 2026 devil-deng25
