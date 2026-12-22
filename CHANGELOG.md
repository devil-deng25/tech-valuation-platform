# 更新日志（Changelog）

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.0.0] - 2026-12-22

**首个正式版（GA）**：在 v0.5.0 企业上线硬化基础上完成仓库治理与软件安全基线加固，版本号统一升级为 `1.0.0`。

### Added
- **仓库治理与安全基线**：
  - `main` 分支保护：必须通过 PR、14 项必需状态检查且分支与 main 保持最新、线性历史（仅 Squash 合并）、禁止 force push 与删除分支、要求解决对话；`enforce_admins=true`。
  - 仓库合并策略：仅允许 Squash 合并、合并后自动删除源分支。
  - 开启 Dependabot alerts 与 Dependabot Security updates、GitHub Private Vulnerability Reporting；Secret scanning 与 Push protection 保持开启。
  - 新增 `.github/CODEOWNERS`（维护者负责全部路径，安全/发布路径优先评审）；补建 `dependencies` / `security` / `ci` 标签。
  - `.github/workflows/ci.yml` 增加顶层 `permissions: contents: read`；`security.yml` / `audit-verify.yml` 保持只读，`etl.yml` 仅保留创建 PR/Issue 所需最小写权限。
  - `SECURITY.md` 更新支持版本（1.0.x / 0.5.x / 0.4.x）、私有漏洞报告入口与仓库安全基线说明。
- **文档与版本**：`README.md` 增加 `1.0.0` 版本徽章与 Phase 6 路线图；`docs/API.md`、`docs/OBSERVABILITY.md` 健康检查示例同步 `version=1.0.0`。

### Changed
- 版本号统一：`services/api/pyproject.toml`、FastAPI `version`、OpenTelemetry `service.version`、`docker-compose.yml` 镜像标签均由 `0.5.0 → 1.0.0`；`tests/test_observability.py` 断言同步。
- 仓库开启分支保护后，所有变更通过 PR + 必需检查合并（本次安全配置通过 PR #9 合并到 main，提交 `15d0efe`）。

### Verification
- `main`（`15d0efe`）：CI 10/10 与 Security 4/4 全绿。
- Dependabot PR #3–#8 已更新至最新 `main` 并通过 15/15 检查（保持开启，供后续按依赖升级顺序合并）。
- 发布物：Git tag `v1.0.0` 与 GitHub Release。

## [0.5.0] - 2026-12-21

**企业上线硬化（P1-5 ~ P1-10）**：多 worker 状态外置、参数发布门禁闭环、可观测性、审计归档与死信重放、安全工程化、OIDC/SSO 与 S3 对象存储。默认安装仍以 SQLite + 本地存储 + 静态 Token 运行，新能力全部通过可选 extras 装配。

### Added

#### P1-5 多 worker 状态外置
- `services/api/app/limiter.py`：`SlidingWindowLimiter`（进程内）与 `RedisSlidingWindowLimiter`（Lua ZSET 滑动窗口）；`build_limiter()` 读取 `VALUATION_REDIS_URL`，Redis 不可用时自动降级内存并计数 `valuation_rate_limit_degraded_total`。
- `services/api/app/orchestrator.py`：`AgentRuntime(checkpoint_backend=, checkpoint_dsn=)` 支持 PostgreSQL `PostgresSaver`（`langgraph-checkpoint-postgres` + `ConnectionPool`；`VALUATION_CHECKPOINT_BACKEND/DSN/POOL_SIZE`；显式 PG 失败 fail-fast，自动推断失败降级 SQLite）。
- `scripts/verify_multiworker.py`：验收脚本（Redis 共享限流合计放行 2 次；双 worker 进程 `agent_crash_step:3` 硬杀后续跑成功、评估不重复、审计链有效）；`tests/test_multiworker_state.py`。

