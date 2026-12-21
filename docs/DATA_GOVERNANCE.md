# 数据治理（Data Governance）

本项目的核心主张：**参数不是代码里的常量，而是有版本、有血缘、有质检、有审批的数据资产。**

## 1. 分层

```
data/raw/legacy_params_v1.7.json      ODS：从旧版单文件 HTML 抽取的原始参数（只读，永不修改）
        │  scripts/refresh_lpr.py（勘误：用权威公开数据替换已知错值，保留原始快照）
        ▼
data/raw/params_v1.8.json             勘误后的原始层（含 corrections 明细与快照 sha256）
        │  scripts/run_dq_pipeline.py（DQ-001~DQ-006 + 豁免清单）
        ▼
data/clean/params_clean.json          DWD/Clean：引擎唯一消费层，带 data_version / 血缘 / 质量摘要
data/clean/dq_issues.json             质量问题明细（含 waived 标记与豁免依据）
```

## 2. 三条铁律

1. **原始层不可改写**：`legacy_params_v1.7.json` 的 sha256 记录在 `params_v1.8.json.source.original_sha256`，任何修正都表现为「带来源的 corrections 列表」，不做原地覆盖。
2. **勘误必须可追溯**：每条 corrections 都要有 `month / old / new / source`，并落权威快照（`data/raw/eastmoney_lpr_snapshot.json`，含抓取时间、接口 URL、行数与月份范围）。
3. **告警不阻断、阻断靠门禁**：历史数据天然有波动，默认只标记状态；`--strict` 时「未豁免的 high 级问题」才让流水线返回非零退出码，用作发布门禁。

## 3. DQ 规则

| 规则 | 检查内容 | 级别 | 阈值来源 |
|---|---|---|---|
| DQ-001 | 月份格式合法（`YYYY-MM` / `YYYY.MM`）且区间内连续，无重复键 | high | 结构约束 |
| DQ-002 | `lpr_5y ∈ [2%, 6%]`；单月变动 ≤ 50bp | high | LPR 历史最大单次调整为 25bp（2024-10），50bp 已是 2 倍冗余 |
| DQ-003 | 2019-08 之前标注为贷款基准利率口径（元信息，不计问题） | info | LPR 改革（2019-08-20） |
| DQ-004 | `price_index ∈ (80, 150]`；单月相对波动 ≤ 15% | high | CPI 定基指数实际波动 < 2%/月 |
| DQ-005 | `nuclear` 三字段（convert/license/equity）齐全、`(0, 50]`；单月相对波动 ≤ 50% | medium | 市场统计指数，历史上原生波动可达 118%（2017-01） |
| DQ-006 | 非数值 / 数据集缺失 / 行不是对象 | high | 类型约束 |

**阈值校准方法**：先算全序列的实际分布（最大环比、极值），再定阈值——初版 `nuclear` 用 30% 命中 41 条（18 个月）明显过噪，改为 50% 后命中 9 条（4 个月），与「历史指数天然波动」的事实吻合。

## 4. 豁免（Waiver）机制

`data/quality/dq_waivers.json` 登记「已复核、可接受」的问题：保留原始值、保留问题明细，但标记 `waived=true`，不计入未豁免统计。

每条豁免必须写明 `rule_id / dataset / month / field / reason / approved_by / approved_at`。当前 9 条豁免全部为 `DQ-005 nuclear` 的历史单月波动（2014-07、2016-01、2016-05、2017-01），复核结论：市场指数真实波动，非录入错误。

> 豁免不是「把红灯改绿灯」：`dq_issues.json` 同时保留 `by_severity_all`（含豁免）与 `by_severity`（未豁免），审计时可还原全貌。

## 5. 已执行的勘误（v0.2.0）

| 月份 | 原值 | 修正值 | 偏差 | 依据 |
|---|---|---|---|---|
| 2024-01 | 0.035 | **0.042** | -70bp | 东方财富 RPTA_WEB_RATE：2024-01-22 报价 5Y LPR 4.20% |
| 2024-02 | 0.035 | **0.0395** | -45bp | 2024-02-20 起 5Y LPR 3.95% |
| 2024-09 | 0.035 | **0.0385** | -35bp | 2024-07-22 起 5Y LPR 3.85%，至 2024-09 未变 |

**影响面**：资金成本按项目周期逐月取 LPR，若项目区间覆盖 2024-01/02/09，修正后资金成本上升、评估值上升；不覆盖这三个月的用例结果不变（可在 `CHANGELOG.md` 与黄金用例 diff 中核对）。

**未改动项（保留为模型假设，非数据错误）**：2019-08 之前全序列统一为 4.85%（旧版按「长期贷款基准利率」简化处理），已在 `meta.lpr_5y.benchmark_note` 标注；`nuclear` 历史波动保留原值。

## 6. 发布新数据版本的标准流程

```bash
make data        # 1) 勘误（离线用仓库内快照；联网加 --fetch）+ DQ 严格门禁
make goldens     # 2) 升 --data-version 后重生成黄金用例（脚本内置独立参考实现）
make check       # 3) lint + 数据 + 全量测试
make perf        # 4) AC-05 性能回归（可选，CI 也会跑）
```

发布前检查清单：

