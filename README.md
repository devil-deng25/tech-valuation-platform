# 科技成果评估平台（Tech Valuation Platform）

[![CI](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg)](pyproject.toml)
[![data_version](https://img.shields.io/badge/data_version-params--2026.07.2-informational.svg)](data/clean/params_clean.json)
[![tests](https://img.shields.io/badge/tests-162%20passed-brightgreen.svg)](tests)

把「一个能算的网页」改造成「**算得对、可追溯、可审计、可服务化、可被 Agent 安全调用**」的评估平台。

> 起点是一个 WorkBuddy 分享版单文件 HTML（《科技成果评估_成本法自动测算工具 v1.7》，内嵌 45KB JS + 硬编码参数表）。本仓库是把它工程化的落地实现：确定性计算内核 + 数据治理闭环 + FastAPI 服务 + 权限矩阵与安全告警 + 可验收的测试资产。

---

## 1. 能力总览

| 能力 | 位置 | 状态 |
|---|---|---|
| 确定性计算引擎（纯函数 / 零 IO / 全程 `Decimal`） | `packages/engine/` | ✅ 覆盖 3 类取得方式 × 3 类定价目的 × 7 类成果 |
| 数据治理闭环（ODS → 勘误 → DQ → Clean，带版本与血缘） | `scripts/`、`data/` | ✅ 质量状态 `passed`（9 条已复核豁免） |
| API 服务（FastAPI，11 个端点，SQLite + 哈希链审计 + 幂等） | `services/api/` | ✅ |
| 权限矩阵（42 条规则，四维：角色/权限/资源归属/状态，默认拒绝） | `services/api/app/policy.py` | ✅ 越权 100% 拒绝 + 审计 + 告警 |
| 黄金用例（AC-01） | `tests/golden/cases.json` | ✅ **67/67 对齐**（含中间量与步骤） |
| 性能验收（AC-05） | `scripts/perf_ac05.py` | ✅ 服务端 **P95 = 2.25ms**（阈值 300ms） |
| 自动化测试 | `packages/engine/tests/`、`services/api/tests/`、`tests/` | ✅ **162 项全绿** |
| CI / 容器化 / 一键脚本 | `.github/workflows/ci.yml`、`Dockerfile`、`Makefile` | ✅ |

---

## 2. 快速开始

```bash
git clone https://github.com/devil-deng25/tech-valuation-platform.git
cd tech-valuation-platform
make setup     # 建 venv、装 engine + api + 测试/lint 依赖
make check     # ruff + 数据层重放（DQ 严格门禁）+ 全量 pytest
make api       # http://127.0.0.1:8000/docs
```

调一次测算：

```bash
curl -s localhost:8000/api/v1/evaluations/calc \
  -H 'Authorization: Bearer dev-analyst-token' -H 'Content-Type: application/json' \
  -d '{"name":"某固态电池正极材料技术","achievement_type":"发明专利","acquisition_way":"自主研发",
       "transaction_purpose":"转让实施一次性定价","base_date":"2026-07","apply_date":"2024-05",
       "start_date":"2023-03","end_date":"2025-10","life_years":20,
       "rd_expense":"560","material_cost":"40","travel_cost":"20","other_cost":"20",
       "staff_total":"260","items_count":4,"implementation_times":4}' | jq '.detail.eval_value, .pricing'
# "1081.700642"   → 评估值 1081.70 万元
```

容器部署（生产必须注入 Token，否则**按设计拒绝启动**）：

```bash
export VALUATION_TOKENS='{"s3cr3t-admin":{"subject_id":"u-admin","tenant_id":"t-acme","role":"admin"}}'
docker compose up --build     # http://localhost:8000
```

> 需要 `make`？Windows 可用 `docker compose` 或手动执行 `Makefile` 里的命令。详细接口见 [docs/API.md](docs/API.md)。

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
│   └── app/{main,security,policy,alerts,db,config}.py
├── scripts/
│   ├── extract_legacy_data.py       # 旧 HTML → data/raw/legacy_params_v1.7.json
│   ├── refresh_lpr.py               # LPR 勘误（权威快照，可离线复现）
│   ├── run_dq_pipeline.py           # DQ 六类规则 + 豁免 → data/clean/
│   ├── generate_golden_cases.py     # 独立参考实现 → 67 组黄金用例
│   └── perf_ac05.py                 # AC-05 压测（自带 uvicorn 起停）
├── data/
│   ├── raw/                         # ODS：旧版原始参数 + LPR 权威快照 + 勘误后参数
│   ├── quality/dq_waivers.json      # 已复核豁免清单（每条带理由与审批人）
│   └── clean/                       # 引擎唯一消费层（params_clean.json + dq_issues.json）
├── tests/                           # 黄金用例 + DQ 用例
├── docs/                            # ARCHITECTURE / DATA_GOVERNANCE / API
├── var/perf_ac05_result.json        # AC-05 结果留档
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
| localStorage 仅存 100 条、JSONP 直连东财 | 服务端 SQLite 持久化 + 离线数据流水线（Phase 2 接定时 ETL 与发布审批） |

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

细节见 [docs/DATA_GOVERNANCE.md](docs/DATA_GOVERNANCE.md)。

### 4.4 服务层：鉴权、审计、幂等

| 机制 | 说明 |
|---|---|
| 认证 | Bearer Token → `Principal(user_id, tenant_id, role)`；`VALUATION_ENV=prod` 下禁用演示 Token，缺失 `VALUATION_TOKENS` 即启动失败 |
| 授权 | `policy.POLICY_MATRIX` 42 条规则，四维匹配，**默认拒绝**；越权 → 403 + 审计 `outcome=denied` + `SECURITY_ALERT` |
| 隔离 | 跨租户 404（掩蔽存在性）；同租户非本人 analyst 403 |
| 审计 | `audit_log` 用 `prev_hash → entry_hash` SHA-256 链，`GET /api/v1/audit-logs` 直接返回链校验结果 |
| 幂等 | `Idempotency-Key` + 请求体规范化哈希；同键同体回放（`X-Idempotent-Replay`），同键异体 409 |
| 追踪 | `X-Request-Id` 贯穿日志、错误体与审计 |
| 并发 | 路由为同步 `def`，由线程池调度；避免同步计算/DB 写入阻塞事件循环 |

端点、错误码、权限矩阵见 [docs/API.md](docs/API.md)；分层与调用链见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 5. 验收指标（AC-01 ~ AC-06）

| 编号 | 门槛 | 状态 | 证据 |
|---|---|---|---|
| AC-01 | 黄金用例 100% 对齐（评估值 + 定价 + 全部中间步骤） | ✅ **达成** | 67 组（`tests/golden/cases.json`），覆盖 7 类成果 × 3 类取得方式 × 3 类定价目的 × 8 个基准月 × 年费分段 4–13 年 × 规费附加 × 超寿命 × 过期参数；参考实现与引擎**互为独立**（不复用引擎代码） |
| AC-02 | 故障注入 100% 按预期降级（≥10 类 ×3 次） | ⏳ 未开始 | Phase 2：依赖注入 + 故障开关 + fault-injection 测试集 |
| AC-03 | 反思拦截 10 类注入错误 100% 命中 | ⏳ 未开始 | Phase 3：Agent 编排层 L1/L2/L3；本层已提供错误码与 `warnings` 作 L1 底座 |
| AC-04 | 越权 100% 拒绝并告警（矩阵 ≥30 条） | ✅ **达成** | 42 条声明式规则（角色 × 权限 × 资源 × 归属 × 状态，默认拒绝）+ 越权审计 + 告警落库/日志/Webhook；用例覆盖 4 角色 × 10 权限 + 跨租户 + 状态维度 |
| AC-05 | 单次计算 P95 < 300ms、P99 < 600ms、错误率 0% | ✅ **达成** | 50 并发 × 500 次：500/500 `200`，错误率 0%，服务端 **P50 1.06 / P95 2.25 / P99 2.60 / max 11.0 ms**（口径：处理器入口→响应体就绪，含计算+落库+序列化）；留档 `var/perf_ac05_result.json` |
| AC-06 | 端到端 < 60s P95 | ⏳ 未开始 | Phase 4：前端表单 + 报告渲染 + Playwright E2E |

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
| Phase 2 | 故障注入与降级（DB 闪断、参数缺失、审计写失败、下游超时）、定时 ETL、参数发布审批、PostgreSQL 迁移 | AC-02 |
| Phase 3 | Agent 编排（Plan-and-Solve + ReAct）、工具网关（鉴权/限流/幂等/超时/审计）、反思 L1/L2/L3 | AC-03 |
| Phase 4 | 前端表单 + 报告渲染 + Playwright E2E | AC-06 |

---

## 8. 已知限制（诚实声明）

1. **AC-02 / AC-03 / AC-06 未实现**：当前是「确定性内核 + 服务化底座」，不是完整企业级平台。
2. **两个模型假设沿用旧版口径**（为保持 100% 回归对齐，已作为 medium 告警显式提示）：① 「申请项数」同时作权利要求附加费与优先权费；② 软件著作权/自主开发的新技术/其他 沿用非发明专利费率表。业务确认后可拆字段并升模型版本。
3. **2019-08 之前的 LPR 为旧版简化的统一基准利率口径**（4.85%），已标注 `benchmark_note`，未按历史分段还原。
4. **演示 Token 与 SQLite 仅适用于本地/CI**：生产需注入 Token、迁移 PostgreSQL、开启 TLS。
5. **无前端与报告渲染**：当前交付形态是 JSON API（`/docs` 提供交互式文档）。
6. **参数表来源**：原始参数表从公开分享版单文件 HTML 抽取，仅用于工程演示与算法回归；原始 HTML 未随仓库分发，其版权归原作者。**本仓库不构成任何资产评估或投资建议**（见 [LICENSE](LICENSE) 末尾提示）。

---

## 9. 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)（硬性约束、口径变更流程、提交规范）与 [SECURITY.md](SECURITY.md)（部署安全边界与漏洞报告）。变更记录见 [CHANGELOG.md](CHANGELOG.md)。

## 10. 许可

[MIT](LICENSE) © 2026 devil-deng25
