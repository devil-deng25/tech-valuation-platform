# 安全策略（Security Policy）

## 支持的版本

| 版本 | 安全更新 |
|---|---|
| 1.0.x | ✅ |
| 0.5.x | ✅（升级建议） |
| 0.4.x | ⚠️ 仅关键修复（建议升级） |
| < 0.4 | ❌ |

## 报告漏洞

请**不要**通过公开 Issue 报告安全问题。优先使用 GitHub 仓库 **Security → Report a vulnerability**（Private Vulnerability Reporting，已开启）；也可发送邮件至仓库维护者（GitHub 用户名 `devil-deng25`，邮件请走 GitHub 个人主页公开联系方式），并在标题注明 `[SECURITY] valuation-platform`。

我们会在 7 个工作日内确认，修复后在本仓库发布安全公告。请勿在修复发布前公开细节。

## 仓库安全基线（v1.0.0）

- `main` 分支保护：必须通过 PR、14 项必需状态检查且分支保持最新、线性历史（仅 Squash 合并）、禁止 force push / 删除分支、要求解决对话；管理员同样受约束。
- 仓库安全开关：Dependabot alerts 与 Security updates、Private Vulnerability Reporting、Secret scanning 与 Push protection 均已开启。
- 工作流最小权限：`ci.yml`、`security.yml`、`audit-verify.yml` 顶层 `contents: read`；`etl.yml` 仅授予创建 PR/Issue 所需的最小写权限。
- 代码所有者：`.github/CODEOWNERS` 指定维护者负责安全与发布相关路径评审；Dependabot 标签 `dependencies`、`security`、`ci` 已预置。

## 安全工程化（P1-9）

| 防线 | 工具 / 配置 | 触发时机 | 失败策略 |
|---|---|---|---|
| 依赖漏洞 | [`pip-audit`](.github/workflows/security.yml)（OSV / PyPI Advisory） | push main / PR / 每周一定时 | 存在已知漏洞即阻断；确需豁免通过仓库变量 `PIP_AUDIT_IGNORE_VULNS` 显式列出并在下表登记缓解期限 |
| 静态分析 | CodeQL（`security-extended`，Python） | push main / PR / 每周一定时 | 告警进入 GitHub Security → Code scanning |
| 密钥扫描 | gitleaks（全历史 `fetch-depth: 0`） | push main / PR | 发现疑似密钥即失败 |
| 依赖更新 | Dependabot（pip: services/api、packages/engine；github-actions；docker） | 每周一 / 每月 | 自动开 PR，由 CI 全量回归把关 |
| 提示注入红队 | `tests/fixtures/redteam_docs.jsonl`（50 条恶意 × 10 类 + 13 条良性）+ `tests/test_redteam_corpus.py` | CI / security workflow | 任一样本漏检或良性误报即阻断 |

### 漏洞豁免登记表（如使用 `PIP_AUDIT_IGNORE_VULNS`）

| 漏洞 ID | 影响包 | 理由 / 缓解措施 | 复核到期日 |
|---|---|---|---|
| （当前无） | — | — | — |

## 威胁模型（Threat Model，P1-9）

### 1. 保护资产

| 资产 | 说明 | 敏感级别 |
|---|---|---|
| 评估数据与报告 | 专利价值评估结果、报告 HTML/SHA-256、参数版本 | 高（商业机密 / 多租户隔离） |
| 参数库与发布审批单 | `data/clean/params_clean.json`、`param_releases`（含生效窗口、候选报告） | 高（结果正确性根因） |
| 审计日志 | `audit_log` 哈希链、`reflection_log`、`tool_call_log`、告警记录 | 高（合规取证） |
| 身份凭证 | 静态 Token（`VALUATION_TOKENS`）、OIDC/JWT 私钥（由 IdP 持有）、LLM API Key、S3 凭证 | 极高 |
| Agent 运行状态 | `agent_run` / `agent_step` / checkpointer 状态（可触发工具调用） | 中高 |
| 外部文档与抽取结果 | 上传的 `doc_text` 以及 LLM 抽取字段 | 中（不可信输入） |

### 2. 信任边界与攻击面

```
[外部用户/前端] --HTTPS--> [反向代理/WAF] --HTTP--> [FastAPI API (鉴权/RBAC/限流)]
        |                                                   |---> [SQLite / PostgreSQL]（主库 + LangGraph checkpoint）
        |                                                   |---> [Redis]（多 worker 滑动窗口限流）
        |                                                   |---> [本地磁盘 / S3·OSS]（报告对象 + outbox/dead_letter）
        |                                                   |---> [外部 LLM（可选，仅 planner/doc_extract）]
        |                                                   |---> [Prometheus / OTel Collector]
        |--上传文档/表单--> 视为不可信数据（doc_extract / Pydantic extra=forbid）
```