- [ ] `data_version` 已升级（形如 `params-YYYY.MM.N`），且 `params_clean.json` 与 `tests/golden/cases.json` 中的版本一致（CI 有专项校验）；
- [ ] DQ 状态为 `passed` 或 `review_medium`；若为 `review_required`，必须有书面复核结论；
- [ ] 每条 corrections / waiver 都有来源与审批人；
- [ ] CHANGELOG 写清「哪些月份变了、影响哪些测算」；
- [ ] 黄金用例 diff 已人工抽查（至少覆盖影响月份前后的用例各 1 组）。

## 7. Phase 2 已落地能力

| 能力 | 落地位置 | 说明 |
|---|---|---|
| 定时 ETL | `.github/workflows/etl.yml`（每月 1 日 02:00 UTC）+ `make etl` | `refresh_lpr --fetch` 抓 LPR 公开报价落快照 → **降级门禁**（`data_source_degraded=true` 直接告警失败）→ `run_dq_pipeline --strict` → `check_data_reproducible` → **语义变更判定**（`scripts/etl_semantic_diff.py`，剔除时间戳/派生哈希，避免空 PR）；有实质变化自动开 PR（等待人工复核 data_version / 黄金用例）；失败自动开 Issue（`etl,alert` 标签，同标题去重）+ 可选 Webhook 推送 |
| 参数发布审批流 | `param_releases` 表 + `/api/v1/param-releases`（创建 / 列表 / 批准 / 驳回）+ `param_publish` 工具 | 双人复核：创建人不可自批（409 + 审计 denied + `SELF_APPROVAL_FORBIDDEN` 告警）；`draft → effective / rejected` 终态不可逆；创建 / 批准 / 驳回均写哈希链审计 |
| PostgreSQL 存储 | `services/api/app/pg.py` + `db.connect()` 自动路由 + `VALUATION_DB_URL` | `postgresql://...` 时主库走 PG（psycopg 3），SQLite 仍为默认可零依赖运行；DDL/占位符/`INSERT OR IGNORE`/`lastrowid`/`BEGIN IMMEDIATE` 自动翻译；异常统一映射到 `sqlite3.OperationalError / IntegrityError` |
| 提示注入防护 | `services/api/app/doc_extract.py` + `RF-L1-009-INJECTION` + `tests/test_prompt_injection.py` | 10 类注入话术检测 → 命中行剥离（neutralize），文档始终按不可信数据解析；命中即反思 High / escalate_human → 阻断，不产出评估与报告 |
| 数据契约 | `data/clean/dq_issues.json` + `dq_waivers.json` + CI 数据门禁 | DQ 结果随数据落盘；CI 比较 golden / clean 的 `data_version` 防止漂移 |

---

## 参数发布门禁闭环（P1-6，v0.5.0）

1. **创建**：`POST /api/v1/param-releases`（`param:publish`，仅 admin）提交参数覆盖与生效窗口（`effective_from` / `effective_until`，非法窗口 422）；创建人不可自批。
2. **双人复核**：两位不同 `param:approve` 主体批准到达生效点；审批在锁内完成状态迁移。
3. **候选生成与门禁**（`app/param_pipeline.py::run_release_pipeline`）：
   - 以发布单参数生成候选 `params_candidate.json` 与 `params_candidate.json`，写入 `var/param_candidates/{release_id}/params_candidate.json`；
   - 复用 `scripts/run_dq_pipeline.py` 跑 DQ 严格门禁；
   - 按候选参数重算 67 条黄金用例并输出 `changed_vs_baseline`；
   - 写 `release_report.json`；任一失败 → 发布单 `gate_failed` + 告警 `PARAM_RELEASE_GATE_FAILED` + 审计 `param.release.gate`。
4. **生效与生命周期**：通过后为 `effective`，`GET /api/v1/param-releases/active?month=YYYY-MM` 查询生效发布；过期自动失效；`POST /api/v1/param-releases/{id}/revoke` 可撤回生效中的发布单并留审计。
5. **ETL 联动**：`.github/workflows/etl.yml` 步骤 `5b) 参数发布候选门禁` 调用 `scripts/param_release_check.py` 生成门禁报告 `var/etl_param_release_report.json` 并作为 artifact 留档，PR 复核清单要求核对门禁结果。

```bash
# 离线生成候选参数并跑门禁
python scripts/param_release_check.py --data-version params-2026.07.2 --release-id etl-local --out var/etl_param_release_report.json
```

## 审计归档与外部锚定（P1-8，v0.5.0）

- 审计日志为哈希链（`prev_hash → entry_hash`），单点篡改可由 `db.verify_audit_chain()` 检出。
- 归档脚本 `scripts/audit_archive_verify.py` 输出 `valuation-audit-archive/v1` 清单（链状态、头哈希、条目链接）并计算 `archive_sha256`；配置 `VALUATION_AUDIT_ANCHOR_HMAC_KEY` 时增加 HMAC-SHA256 锚；配置 `VALUATION_AUDIT_ARCHIVE_COPY_CMD`（命令接收清单绝对路径作为末尾参数）时执行外部复制。
- `.github/workflows/audit-verify.yml` 每周一 03:00 UTC 定时运行：先跑 `tests/test_audit_ops.py` 与 `--self-test`，再在配置了 `VALUATION_AUDIT_DB_URL` secret 时归档校验并上传 artifact 保留 365 天；未配置时仅跑自检并给出 notice。
- 注意：哈希链不等同于存证，强合规场景需将归档清单写入 WORM（S3 Object Lock）或可信时间戳服务。

```bash
python scripts/audit_archive_verify.py --db var/valuation.db --archive-dir var/audit_archive --require-nonempty --external-copy
```