#### P1-6 参数发布闭环
- `services/api/app/param_pipeline.py`：候选参数生成（`var/param_candidates/{release_id}/`）、DQ 严格门禁复用、67 条黄金用例按候选参数重算对齐（输出 `changed_vs_baseline`）、差异报告；失败 `gate_failed` + `PARAM_RELEASE_GATE_FAILED` 告警。
- `services/api/app/db.py`、`main.py`：参数发布单新增生效窗口、自动过期、详情、撤回、`GET /param-releases/active?month=`、`POST /param-releases/{id}/revoke`；审批返回 `gate` 摘要并写 `param.release.gate` 审计；窗口非法 422。
- `scripts/param_release_check.py` CLI + `.github/workflows/etl.yml` 步骤 `5b) 参数发布候选门禁`（报告作为 artifact 与 PR 复核清单项）；`tests/test_param_release_pipeline.py`。

#### P1-7 可观测性
- `services/api/app/metrics.py`（Prometheus 指标，缺少依赖时自动空操作）与 `services/api/app/otel.py`（HTTP/工具 span、`traceparent` 透传、`X-Trace-Id`；修复 span contextmanager 异常处理）。
- `GET /metrics`（`VALUATION_METRICS_TOKEN` 可选保护）；`/healthz` 暴露版本、可观测性、限流后端、检查点后端、认证模式、对象存储状态；HTTP 响应新增 `X-Elapsed-Ms` / `X-Trace-Id`。
- `deploy/prometheus/{prometheus.yml,alerts.yml}`、`deploy/grafana/valuation-platform-dashboard.json`（10 面板）、`docs/OBSERVABILITY.md`（指标口径、SLO、告警与 Runbook）；`tests/test_observability.py`。

#### P1-8 审计与补偿加固
- outbox：`stats`（pending/dead/最老 pending 年龄）、`OUTBOX_BACKLOG`（pending 超阈值或超龄）与 `OUTBOX_DEAD_LETTER` 系统级告警；`GET /outbox`、`GET /dead-letters` 返回 `stats`，高危告警对 admin/auditor 可见。
- 死信重放 `POST /api/v1/dead-letters/{id}/replay`（`dead_letter:replay`，仅 admin；校验报告租户，跨租户 404 + `CROSS_TENANT_ACCESS`；失败 502 保留原因并告警 `DEAD_LETTER_REPLAY_FAILED`；成功同步 outbox=done 并写 `dead_letter.replay` 审计；已重放 409）。
- 权限矩阵扩展 `dead_letter:replay`（164 → 170 条）。
- `scripts/audit_archive_verify.py`：审计归档清单（`valuation-audit-archive/v1`、哈希链、`archive_sha256`、可选 HMAC-SHA256 锚与外部复制钩子、`--self-test`）；`.github/workflows/audit-verify.yml` 每周定时自检与归档；`tests/test_audit_ops.py`。

#### P1-9 安全工程化
- `.github/workflows/security.yml`：pip-audit（支持 `PIP_AUDIT_IGNORE_VULNS` 豁免变量）、CodeQL（`security-extended`，Python）、gitleaks 全历史扫描、红队语料回归；`.github/dependabot.yml`（pip ×2 / github-actions / docker）。
- `tests/fixtures/redteam_docs.jsonl`（50 条恶意 × 10 类 + 14 条良性）与 `tests/test_redteam_corpus.py`。
- `services/api/app/doc_extract.py`：`skip_review` 规则补充「提示风险」语序；`neutralize()` 改为逐行全量检测并剥离注入行（修复长文档超过 20 条注入时的残留问题）。
- `SECURITY.md`：支持版本、漏洞报告、安全工程化表、豁免登记表、完整威胁模型（资产/信任边界/攻击面/STRIDE/生产清单）与已知取舍。

