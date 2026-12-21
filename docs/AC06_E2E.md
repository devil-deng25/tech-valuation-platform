# AC-06 端到端演练报告（真实浏览器 · 纯表单 + 报告渲染路径）

> 验收口径（规划文档 §11.2.4）：用户侧端到端耗时 **< 60s**（从打开页面、提交表单到拿到可下载报告草稿）。
> 本仓库首期落地「**纯表单 + 报告渲染**」路径，内控目标 **P95 ≤ 10s**；文档抽取（OCR / 上传合同）作为可选适配器，不进入本路径。
>
> 结论：**20/20 轮全部通过，端到端 P50 = 106.6 ms、P95 = 155.8 ms、最大 303.7 ms**（AC-06 上限 60s，纯表单内控 10s 均大幅满足）；阻断路径 UI 检查通过（旧指数 → `blocked` + `RF-L1-010-STALE` + 隐藏下载链接）。

## 1. 怎么复现

```bash
python scripts/e2e_ac06.py --trials 20          # 真实 uvicorn 子进程 + Playwright Chromium，产出 var/ac06_result.json
python scripts/e2e_ac06.py --trials 3 --headed  # 调试：显示浏览器窗口
```

- 演练脚本：`scripts/e2e_ac06.py`；结果留档：`var/ac06_result.json`
- 首次需安装浏览器：`python -m playwright install chromium`（CI 用 `playwright install --with-deps chromium`）
- 前端由 FastAPI 直接托管：`GET /` → 重定向 `/ui/`（静态文件 `services/api/static/{index.html,app.js,styles.css}`，零构建、零外部依赖、无 CDN）

## 2. 端到端链路

```
浏览器 /ui/ ──POST /api/v1/agent/runs──▶ FastAPI
                                          └─ LangGraph: planner → executor ⇄ tools(gateway) → critic(L1+L2) → report
                                          ├─ evaluate（评估记录，幂等键 agent:{run_id}）
                                          └─ report_render（Jinja2 模板 → reports 表 + var/reports/{id}.html + sha256）
浏览器 ◀── 响应摘要（eval_value / report_download_url / findings / steps / phase_ms）
        └─「下载报告草稿（HTML）」GET /api/v1/reports/{id}/download（响应头 X-Report-Sha256，可校验完整性）
```

- 纯表单路径共 7 个执行步骤：`planner(seq=0)` + `input_validate → param_query → valuation_calc → reflect_check → eval_create → report_render`；
- 前端所有动态文本用 `textContent` 写入（无 `innerHTML`，避免 XSS）；访问令牌从输入框读取并只放 `Authorization` 头。

## 3. 每轮断言与结果（20 轮）

| 断言 | 说明 | 20 轮结果 |
|---|---|---|
| 状态徽标 `succeeded` | Agent 运行终态成功 | ✅ 20/20 |
| 评估值与黄金一致 | `eval-value == 1093.672188`（G01） | ✅ 20/20 |
| 报告下载链接可见且可下载 | `GET /api/v1/reports/{id}/download` → 200，`X-Report-Sha256` 为 64 位 hex，HTML 正文 6 KB+ | ✅ 20/20 |
| 步骤表 ≥ 6 行 | planner + 6 个工具步骤均展示（工具名 / 状态 / 耗时 / Thought） | ✅ 20/20（实测 7 行） |
| 测算步骤表非空 | 从评估记录回填 20 个测算步骤（标签 / 公式 / 数值 / 单位） | ✅ 20/20 |
| 阶段耗时分解非空 | planner / executor / tools / critic 各阶段耗时可见 | ✅ 20/20 |
| 无 High 发现 | 正常路径不得被反思误判 | ✅ 20/20 |
| 无页面 JS 错误 | `pageerror` 监听为空 | ✅ 0 条 |

## 4. 耗时分解

| 指标 | 值 |
|---|---|
| 端到端（点击提交 → 页面出现可下载报告链接）P50 / P95 / max | **106.6 ms / 155.8 ms / 303.7 ms** |
| 浏览器内 UI 侧（`performance.now()` 差值）P50 / P95 | 67.2 ms / 101.9 ms |
| 服务端单次运行 `latency_ms`（典型） | ~150 ms（phase：planner ~10 ms，tools ~98 ms，critic <1 ms） |
| AC-06 上限 / 纯表单内控目标 | 60 000 ms / 10 000 ms |

## 5. UI 阻断路径（反例检查）

把表单「评估基准日」改为 `2026-12`（晚于参数最新生效月 2026-07）后提交：
- 状态徽标 → `blocked`；阻断提示框显示反思阻断原因；
- 报告下载链接隐藏；
- 发现表出现 `RF-L1-010-STALE`（High）。

## 6. 文档抽取可选适配器

`doc_text` 字段（`POST /api/v1/agent/runs` 的请求体，不依赖任何 OCR 外部服务）可触发前置 `doc_extract` 步骤：
- 支持从合同/立项文本中抽取缺失的成本项（带置信度）；
- 命中 10 类提示注入模式之一 → `RF-L1-009-INJECTION`（High，`escalate_human`）→ 阻断；
- 该路径不计入「纯表单 ≤10s」口径，由 M1 单测与 AC-03 用例覆盖。