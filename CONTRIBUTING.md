# 贡献指南（Contributing）

感谢关注本项目。这是一个**确定性优先**的评估引擎：任何改动请先保证「可复现、可追溯、不静默兜底」，其次才是扩展能力。

## 1. 本地开发

```bash
make setup      # 创建 .venv 并安装 engine / api / 测试与 lint 依赖
make check      # ruff + 数据层重放(DQ 严格门禁) + 全量 pytest
make api        # http://127.0.0.1:8000/docs
make perf       # AC-05 压测（自带 uvicorn 起停）
```

要求：Python ≥ 3.11（CI 覆盖 3.11 / 3.12）。

## 2. 硬性约束（改动前必读）

| 约束 | 说明 |
|---|---|
| 计算金额一律 `Decimal` | 禁止 `float` 参与金额运算；统一 `ROUND_HALF_UP`，输出 6 位小数（万元） |
| 引擎零 IO | `packages/engine` 不读数据库、不发网络请求；参数只经 `ParamStore` 注入 |
| 不静默兜底 | 缺月、过期、越界必须抛 `E1001/E1002/E2002/E2003` 或产出 `warnings`，禁止「找不到就取最近值」 |
| 口径变更必须升版本 | 改公式/费率/参数 → 同时升 `ENGINE_VERSION` 或 `data_version`，并重生成黄金用例 |
| 黄金用例不可手改 | `tests/golden/cases.json` 由 `scripts/generate_golden_cases.py` 内的**独立参考实现**生成，禁止手工编辑期望值 |
| 权限默认拒绝 | 新增端点必须同时在 `services/api/app/policy.py` 声明规则，并补越权用例 |
| 审计不可断裂 | 任何写操作都要落 `audit_log`（哈希链），拒绝类操作落 `outcome=denied` |
| 新增依赖必须可降级 | 任何外部依赖（DB/HTTP/LLM/对象存储）都要定义超时、重试、降级路径，并在 `faults.py` 注册故障类型 + 在 `test_fault_injection.py` 或 `test_data_source_resilience.py` 补「×3 次」断言 |
| 写操作与审计同事务 | 新写接口用 `create_evaluation_atomic` 式事务，不允许「业务成功、审计失败」 |
| 降级不得静默 | 允许继续的降级必须显式标记（响应头 / 产出字段 / 事件日志）；不允许的直接给稳定错误码 + `Retry-After` |

## 3. 修改计算口径的标准流程

1. 改 `packages/engine/src/valuation_engine/`（公式、费率表、校验）；
2. 若涉及参数：改 `data/raw/` 或 `data/quality/dq_waivers.json`，跑 `make data`；
3. 升版本号：`ENGINE_VERSION`（公式变化）与/或 `--data-version`（数据变化）；
4. `make goldens` 重生成黄金用例，**人工抽查 2-3 组的中间量是否合理**；
5. `make check` 全绿；
6. PR 描述里写清：口径变化点、影响范围（哪些成果类型/定价目的结果会变）、回归证据。

## 4. 提交规范

- 提交信息用 Conventional Commits 风格：`feat:`, `fix:`, `data:`, `docs:`, `test:`, `chore:`；
- 每个提交只做一件事，避免「一次提交改公式+改文档+改 CI」；
- 不要提交：`.venv/`、`var/*.db`、真实 Token、生产参数快照中的敏感字段。

## 5. 报告问题

- 计算错误：请附「输入 JSON + 期望值 + 实际值 + 数据版本」四件套（可直接粘 `POST /api/v1/evaluations/calc` 的请求体与响应）；
- 安全问题：见 [SECURITY.md](SECURITY.md)，不要公开提 Issue。

## 6. 行为准则

保持专业与克制：对事不对人，不提交来源不明的第三方代码与数据，不引入与项目目标无关的重型依赖。