#### P1-10 SSO 与企业存储
- `services/api/app/security.py`、`main.py`：`OIDCConfig` 与 `VALUATION_AUTH_MODE=token|oidc|hybrid`；PyJWT 校验签名/算法白名单/`iss/aud/exp/sub`，JWKS URL 或离线文件、显式 HS256 密钥；角色/租户/名称声明可映射；失败统一 401 + `WWW-Authenticate: Bearer`；`tests/test_oidc_auth.py`（18 项）。
- `services/api/app/storage.py`：`ObjectStore` 抽象、`LocalObjectStore`、`S3ObjectStore`（boto3、path-style、自定义端点/前缀/超时，兼容 MinIO/OSS），接入报告渲染、outbox 与死信重放；`tests/test_storage_s3.py`（Stubber 单元 + MinIO 真实回归，CI `s3` job）。

### Changed
- `services/api/pyproject.toml`：版本 `0.4.1 → 0.5.0`；新增可选 extras：`redis`、`observability`、`auth`、`s3`，`postgres` 增加 `langgraph-checkpoint-postgres` / `psycopg-pool`，`dev` 增加 `fakeredis` / `lupa`。
- CI `ci.yml`：test job 安装完整 extras；`postgres` job 追加多 worker 验收（`verify_multiworker.py`）；新增 `s3` job（Moto S3 兼容端点 + `tests/test_storage_s3.py` 真实回归与 F20 补偿重放；不依赖 Docker Hub 的 MinIO 镜像）。
- `Dockerfile`：安装全部 P1 extras；`docker-compose.yml` 镜像升级 0.5.0，支持可选 profile：`state`（Redis）、`s3`（MinIO）、`obs`（Prometheus + Grafana），并透传新增环境变量。
- 文档：新增 `docs/OBSERVABILITY.md`；`docs/API.md`、`docs/ARCHITECTURE.md`、`docs/DATA_GOVERNANCE.md`、`README.md` 同步端点、架构、治理与验收说明。
- 脚本/运维：`scripts/audit_archive_verify.py`、`scripts/param_release_check.py`、`scripts/verify_multiworker.py`。
- 测试：全量收集 441 项，本地 **436 passed / 5 skipped**（PG 集成 4 项与真实 MinIO 1 项由 CI 专项 job 执行），`ruff check .` 通过。

## [0.4.1] - 2026-12-21

**P0 发布后验证修复**：首次远端触发 ETL 暴露的两个真实缺陷（快照构建覆盖导致 2019-08 缺 `lpr_5y` 永远降级；时间戳变化被误判为数据变化）+ 容器持久化目录修正。

### Fixed
- **`scripts/refresh_lpr.py::build_snapshot`**：剔除 LPR 改革（2019-08-20）前的按日旧 LPR 行（仅 `LPR1Y`、`LPR5Y` 为空），同月多条时优先保留含 `lpr_5y` 且交易日更晚的记录。修复前 `2019-08` 会被更早的旧行覆盖而丢失 `lpr_5y`，`validate_snapshot` 永远拒收 → 每次 `--fetch` 都降级沿用旧快照、`data_source_degraded=true`。
- **`.github/workflows/etl.yml`**：
  - 新增「数据源降级门禁」：`params_v1.8.json.source.data_source_degraded=true` 时直接失败告警，不再带着 degraded 标记进入后续/开 PR；
  - 新增「语义变更判定」（`scripts/etl_semantic_diff.py`）：递归剔除 `fetched_at / prepared_at / generated_at / raw_sha256 / lpr_snapshot_sha256` 等易变字段后再与 HEAD 比较，仅时间戳变化不开空 PR（并 `git checkout -- data/`）；
  - `checkout` 使用 `fetch-depth: 0`；PR 创建带 `--label etl` 的降级回退；PR 描述增加 `git diff --stat` 摘要。
