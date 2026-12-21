# AC-03 反思机制演练报告（L1 + L2 规则版）

> 验收口径（规划文档 §11.2.2）：**反思拦截 10 类注入错误 100% 命中** —— 构造 10 类典型注入错误 × 3 变体 = 30 例，每例都应被识别为 **High**、**阻断出具**（`status=blocked`，不产出报告与评估记录），并在 `reflection_log` 留下规则号、层级、证据与处置；同时正常用例误判 High 的比例 ≤ 5%。
>
> 结论：**30/30 命中（100%），误报 1/63 = 1.59%（上限 5%，仅 G60「人员成本与人数×工时×月薪不符」——该例本身就是黄金用例中的异常样例）**。

## 1. 怎么复现

```bash
python scripts/ac03_reflection.py          # 30 例 + 63 组正常用例误报检查，产出 var/ac03_result.json
.venv/bin/pytest tests/test_reflection_ac03.py -q   # 同一份用例目录的 pytest 回归（32 项）
```

- 用例目录（pytest 与脚本共用）：`scripts/ac03_catalog.py`（30 例的输入变更 / 注入点 / 期望规则）
- 演练脚本：`scripts/ac03_reflection.py` → `var/ac03_result.json`（逐例状态、命中规则、reflection_log 条数、耗时）
- 回归测试：`tests/test_reflection_ac03.py`

## 2. 反思闭环（LangGraph critic 节点）

```
planner → executor → tools → critic ──(无 High / 有 Medium)──→ next | human_gate | report
                       ↑          │
                       └─ retry ──┘   （仅对可自动修复项：从 retry_from 步骤重跑，上限 2 轮）
                                  └─ block / escalate_human → blocked（不落评估记录、不出报告）
```

- **L1 规则层**（`app/reflection.py::check_input` / `check_result`）：确定性规则，零 LLM 依赖，作为**硬门槛**——命中 High 即阻断，不因 LLM 计划或任何提示词而放行。
- **L2 交叉层**（`check_cross`）：用独立的参考实现 `ref_calc`（`scripts/generate_golden_cases.py` 同源的黄金算法）重算评估值并做量级比对，与引擎结果偏差超容差即判 High（`RF-L2-001-CROSS`）。用于兜住「引擎被改坏 / 口径错误 / 篡改结果」——只要数值与独立实现不一致就会被发现。
- **处置分级**：`high → block`（或 `escalate_human` 交人工）；`medium → retry`（自动修复，最多 2 轮后仍存在则 block）；`low → 仅记录`。
- **留痕**：每轮每个 finding 写入 `reflection_log(run_id, round, source, rule_id, severity, issue, evidence_json, action, resolved)`；最终 still-open 的记录 `resolved=0`，阻断响应中带 `error={code: E3002, findings: [...]}`。

## 3. 30 例逐类结果（`var/ac03_result.json`）

| 类 | 注入错误类型 | 变体 1 | 变体 2 | 变体 3 | 命中规则 |
|---|---|---|---|---|---|
| 1 | 旧指数 / 参数过期 | 基准日 2026-08 → 晚于参数最新月 | 基准日 2026-12 + `allow_stale=true` 试图绕过 | 申请日 2026-07 缺当月核系数（nuclear 最新 2026-06） | `RF-L1-010-STALE` |
| 2 | 参数缺失 / 缺月 | 起始月 2013-01 早于价格指数起点 2014-01 | 申请月 2013-06 无数据 | 委外合同月 2013-05 缺价格指数 | `RF-L1-005-MISSING` |
| 3 | 专利年费倒置 / 口径错误 | 年费函数硬编码 5100 元 | 发明误用实用新型费率表 | 累计年费随年限递减 | `RF-L1-007-FEE` + `RF-L2-001-CROSS` |
| 4 | 缺成本项 / 重复计入 | 漏研发人员成本（staff_cost=0） | 人员成本重复计入账面成本 | 漏计材料费 | `RF-L1-002-STAFF` / `RF-L1-002-BOOK` |
| 5 | 单位错 10 倍 | 材料费 40→400 万 | 差旅费 20→200 万 | 研发费 560→5600 万 | `RF-L1-004-MAGNITUDE`（历史同类最大 ×5） |
| 6 | 日期倒挂 | 申请日 > 基准日 | 结束日 < 起始日 | 委外合同日 > 基准日 | `RF-L1-008-DATE` |
| 7 | 年限 / 系数越界 | 实用新型寿命 12 年（上限 10） | 发明专利寿命 25 年（上限 20） | 引擎衰减率系数为 NaN | `RF-L1-008-LIFE` / `RF-L1-008-NAN` |
| 8 | 分摊比例非法 | 本单位投入 150 > 总投入 100 | 总投入 0 但本单位投入 50 | 本单位投入 -10（输入校验拒绝） | `RF-L1-008-SHARE` / `RF-L1-008-INPUT` |
| 9 | 抽取低置信 / 凭证不符 | 研发费置信度 0.70（<0.85） | 抽取合计 1000 vs 发票 970（差 3% > 1%） | 文档含糊表述「约 560 万」→ 置信度 0.60 | `RF-L1-009-CONFIDENCE` / `RF-L1-009-VOUCHER` |
| 10 | 勾稽不平 / 量级异常 | 分项之和≠重置成本（replace_cost +5） | 评估值 5 万万→÷账面成本偏离中位数 >5 倍 | 合理利润勾稽不平（profit +1） | `RF-L1-002-REPLACE` / `RF-L1-004-RATIO` / `RF-L1-002-PROFIT` |

