# 科技成果智能评估平台（Tech Valuation Platform）

[![CI](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/devil-deng25/tech-valuation-platform/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![version](https://img.shields.io/badge/version-1.0.0-informational.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg)](pyproject.toml)
[![tests](https://img.shields.io/badge/tests-436%20passed%20%7C%205%20skipped-brightgreen.svg)](tests)

> **面向科技成果转化场景的 AI 评估与 Agent 平台**：把“能算的网页”升级为“**算得对、可追溯、可审计、可被 Agent 安全调用、可上线运行**”的评估产品。
>
> 产品层：科技成果评估工作台（成本法测算 + Agent 编排 + 反思护栏 + 报告）；平台层：企业级受控 AI Agent 运行时（工具网关 / 检查点续跑 / 审计 / 权限 / 可观测 / 多 worker）。

**作品集导航**：[3 分钟产品总览](docs/PRODUCT_OVERVIEW.md) ｜ [项目案例](docs/CASE_STUDY.md) ｜ [演示脚本](docs/DEMO_SCRIPT.md) ｜ [我的贡献与边界](docs/MY_CONTRIBUTION.md) ｜ [English README](README.en.md) ｜ [工程细节](docs/ENGINEERING.md)

---

## 一、它解决什么问题

科技成果（专利、技术秘密、软件著作权等）在**转让、许可、作价投资、融资授信**前，需要回答一个看似简单、实际很专业的问题：**这项技术值多少钱、口径是什么、能不能复核？**

传统做法往往依赖单文件计算表或专家经验，存在几个痛点：

- **口径不统一**：同一成果在不同人手里，参数版本、折现/衰减规则、费用计算可能不一致；
- **过程不可追溯**：只看到最终估值，看不到中间量、公式、参数快照和数据血缘；
- **AI 不敢直接用**：让大模型直接“估个数”不可审计、不可回归，出错也无法拦截；
- **难以服务化**：单机网页工具无法做权限、审计、并发、监控和多 worker 部署；
- **难交付**：从“一个工具”到“客户能上线使用的一套方案”，缺部署、验收、培训和运维闭环。

**这个项目就是围绕上述问题做的产品化与工程化落地**：确定性计算负责“算得对”，AI Agent 负责“把流程串起来”，反思护栏负责“出错能拦住”，审计与权限负责“每一步可查”，多 worker 与可观测负责“能上线运行”。

### 目标用户与场景

| 角色 | 典型场景 | 核心诉求 |
|---|---|---|
| 技术经理人 / 评估师 | 成果转让、许可、作价投资前的成本法测算 | 口径一致、过程可复核、报告可追溯 |
| 科技企业 / 高校院所 | 技术秘密、专利、软件著作权评估 | 快速出草稿、知道缺什么材料 |
| 金融机构 / 园区 | 授信、质押、政策申报前的价值参考 | 参数版本清晰、审计留痕、风险可解释 |
| 平台管理员 / 审计 | 权限、参数发布、审计归档、异常处理 | 最小权限、全链路审计、可观测 |

> 以上角色与流程基于作者在技术转移/科技金融一线业务经验整理，尚未开展正式外部用户访谈；业务指标为待试点验证项，详见 [PRODUCT_OVERVIEW.md](docs/PRODUCT_OVERVIEW.md)。

---

## 二、产品截图与演示

| 评估工作台 | Agent 执行与评估结果 |
|---|---|
| ![评估工作台](assets/screenshots/01_workbench.png) | ![Agent 执行与结果](assets/screenshots/02_agent_result.png) |
| **风险拦截（High 一票否决）** | **评估报告草稿** |
| ![反思拦截](assets/screenshots/03_reflection_blocked.png) | ![评估报告](assets/screenshots/04_report.png) |

- **演示视频**：[`assets/demo/tech-valuation-platform-demo.mp4`](assets/demo/tech-valuation-platform-demo.mp4)（由真实运行截图制作的 60 秒演示；完整 2–3 分钟录屏脚本见 [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)）
- **本地体验**：`make setup && make api` 后打开 `http://127.0.0.1:8000/ui/`（默认演示 Token：`dev-analyst-token`）

---

## 三、核心能力（产品视角）

| 能力 | 用户价值 | 实现位置 |
|---|---|---|
| **确定性计算引擎** | 覆盖 3 类取得方式 × 3 类定价目的 × 7 类成果；纯函数、零 IO、全程 `Decimal`；返回全部中间量与公式步骤，算得对、可复核 | `packages/engine/`、`tests/golden/` |
| **数据治理闭环** | 原始参数 → 勘误 → 质量检查（DQ）→ 清洁参数，带版本、血缘与发布门禁；LPR 错值可追溯修正，历史测算可重放 | `scripts/`、`data/`、`docs/DATA_GOVERNANCE.md` |
| **受控 Agent 编排** | Plan-and-Solve → ReAct 工具调用 → 反思 → 报告；支持检查点续跑、熔断、工具鉴权/限流/超时/审计 | `services/api/app/orchestrator.py`、`planner.py`、`gateway.py` |
| **反思护栏（L1 + L2）** | 规则与交叉校验做硬门槛；High 一票否决、可重试 ≤2 次、仍失败转人工；不让“看似合理”的错误出报告 | `services/api/app/reflection.py`、`docs/AC03_REFLECTION.md` |
| **企业级服务与安全** | 29 个 API、170 条权限矩阵、哈希链审计、幂等、OIDC/JWT、S3/MinIO、多 worker、Prometheus/OTel/Grafana | `services/api/`、`deploy/`、`docs/API.md` |
| **可交付与验收** | `make check` 一键跑 lint + 数据门禁 + 全量测试；故障注入、反思演练、E2E、压测全部可复现 | `Makefile`、`scripts/`、`var/` |

### 关键设计取舍

1. **数值计算永远交给确定性引擎，LLM 不参与估值计算**：LLM 只做规划、抽取和报告，外部模型不可用时自动回退模板计划。
2. **反思以规则为主，不依赖 LLM 自评**：L1 规则 + L2 交叉校验可回归、可解释；L3 语义复核是可选增强，当前未启用。
3. **先企业上线硬化，再做 v1.0 治理基线**：v0.5 做多 worker/参数发布门禁/可观测/审计归档/安全/OIDC/S3，v1.0 做分支保护、必需检查、依赖安全与发布流程。
4. **诚实标注边界**：报告为草稿态、不构成资产评估/法律意见；文档抽取默认启发式适配器；业务侧指标需真实试点验证。

---

## 四、验收结果

| 验收项 | 结果 | 证据 |
|---|---|---|
| 黄金用例（AC-01） | **67/67 对齐**（评估值 + 定价 + 全部中间步骤） | `tests/golden/cases.json` |
| 反思拦截（AC-03） | **30/30 命中（100%）**，误报 1/63 = 1.59% | `var/ac03_result.json`、[docs/AC03_REFLECTION.md](docs/AC03_REFLECTION.md) |
| 故障注入与降级（AC-02） | **30 类 × 3 次 = 90/90 按预期降级** | `var/ac02_result.json`、[docs/AC02_FAULT_INJECTION.md](docs/AC02_FAULT_INJECTION.md) |
| 性能（AC-05） | 50 并发 × 500 次，错误率 0%，服务端 **P95 2.25ms** | `var/perf_ac05_result.json` |
| 端到端（AC-06） | **20/20 通过**，E2E P95 155.8ms | `var/ac06_result.json`、[docs/AC06_E2E.md](docs/AC06_E2E.md) |
| 自动化测试 | **436 passed / 5 skipped** | `make test` / CI |
| 权限矩阵（AC-04） | 170 条规则，越权 100% 拒绝 + 审计 + 告警 | `services/api/app/policy.py` |
| 安全与仓库治理 | CI + CodeQL + pip-audit + gitleaks + Dependabot + Secret scanning | `.github/workflows/`、[SECURITY.md](SECURITY.md) |

> 口径：67/67、30/30、90/90、P95、436 tests 为本仓库 CI/验收脚本实测的**工程指标**；业务侧效果指标（评估耗时、人工复核率、报告一次通过率等）尚未试点，不在此处虚构。

---

## 五、快速开始

```bash
git clone https://github.com/devil-deng25/tech-valuation-platform.git
cd tech-valuation-platform
make setup     # 建 venv、装 engine + api + 开发依赖
make check     # ruff + 数据层重放 + 全量 pytest
make api       # http://127.0.0.1:8000/docs；前端 http://127.0.0.1:8000/ui/
```

默认演示 Token：`dev-analyst-token`（仅本地/CI；生产必须注入 `VALUATION_TOKENS` 或接入 OIDC，否则拒绝启动）。

调一次确定性计算：

```bash
export VALUATION_TOKEN=dev-analyst-token  # 本地演示 Token
curl -s localhost:8000/api/v1/evaluations/calc \
  -H "Authorization: Bearer $VALUATION_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"某固态电池正极材料技术","achievement_type":"发明专利","acquisition_way":"自主研发",
       "transaction_purpose":"转让实施一次性定价","base_date":"2026-07","apply_date":"2024-05",
       "start_date":"2023-03","end_date":"2025-10","life_years":20,
       "rd_expense":"560","material_cost":"40","travel_cost":"20","other_cost":"20",
       "staff_total":"260","items_count":4,"implementation_times":4}'
# eval_value = "1081.700642" 万元
```

容器部署：`docker compose up --build`；可选 `--profile obs` 启动 Prometheus + Grafana。更多接口与架构见下方文档导航。

---

## 六、文档导航

| 类别 | 文档 | 适合谁 |
|---|---|---|
| 产品 | [3 分钟产品总览](docs/PRODUCT_OVERVIEW.md) · [项目案例](docs/CASE_STUDY.md) · [演示脚本](docs/DEMO_SCRIPT.md) · [English Brief](docs/PROJECT_BRIEF_EN.md) | 招聘方 / 面试官 / 客户 |
| 个人 | [我的贡献与边界](docs/MY_CONTRIBUTION.md) · [English README](README.en.md) | 面试官 / 协作方 |
| 工程 | [工程细节与验收档案](docs/ENGINEERING.md) · [架构](docs/ARCHITECTURE.md) · [API](docs/API.md) · [数据治理](docs/DATA_GOVERNANCE.md) · [可观测性](docs/OBSERVABILITY.md) | 工程师 / 技术面试 |
| 验收 | [AC-02 故障注入](docs/AC02_FAULT_INJECTION.md) · [AC-03 反思](docs/AC03_REFLECTION.md) · [AC-06 E2E](docs/AC06_E2E.md) | 质量 / 技术评审 |
| 治理 | [安全](SECURITY.md) · [贡献指南](CONTRIBUTING.md) · [更新日志](CHANGELOG.md) · [许可](LICENSE) | 维护者 / 安全评审 |

---

## 七、目录结构（简版）

```
tech-valuation-platform/
├── packages/engine/        # 确定性计算内核（纯函数 / Decimal / 可追溯中间量）
├── services/api/           # FastAPI 服务 + Agent 编排 + 反思 + 报告 + 静态前端
├── scripts/                # 数据治理、黄金用例、故障注入、反思演练、E2E、压测
├── data/                   # raw / quality / clean（带版本与血缘）
├── tests/                  # 436 项测试、67 组黄金用例、红队语料
├── docs/                   # 产品/架构/数据/验收文档
├── assets/screenshots/     # 真实运行截图
├── assets/demo/            # 演示视频
└── deploy/                 # Prometheus / Grafana / docker compose
```

---

## 八、边界与诚实声明

1. 本平台输出为**评估报告草稿**，不构成资产评估、审计、交易定价或法律意见；真实交易/国资备案等场景须由有资质机构与业务人员复核。
2. 外部 LLM 仅用于规划与抽取，**不参与数值计算**；LLM 不可用时自动回退模板计划。
3. 反思为 L1 规则 + L2 交叉校验，L3 语义复核暂未启用；文档抽取默认启发式适配器。
4. 演示 Token、SQLite、本地存储仅用于本地/CI；生产需注入 Token/OIDC、PostgreSQL、S3/OSS 与 TLS。
5. 业务侧指标（评估周期、人工复核率、报告一次通过率等）为**待试点验证**，不在仓库中宣称已实现。
6. 完整限制与参数来源说明见 [工程细节第 8 节](docs/ENGINEERING.md)。

---

## 九、个人贡献与 AI 协作说明

本项目为作者的个人作品集项目，产品定义、业务口径、规则与验收由作者主导，工程实现借助 AI 编程工具协作完成；详细分工、可核验产出与面试口径见 [docs/MY_CONTRIBUTION.md](docs/MY_CONTRIBUTION.md)。仓库的 commit 历史、CI 记录与验收留档可用于交叉验证。

## 十、许可

[MIT](LICENSE) © 2026 devil-deng25