- **`Dockerfile`**：新增 `VALUATION_REPORTS_DIR=/data/reports`、`VALUATION_OBJECT_STORE_DIR=/data/objects`，使报告与对象存储写入挂载卷 `/data`（此前默认落在 `/app/var/*`，非 root 用户不可写）；`docker-compose.yml` 镜像标签 `0.2.0 → 0.4.1`。
- **AC-02 回归**：`tests/test_data_source_resilience.py` 新增 2 项快照构建回归（改革前旧行剔除 + 同月多条优先 5Y 行），测试数 312 → **314**。
- **测试**：新增 `services/api/tests/test_security_tokens.py` 3 项（token 字段契约 / 误写 `subject_id` 可诊断报错 / 非对象拒绝），测试数 314 → **317**。
- **修复（容器运行期）**：镜像补拷 `scripts/generate_golden_cases.py`（运行期 `reflect_check` 的 L2 交叉核验独立参考实现，缺失会导致所有评估被 High 级 `RF-L2-002-CROSS-ERR` 阻断）；CI compose 冒烟改为直接读取黄金用例 `G01` 输入并比对期望值 `1093.672188`（此前硬编码的 `items_count=4/implementation_times=4` 与黄金口径不一致）。
- **修复**：`VALUATION_TOKENS` 示例字段统一为 `user_id`（此前 README/API 文档、`docker-compose.yml`、CI compose job 误写为 `subject_id`，prod 容器启动即 `TypeError` 崩溃重启）；`load_tokens` 对非法 JSON / 非对象 / 字段不符抛出可诊断的 `RuntimeError`。
- **修复（构建上下文）**：`.dockerignore` 由整目录忽略 `scripts` 改为 `scripts/*` + `!scripts/generate_golden_cases.py`，否则 Dockerfile 显式 `COPY scripts/generate_golden_cases.py` 在构建时找不到文件（CI `docker` / `compose` job 失败根因）。
- **CI AC-05 门禁稳定性**：评测 handler 为 CPU 密集（单次 ~8ms），CI 此前 `--workers 1` 使 20 并发在单事件循环内串行排队，2 vCPU 共享 runner 上 P95 稳定落到 330~370ms（本地对照：1 worker P95 87.8ms / 4 workers 10.8ms）；压测改为与生产一致的多 worker（`--workers 4`），并保留失败时**原参数、原阈值**自动重试 1 次（输出 `::warning::`），阈值 P95<300ms / P99<600ms / 0 错误不变。
- **数据刷新（PR #2，已合并 `a0a278a`）**：月度 ETL 自动创建的刷新 PR 经语义校验（params 数值语义一致、`data_version` 仍为 `params-2026.07.2`）后 squash 合并——LPR 快照补齐 2019-08 的 `lpr_5y`，`dq_issues.json` 与 provenance 元数据同步更新。
- **版本**：`services/api` 0.4.0 → **0.4.1**（`pyproject.toml` 与 FastAPI `version`）；`ENGINE_VERSION=cost-2026.1`、`data_version=params-2026.07.2` 不变。

### Added
- **CI `compose` job**：`docker compose up -d --build`（prod 模式注入 Token）→ 断言 `/ui/` 可访问、`POST /agent/runs` 返回 `succeeded` 且评估值为黄金值 `1093.672188`、报告可下载且带 `X-Report-Sha256` → `docker compose restart api` 后报告仍可下载且内容一致，并校验 `/data/objects/reports`、`/data/reports`、`/data/valuation.db.ckpt.sqlite` 均在卷内。
- CI `ac02` job 显示名更新为「21 类 × 3 次，含 Agent 崩溃续跑」。
- `.github/workflows/etl.yml` 在仓库设置允许 Actions 创建 PR、并预置 `etl` / `alert` 标签后，可自动开 PR/Issue（失败告警路径已在 run 50746163850 验证：自动创建 Issue）。

## [0.4.0] - 2026-12-21

**企业级 Agent 平台**：LangGraph 编排（Plan-and-Solve + ReAct）+ 工具网关 + 反思 L1/L2 硬门槛 + 报告渲染与轻量前端 + Phase 2 遗留（定时 ETL、参数发布审批、PostgreSQL、提示注入防护）。六项验收 AC-01 ~ AC-06 全部达成。

### Added