| 攻击面 | 典型威胁 | 现有控制（对应验收 / 模块） | 残余风险与建议 |
|---|---|---|---|
| 认证入口 `/api/v1/*` | 伪造/盗用 Token、过期 JWT、算法降级（`none`/RS→HS 混淆）、角色/租户声明伪造 | 静态 Token 仅 dev；生产强制 `VALUATION_TOKENS`；P1-10 可切换 OIDC/JWT（PyJWT 固定算法白名单、禁止 `none`、校验 `iss/aud/exp/sub`、角色白名单、租户必填、JWKS URL/离线文件、时钟偏移 ≤30s）；`hybrid` 过渡模式 | IdP 配置错误、JWKS 端点被劫持（需 HTTPS + 网络白名单）；建议生产 `oidc` 并启用 mTLS / 短时 token；登录失败审计可接入 SIEM |
| 授权与多租户 | 水平越权（跨租户/跨用户读评估、报告、运行、死信）、垂直越权（analyst 调用 admin 工具） | RBAC 声明式策略矩阵（P1-8 起 6 角色 × 28 权限 + 2 状态规则 = 170 条，默认拒绝）；对象归属与状态维度校验；跨租户统一 404 + `CROSS_TENANT_ACCESS` 告警；死信重放仅 admin 且校验报告租户；工具网关二次鉴权（`E4103`）+ `AUTHZ_DENIED` 告警 + `valuation_authz_denied_total` | 应用层过滤依赖代码正确性：建议 PostgreSQL 叠加 RLS；定期用越权用例与红队回归 |
| Agent 编排与工具调用 | 提示注入诱导 LLM 生成越权计划 / 直接输出数值 / 调用 `param_publish`；参数篡改；跳步 | 工具白名单 + 计划校验器（禁止直接产出数值工具）；LLM 计划必须过 schema 与白名单；网关 8 步固定流程（schema→鉴权→限流→幂等→超时→脱敏→审计）；反思 L1+L2 硬门槛（10 类注入 100% 命中，High 阻断，不落评估/报告）；`tool_call` 全量审计与脱敏参数 | L3 语义复核未启用：新型社会工程话术可能绕过正则；持续补充红队语料（P1-9 ≥50 条）并纳入发布门禁 |
| 外部文档抽取 | 文档内嵌指令、分隔符伪造、超长文本 DoS、低置信字段冒充确定值 | 文档固定标记 `untrusted_document`；10 类注入模式逐行检测并**全量剥离**（不受展示截断限制）；命中转 `RF-L1-009-INJECTION` High 阻断；低置信字段保留原文 + 置信度 0.6；抽取结果只补表单、绝不参与计算 | 正则误报可能导致正常文档被阻断（需人工复核）；解析器未做复杂混淆/多语言语义检测；建议启用 L3 或外部 DLP 预扫 |
| 报告与对象存储 | 恶意 HTML/JS、路径穿越、越权下载、对象被篡改、存储不可用导致丢报告 | Jinja2 自动转义 + 自包含 HTML（无外链）；`report_id` 严格校验（拒绝 `/`、`\`、`..`）；下载需 `report:read*` + 归属校验 + `X-Report-Sha256`；本地或 S3 适配器（P1-10，MinIO/OSS，允许 path-style/自定义端点，超时/失败统一 `OSError`）；上传失败入 outbox，超限转死信 + 告警，admin 可重放 | 对象存储侧需配置服务端加密（SSE-KMS/SSE-S3）、桶策略最小权限与版本化/WORM；当前不提供 PDF 导出 |
| 参数发布与数据供应链 | 未经审批篡改参数、自批自放、错误参数生效、DQ 门禁被绕过 | 参数发布双人复核（创建人自批 409 + 审计 denied + 告警）；生效窗口 `effective_from/until` 校验与自动过期；生效后生成候选 `data_version`，强制 DQ 严格门禁 + 67 条黄金用例重生成对齐 + 差异报告；失败 `gate_failed` 不可撤回/重批；支持撤回（仅 effective）并留审计；ETL 工作流内置发布门禁与 PR 复核清单 | 仓库写权限成员仍可改数据文件（需分支保护 + CODEOWNERS + 必需检查）；建议用 GPG 签名提交与保护 tag |
| 补偿队列与死信 | outbox 积压导致报告不可下载、死信静默丢弃、重放被滥用 | `drain_outbox` 重试（默认 3 次）→ dead_letter；`OUTBOX_DEAD_LETTER` / `OUTBOX_BACKLOG` 告警 + Prometheus Gauge；死信列表与重放（admin only，支持失败保留原因、成功后同步 outbox=done、重复重放 409、审计 `dead_letter.replay`）；重放失败 502 + `DEAD_LETTER_REPLAY_FAILED` 告警 | 当前仅支持 `report_upload` 来源重放；新增任务类型需实现对应幂等重放逻辑 |
| 审计与取证 | 审计记录被删改、哈希链整链重算、归档文件被替换 | 每条审计含 `prev_hash → entry_hash` 哈希链，任何单点篡改可检出（`verify_audit_chain`）；失败写审计 fail-closed（`E4001`）；P1-8 `scripts/audit_archive_verify.py` 定期归档校验（篡改即退出码 1 + failure 报告）；可选 `VALUATION_AUDIT_ANCHOR_HMAC_KEY`（HMAC-SHA256）与 `VALUATION_AUDIT_ARCHIVE_COPY_CMD` 外部锚；`audit-verify.yml` 每周定时 + 手工触发 | **哈希链不是存证**：拥有 DB 写权限者可整链重算。强合规需将归档清单同步至 WORM（S3 Object Lock COMPLIANCE / 一次写入介质）或可信时间戳（RFC 3161 / 区块链存证），并离线保存 HMAC 密钥 |
| 数据存储与备份 | 数据库文件泄露、SQLite 写锁、多 worker 状态不一致、备份未校验 | 生产推荐 PostgreSQL（`VALUATION_DB_URL`）+ `PostgresSaver` 多 worker checkpointer；Redis 滑动窗口限流（不可用时降级内存并计数告警）；故障注入演练 AC-02（含 kill -9 续跑、DB 锁、审计写失败等 21 类）；`pg.py` 参数化查询防注入 | SQLite 适合单机演示；生产需磁盘加密、备份加密与定期恢复演练；Redis 建议 ACL/TLS |
| 可观测性端点 | `/metrics` 泄露内部指标、Token 泄露到日志、高基数标签耗尽内存 | `/metrics` 支持 `VALUATION_METRICS_TOKEN`（Bearer / X-Metrics-Token）保护，建议内网暴露；路由标签使用模板（`/__unmatched__` 聚合）防高基数；工具参数脱敏后入库/审计；OTel 响应头 `X-Trace-Id` 仅 32 位 trace-id，不含敏感载荷 | 默认未设置 Metrics Token 时不要直接暴露公网；Grafana/Prometheus 自身需鉴权与网络隔离 |
| 供应链与 CI | 恶意依赖版本、GitHub Actions 被投毒、密钥误提交 | Dependabot（pip/actions/docker）+ pip-audit + CodeQL + gitleaks；CI 按最小权限声明 `permissions`；测试覆盖 67 黄金用例 + 红队语料；私有依赖不得进入流水线 | Actions 建议按 SHA 固定版本（Dependabot 辅助升级）；生产发布启用 environments 审批与 artifact 签名 |

### 3. STRIDE 摘要

| 威胁 | 典型场景 | 主要缓解 |
|---|---|---|
| **S**poofing | 伪造 JWT / 盗用 token | OIDC 签名+iss/aud/exp 校验、算法白名单、生产禁用默认 Token、短时凭证 + IdP |
| **T**ampering | 改审计、改参数、改报告对象 | 审计哈希链 + 归档校验 + HMAC/WORM 外部锚；参数双人复核 + 候选门禁 + 撤回留痕；报告 SHA-256 校验与内容自包含 |
| **R**epudiation | 否认执行过高风险动作（重放死信、发布参数、越权调用） | `audit_log` + `alert_log` + `tool_call_log` 记录 actor/request_id/trace_id；发布/撤回/重放均写 success/denied 审计 |
| **I**nformation disclosure | 跨租户读报告/运行、提示词注入外泄、指标泄露 | 租户过滤 + 404 掩蔽 + 越权告警；注入检测/净化/阻断；工具参数脱敏；`/metrics` Token 与内网暴露 |
| **D**enial of service | 限流绕过、工具慢调用、LLM 超时、告警通道挂起 | 滑动窗口限流（Redis/内存降级）；工具/LLM 超时 + 重试 + 熔断回退；`max_steps` 防循环；告警异步不阻塞；`calc_slow_ms`/故障演练验证降级 |
| **E**levation of privilege | analyst 调 `param_publish` 或 `dead_letter:replay`；死信跨租户重放 | 声明式 RBAC 默认拒绝 + 网关二次鉴权 + 权限矩阵回归；死信重放仅 admin 且校验租户 + 审计/告警 |

### 4. 生产上线安全清单

- [ ] `VALUATION_ENV=prod`（禁用内置 Token 与故障注入后门）。
- [ ] 认证：优先 `VALUATION_AUTH_MODE=oidc` + 企业 IdP（HTTPS JWKS 或离线 JWKS + 密钥轮换）；过渡期用 `hybrid`，并配置 `VALUATION_TOKENS` 轮换计划；禁止 `none` 算法。
- [ ] 权限：按岗位分配角色（`analyst` / `reviewer` / `approver` / `auditor` / `admin`），管理员账号双人保管；定期 review 权限矩阵与发布单审计。
- [ ] 存储：PostgreSQL + TLS + 备份加密/恢复演练；S3/OSS 启用 SSE 与最小权限桶策略、服务端版本化；`VALUATION_OBJECT_STORE=s3` 并完成 MinIO 兼容回归。
- [ ] 审计：定期执行 `scripts/audit_archive_verify.py --require-nonempty --external-copy`，配置 HMAC 密钥与 WORM/可信时间戳外部锚；归档清单与 failure 报告长期保留。
- [ ] 观测：`/metrics` 仅内网或配置 `VALUATION_METRICS_TOKEN`；加载 `deploy/prometheus/alerts.yml`，接入告警通道；`VALUATION_OTEL_ENABLED=1` 并将 trace 关联至日志/审计 `request_id`。
- [ ] 输入与输出：反向代理层 TLS/HSTS + WAF + 请求体大小限制；报告下载响应头 `X-Report-Sha256`；外部文档始终按不可信数据处理。
- [ ] 供应链：分支保护 + 必需检查（CI、Security、AC-02/03/06）；Dependabot PR 必须过全量回归；记录并到期复核任何 `PIP_AUDIT_IGNORE_VULNS` 豁免。

## 部署侧必读（默认配置的安全边界）

本仓库默认面向**本地开发与 CI**，直接暴露公网前必须完成以下替换：

| 风险点 | 默认行为 | 生产要求 |
|---|---|---|
| 认证令牌 | 内置 8 个 `dev-*-token` 演示凭证 | 设置 `VALUATION_ENV=prod` 并注入 `VALUATION_TOKENS`；此时内置 Token 被禁用，缺失即启动失败（fail-fast） |
| 认证方式 | 静态 Bearer Token（`VALUATION_AUTH_MODE=token`） | 接入企业 SSO：`VALUATION_AUTH_MODE=oidc`（`VALUATION_OIDC_ISSUER/AUDIENCE/JWKS_URL`），或过渡期 `hybrid`；角色/租户声明可映射；Token 走密钥管理服务并定期轮换 |
| 存储 | SQLite（WAL，单机） | PostgreSQL + 只读副本；审计表单独归档、开启 WAL 归档与异地备份；多 worker 使用 `VALUATION_CHECKPOINT_BACKEND=postgres`（`VALUATION_CHECKPOINT_DSN`） |
| 限流 | 单进程内存滑动窗口 | 多 worker/多实例设置 `VALUATION_REDIS_URL` 共享 Redis 滑动窗口；Redis 不可用时自动降级内存并触发 `valuation_rate_limit_degraded_total` 告警 |
| 多租户隔离 | 应用层 `tenant_id` 过滤 + 404 掩蔽 | 叠加数据库行级安全（RLS），审计跨租户访问（`CROSS_TENANT_ACCESS` 告警） |
| 告警 | 结构化日志 `SECURITY_ALERT` | 配 `VALUATION_ALERT_WEBHOOK` 或接入 SIEM / IM 机器人；加载 Prometheus 告警规则 |
| 传输 | HTTP | 反向代理终结 TLS，强制 HSTS |
| 输入 | Pydantic `extra=forbid` + 文本去标签限长 | 网关层追加 WAF 与请求体大小限制 |
| 故障注入开关 | `VALUATION_FAULTS` 仅 dev/staging/CI 生效；`VALUATION_ENV=prod` 下设置即拒绝启动 | 保持 `VALUATION_ENV=prod`；演练只在独立预发环境做 |
| 降级响应 | 统一错误码 `E3001/E3002/E4001/E4002` + `Retry-After`，不透出堆栈/路径/SQL | 反向代理层不要回显上游内部错误页 |
| 文档抽取 / 提示注入 | `doc_extract.py` 检测 10 类注入话术 → 命中行**全量剥离**；反思命中 `RF-L1-009-INJECTION` High → 阻断，不落评估/报告；抽取结果不确认时置信度 0.6、保留原文；红队语料 50 恶意 + 13 良性随 CI 回归 | 对外部文档保持「不可信数据」定位；如启用外部 LLM，限制其输出只影响抽取字段、绝不参与数值计算 |
| LLM 接入 | 未配置 `VALUATION_LLM_URL` 时零外部依赖；配置后仅用于规划/抽取，超时/5xx/非法 JSON → 模板回退 + `LLM_FALLBACK` 告警；API Key 仅从环境变量读取 | 密钥走密钥管理服务；出网走白名单；关注 `valuation_llm_fallbacks_total` 告警 |
| 参数发布 | 双人复核：创建人自批 409 `SELF_APPROVAL_FORBIDDEN` + 审计 denied + 告警；生效后候选门禁（DQ 严格 + 黄金用例对齐 + 差异报告）+ 生效窗口/撤回；终态留痕 | 审批主体与发布主体岗位分离；定期复核发布单审计与候选差异报告 |
| 报告渲染 | Jinja2 自动转义 + 仅渲染确定性数值/白名单字段；报告下载需 `report:read*` 且校验归属；响应带 `X-Report-Sha256` | 如需 PDF 导出，限制 HTML 内外部资源加载（本实现输出自包含 HTML） |
| 报告对象存储 | 本地目录（P1-10 起可切换 `VALUATION_OBJECT_STORE=s3`）；写失败走 outbox 重试，超 3 次进 dead-letter + 告警；admin 可 `POST /api/v1/dead-letters/{id}/replay` 重放并审计 | S3/OSS + 服务端加密 + 桶策略最小权限 + 版本化/WORM；对 MinIO 做 F20 补偿回归 |
| 死信重放 | 仅 admin（`dead_letter:replay`）；校验报告租户；失败返回 502 保留死信与原因并告警；成功同步 outbox=done 并写 `dead_letter.replay` 审计 | 重放前确认下游恢复；定期检查 outbox/dead-letter 指标与告警 |
| 审计归档 | `scripts/audit_archive_verify.py`（哈希链校验 + 清单 SHA-256 + 可选 HMAC/外部复制）；`audit-verify.yml` 每周定时（未配 `VALUATION_AUDIT_DB_URL` 时仅跑自检） | 配置 `VALUATION_AUDIT_ANCHOR_HMAC_KEY`、`VALUATION_AUDIT_ARCHIVE_COPY_CMD` 到 WORM/时间戳服务；归档与失败报告长期留存并异地备份 |
| 可观测性 | `/metrics` 默认内网免鉴权；OTel 默认关闭 | 设置 `VALUATION_METRICS_TOKEN` 或网络隔离；启用 OTel 并配置 Collector；部署 Prometheus 告警规则与 Grafana 看板（`deploy/`） |

## 已知设计取舍

- **审计哈希链不是存证**：`prev_hash → entry_hash` 能发现篡改，但无法阻止有数据库写权限的人整链重算。P1-8 已提供归档校验脚本、HMAC 锚与外部复制钩子；强合规需外接 WORM 存储（S3 Object Lock）或 RFC 3161 可信时间戳。
- **OIDC 以 JWT 校验为核心**：P1-10 采用无状态 Bearer JWT + JWKS（URL 或离线文件），不包含浏览器登录重定向与会话 Cookie；前端/网关注入 Authorization 头即可对接企业 IdP。
- **报告渲染为自包含 HTML**：Jinja2 自动转义 + 无外部资源，当前不提供 PDF 导出；若引入 PDF/浏览器打印，需额外限制外链与 SSRF。
- **参数文件为仓内文件**：生产应通过参数发布审批流 + 定时 ETL PR 流程更新（见 `docs/DATA_GOVERNANCE.md`），不直接在容器内改文件；候选门禁失败不生效。
- **反思 L3（LLM 语义复核）未启用**：当前 L1 规则 + L2 交叉校验为硬门槛；语义级绕过依赖规则覆盖，需持续补充规则与红队语料（`tests/fixtures/redteam_docs.jsonl`）。
- **对象存储重放范围**：当前死信重放支持 `outbox:report_upload`；新增异步任务类型需提供对应的幂等重放处理器与测试。