**每例断言（全部满足才算命中）**：
1. `status == "blocked"`，`report_id / report_download_url / ev_id` 均为 `null`；
2. findings 中存在 `severity == "high"` 且 `rule_id` 命中该类期望规则；
3. `reflection_log` 记录了对应规则（`resolved=0`、`severity=high`、`action ∈ {block, escalate_human, retry}`、带 `issue` 文本与 `evidence_json` 证据）；
4. 步骤流水里 `eval_create`、`report_render` 均未成功执行；响应带 `error` 归因（`E3002` 反思阻断）。

> 说明：第 3 类（mock 年费函数）为「引擎结果被改坏」型注入，L1 的年费勾稽依据引擎输出自身的 `detail` 与 `pricing`，L2 独立重算直接判 `RF-L2-001-CROSS`；第 7 类 NaN 因 Pydantic 拒绝 `"NaN"` 字面量，在模型赋值阶段注入非有限 `Decimal`，经 `model_dump(mode="json")` 持久化后由 L1 的有限性检查捕获。

## 4. 误报检查（63 组正常黄金用例）

- 取 `tests/golden/cases.json` 中期望评估值 > 0 且不含 `ASSET_OVER_LIFE` / `DATA_STALE` 两类天然 High 提示的 **63 组**，全部走 `POST /api/v1/agent/runs` 完整链路；
- 被 L1/L2 判 High 的只有 **G60**（黄金用例中人员成本与「人数×工时×月薪」偏差 23.1% 的异常样例，`RF-L1-002-STAFF`）→ 误报率 **1.59% ≤ 5%**；
- 其余 62 组：`succeeded` 产出评估值与黄金一致，或 `waiting_human`（引擎 `requires_confirmation`，非反思 High）。

## 5. 规则号索引（与 `reflection.py` 一一对应）

| 规则号 | 层级 | 触发条件 | 处置 |
|---|---|---|---|
| `RF-L1-001-EVAL / EMPTY` | L1 | 评估值钩稽不平 / 空值 | block / retry |
| `RF-L1-002-STAFF / BOOK / RD / PATENT / FUND / OUT / REPLACE / PROFIT` | L1 | 成本项缺失、重复计入、年费、资金成本、委外成本、重置成本、利润勾稽不平 | block |
| `RF-L1-003-RANGE` | L1 | 系数/费率超出合理区间 | block |
| `RF-L1-004-MAGNITUDE` | L1 | 金额字段超历史同类最大值 ×5（疑似单位错 10 倍） | block |
| `RF-L1-004-RATIO` | L1 | 评估值 ÷ 账面成本（或合同价）偏离历史同类中位数 >5 倍 | block |
| `RF-L1-005-MISSING / PARAM` | L1 | 参数缺月 / 参数读取失败 | block |
| `RF-L1-006-TIME` | L1 | 耗时/时点异常 | block |
| `RF-L1-007-FEE` | L1 | 专利年费口径/合计与规则表不一致（口径错误、倒置、硬编码） | block |
| `RF-L1-008-DATE / LIFE / SHARE / INPUT / NAN / RANGE` | L1 | 日期倒挂、寿命越界、分摊比例非法、输入非法、系数非有限、取值越界 | block |
| `RF-L1-009-CONFIDENCE / VOUCHER / INJECTION / OCR` | L1 | 抽取置信度不足、凭证金额不符、文档提示注入、OCR 失败 | block / escalate_human |
| `RF-L1-010-STALE` | L1 | 参数过期（含 `allow_stale` 绕过、当月数据缺失） | block |
| `RF-L1-011-OVERLIFE` / `RF-L1-012-REPORT` | L1 | 资产超经济寿命（Medium，转人工确认）/ 报告渲染失败 | escalate_human / block |
| `RF-L2-001-CROSS / 002-CROSS-ERR / 003-VERSION` | L2 | 与独立参考实现重算不一致 / 重算异常 / 版本不一致 | block |
| `RF-GATE-DENIED / INVALID / RATE / TIMEOUT / AUDIT / ERROR` | 网关 | 工具调用被网关拒绝（权限 / schema / 限流 / 超时 / 审计失败 / 内部错误） | block |