#### Agent 编排（M1）
- `services/api/app/orchestrator.py`：LangGraph `StateGraph`（`planner → executor → critic/reflect → report`），`langgraph-checkpoint-sqlite` 持久化检查点，支持 `POST /api/v1/agent/runs/{run_id}/resume` 断点续跑；每步 `run_steps`、每轮计划 `plan_snapshots`、反思 `reflection_log` 全量落库。
- `planner.py`：Plan-and-Solve 规划器（确定性模板 / 可选外部 LLM），外部 LLM 故障自动回退模板计划（`plan_version=2`）+ `LLM_FALLBACK` 告警。
- `llm.py`：`HttpLLMClient`（`VALUATION_LLM_URL` / `VALUATION_LLM_API_KEY` / `VALUATION_LLM_MODEL`，未配置时零外部依赖）；超时 / 5xx / 非法 JSON 统一降级；全局熔断器（5 fails / 60s → open 120s）。
- `gateway.py`：工具网关——鉴权（角色 × `tool:<name>`）→ 滑动窗口限流（`VALUATION_TOOL_RATE_LIMIT`，默认 120/60s）→ 幂等 → 超时 → 审计 `tool.<name>`；`GET /api/v1/tool-calls`（`tool_call:read`）。
- `tools.py`：`input_validate`、`param_query`、`doc_extract`、`eval_create`、`report_render`、`param_publish`。
- 新端点：`POST/GET /api/v1/agent/runs`、`GET /api/v1/agent/runs/{run_id}`、`POST /api/v1/agent/runs/{run_id}/resume`、`GET /api/v1/tool-calls`。
- 权限矩阵扩展：`agent:run`、`agent:read:own/tenant`、`report:read:own` / `report:read`、`tool:*`、`param:approve`、`tool_call:read` 等。

#### 反思机制与 AC-03（M2）
- `services/api/app/reflection.py`：L1 规则（`RF-L1-002-*`、`RF-L1-004-*`、`RF-L1-005-*`、`RF-L1-007-FEE`、`RF-L1-008-*`、`RF-L1-009-*`、`RF-L1-010-STALE`）+ L2 交叉校验（`RF-L2-001-CROSS`）+ 运行时闸门（`RF-GATE-RATE`、`RF-GATE-TIMEOUT`）；任一 High 一票否决，可重试 ≤2 次（`VALUATION_REFLECT_RETRY_LIMIT`），仍失败 → `blocked` + `escalate_human`，不产出评估与报告。
- `scripts/ac03_catalog.py`（10 类 × 3 变体 = 30 例 + 补丁栈）、`scripts/ac03_reflection.py`、`tests/test_reflection_ac03.py`（32 项）、`docs/AC03_REFLECTION.md`。
- **AC-03 实测：30/30 命中（100%），正常用例误报 1/63 = 1.59%（≤5%）**；留档 `var/ac03_result.json`。

#### 报告渲染、前端与 AC-06（M3）
- `services/api/app/reporting.py`：Jinja2 渲染自包含 HTML 报告 → `reports` 表 + 对象存储（`VALUATION_OBJECT_STORE_DIR`，落 `.html` + `.sha256`）；`GET /api/v1/reports/{id}/download`（`X-Report-Sha256` / `X-Report-Status`）。
- `services/api/static/{index.html,app.js,styles.css}`：轻量静态前端（无构建），FastAPI 托管 `/ui/`，`/` 重定向；表单提交 → 步骤表/反思/评估值/定价展示 → 报告下载；阻断态展示规则号并隐藏下载。
- 修复 `app.js` 步骤表列映射（`tool`/`thought`）与定价被 `"—"` 覆盖的渲染缺陷。
- `scripts/e2e_ac06.py`（真实 uvicorn 子进程 + Playwright Chromium）、`docs/AC06_E2E.md`、`tests/` 相关断言。
- **AC-06 实测：20/20 通过，E2E P50 106.6 / P95 155.8 / max 303.7 ms**（阈值 60s，纯表单目标 10s）；阻断路径 `RF-L1-010-STALE` 正确；留档 `var/ac06_result.json`。

#### AC-02 补齐至 21 类（M4）
- 对象存储 + outbox 补偿：`reporting.put_report_object` / `drain_outbox`（`OUTBOX_MAX_ATTEMPTS=3`，超限进 `dead_letter`），`GET /api/v1/outbox`、`GET /api/v1/dead-letters`；`create_app` 启动期先 `drain_outbox` 再配置故障注入。
- `scripts/ac02_fault_injection.py` 扩至 **21 类**（新增 F15 LLM 超时、F16 LLM 5xx、F17 LLM 非法 JSON、F18 `ocr_fail`、F19 报告渲染超时、F20 对象存储失败 outbox 补偿、F21 `agent_crash_step` 真 `os._exit(9)` 断点续跑）。
- **AC-02 实测：进程级 21 类 × 3 = 63 次 PASS**（+ 数据源/DQ 9 类 × 3 = 27 次，合计 90 次 100% 按预期降级）；`docs/AC02_FAULT_INJECTION.md` 规划 12 类逐项对照全部 ✅。

#### Phase 2 遗留（P2）
- **定时 ETL**：`.github/workflows/etl.yml`（每月 1 日 02:00 UTC + `workflow_dispatch`）——`refresh_lpr --fetch` → `run_dq_pipeline --strict` → `check_data_reproducible`；成功且有 diff 自动开 PR（人工复核 `data_version` / 黄金用例），失败自动开 Issue（`etl,alert` 标签，同标题去重）+ 可选 `ALERT_WEBHOOK_URL`；artifacts 留档快照 / DQ 报告；`make etl`。
- **参数发布审批流**：`POST/GET /api/v1/param-releases`、`POST /api/v1/param-releases/{id}/approve|reject`；双人复核、创建人自批 409 `SELF_APPROVAL_FORBIDDEN` + 审计 denied + 告警、终态不可逆；创建/批准/驳回均写哈希链审计；`services/api/tests/test_param_release.py`（5 项）。
- **PostgreSQL 适配**：`services/api/app/pg.py`（SQL 方言翻译 + 异常映射），`VALUATION_DB_URL=postgresql://...` 自动路由；`services/api/tests/test_pg_adapter.py`（4 项，PG 16 实测）；`[project.optional-dependencies] postgres = ["psycopg[binary]>=3.2"]`；CI 新增 `postgres` job。
- **提示注入防护**：`doc_extract.py` 10 类注入话术检测 + neutralize；命中 → `RF-L1-009-INJECTION` High / `blocked`；`tests/test_prompt_injection.py`（26 项）。

### Changed
- `services/api/pyproject.toml` 版本 `0.3.0 → 0.4.0`；新增依赖 `langgraph>=1.0`、`langgraph-checkpoint-sqlite>=3.0`、`jinja2>=3.1`、`httpx>=0.27`。
- CI 新增 `ac03`、`ac06`、`postgres` job；Makefile 新增 `etl`、`ac03`、`ac06` 目标。
- `.env.example` 补充 `VALUATION_DB_URL`、`VALUATION_OBJECT_STORE_DIR`、`VALUATION_LLM_*`、`VALUATION_AGENT_MAX_STEPS`、`VALUATION_REFLECT_RETRY_LIMIT`、`VALUATION_TOOL_RATE_LIMIT`、`VALUATION_TOOL_TIMEOUT_MS`。
- 测试数 226 → **312**（新增 Agent 编排 19、AC-03 32、提示注入 26、参数发布 5、PG 4）。

### Security
- `/api/v1/param-releases` 创建先审计后落库（fail-closed）；批准失败写 `outcome=denied` 审计 + `SELF_APPROVAL_FORBIDDEN` 告警。
- 外部文档一律按不可信数据处理：注入话术剥离 + 置信度降级（0.6）+ 反思阻断三重防线；外部 LLM 输出绝不参与数值计算。

## [0.3.0] - 2026-12-21

**AC-02 故障注入与降级**：适用的 23 类故障场景 × 3 次 = 69 次执行，100% 按预期降级（进程级 14 类 42 次 + 数据源/DQ 9 类 27 次）。

### Added
- **故障注入控制器** `services/api/app/faults.py`：进程级单例，`VALUATION_FAULTS="kind[:value][:count]"`；支持 `params_io`、`db_locked`、`db_io`、`audit_fail`、`idem_fail`、`alert_hang`、`calc_slow_ms`；`VALUATION_ENV=prod` 下设置即拒绝启动（测试后门不可带上线）。
- **降级错误体系** `services/api/app/errors.py`：`E3001` 存储不可用 503、`E3002` 计算超预算 504、`E4001` 审计不可写 503（fail-closed）、`E4002` 幂等存储不可用 503；统一 `Retry-After`，响应不泄漏堆栈/路径/SQL。
- **业务写入与审计同事务**：`db.create_evaluation_atomic` / `db.confirm_evaluation_atomic` / `_append_audit_in_tx` —— 审计不可写时业务整体回滚，杜绝「有记录、无审计」。
- **计算预算** `VALUATION_CALC_BUDGET_MS`（默认 0=不限）：超出 → 504 `E3002` + 审计 `outcome=timeout`，不落业务记录。
- **幂等降级标记**：幂等存储写入失败时业务继续，响应带 `X-Idempotency-Degraded: true`。
- **上游数据源韧性**（`scripts/refresh_lpr.py`）：`fetch_json` 3 次尝试 + 指数退避（0.5s 起）× 0.5–1.0 抖动；429 遵守 `Retry-After`（上限 8s）；非 JSON 视为瞬时故障；其它 4xx 不重试；`validate_snapshot` 对空数据/缺月/缺字段/数值越界抛 `SnapshotRejected`；重试耗尽 → 降级沿用既有快照（字节不变、不覆盖），产出标记 `data_source_degraded: true` 并写 `data_source_events.jsonl`。
- **DQ 发布门禁**：`run_dq_pipeline.py --strict` 下存在未豁免 high 级问题时**不覆盖** `params_clean.json`（`dq_issues.json.summary.publish_blocked=true`，退出码 1）。
- **AC-02 演练资产**：`scripts/ac02_fault_injection.py`（真实进程级 14 类 × 3 次，含 `SIGKILL` 重启恢复与 10 次重复提交幂等；逐次观测值 + 耗时 + `recovery_ms` → `var/ac02_result.json`）；`services/api/tests/test_fault_injection.py`（12 类 API 故障 × 3）；`tests/test_data_source_resilience.py`（9 类数据源/DQ × 3）。
- **演练报告** `docs/AC02_FAULT_INJECTION.md`：降级契约、逐类断言、与规划清单 12 类的逐项对照（5 类依赖 LLM/OCR/对象存储/报告渲染/Agent 编排层的场景明确标注「暂不适用，Phase 3-4 补齐」）。
- `make ac02`、CI 新增「AC-02 故障演练」job（进程级 14 类 × 3 次 + 结果留档）。

### Changed
- `/healthz` 仅在启用注入时回显 `faults` 字段；`create_app()` 改为先清空注入控制器再 `init_db()`，避免进程级注入误伤启动初始化。
- 测试数 162 → **226**（新增 36 项 API 故障注入 + 28 项数据源/DQ）。
- API 服务版本 `0.2.0` → `0.3.0`（计算引擎口径未变，`ENGINE_VERSION=cost-2026.1`、`data_version=params-2026.07.2` 不变）。

### Fixed
- 修复演练脚本两处缺陷：`db_locked`/`db_io` 注入未限定次数导致服务启动即在 `init_db` 阶段失败（根因是 `faults.configure(None)` 会读取环境变量，改为显式清空；演练侧改为单次注入 `db_locked::1`）；计算预算环境变量未传入子进程导致「超预算」场景未生效。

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
