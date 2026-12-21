# 安全策略（Security Policy）

## 支持的版本

| 版本 | 安全更新 |
|---|---|
| 0.4.x | ✅ |
| 0.3.x | ✅（升级建议） |
| < 0.3 | ❌ |

## 报告漏洞

请**不要**通过公开 Issue 报告安全问题。发送邮件至仓库维护者（GitHub 用户名 `devil-deng25`，邮件请走 GitHub 个人主页公开联系方式），并在标题注明 `[SECURITY] valuation-platform`。

我们会在 7 个工作日内确认，修复后在本仓库发布安全公告。请勿在修复发布前公开细节。

## 部署侧必读（默认配置的安全边界）

本仓库默认面向**本地开发与 CI**，直接暴露公网前必须完成以下替换：

| 风险点 | 默认行为 | 生产要求 |
|---|---|---|
| 认证 Token | 内置 6 个 `dev-*-token` 演示凭证 | 设置 `VALUATION_ENV=prod` 并注入 `VALUATION_TOKENS`；此时内置 Token 被禁用，缺失即启动失败（fail-fast） |
| 认证方式 | 静态 Bearer Token | 接入企业 SSO / OAuth2 / mTLS，Token 走密钥管理服务，定期轮换 |
| 存储 | SQLite（WAL，单机） | PostgreSQL + 只读副本；审计表单独归档、开启 WAL 归档与异地备份 |
| 多租户隔离 | 应用层 `tenant_id` 过滤 + 404 掩蔽 | 叠加数据库行级安全（RLS），审计跨租户访问 |
| 告警 | 结构化日志 `SECURITY_ALERT` | 配 `VALUATION_ALERT_WEBHOOK` 或接入 SIEM / IM 机器人 |
| 传输 | HTTP | 反向代理终结 TLS，强制 HSTS |
| 输入 | Pydantic `extra=forbid` + 文本去标签限长 | 网关层追加 WAF 与请求体大小限制 |
| 故障注入开关 | `VALUATION_FAULTS` 仅 dev/staging/CI 生效；`VALUATION_ENV=prod` 下设置即拒绝启动 | 保持 `VALUATION_ENV=prod`；演练只在独立预发环境做 |
| 降级响应 | 统一错误码 `E3001/E3002/E4001/E4002` + `Retry-After`，不透出堆栈/路径/SQL | 反向代理层不要回显上游内部错误页 |
| 文档抽取 / 提示注入 | `doc_extract.py` 检测 10 类注入话术 → 命中行剥离；反思命中 `RF-L1-009-INJECTION` High → 阻断，不落评估/报告；抽取结果不确认时置信度 0.6、保留原文 | 对外部文档保持「不可信数据」定位；如启用外部 LLM，限制其输出只影响抽取字段、绝不参与数值计算 |
| LLM 接入 | 未配置 `VALUATION_LLM_URL` 时零外部依赖；配置后仅用于规划/抽取，超时/5xx/非法 JSON → 模板回退 + `LLM_FALLBACK` 告警；API Key 仅从环境变量读取 | 密钥走密钥管理服务；出网走白名单 |
| 参数发布 | 双人复核：创建人自批 409 `SELF_APPROVAL_FORBIDDEN` + 审计 denied + 告警；终态不可逆 | 审批主体与发布主体岗位分离；定期复核发布单审计 |
| 报告渲染 | Jinja2 自动转义 + 仅渲染确定性数值/白名单字段；报告下载需 `report:read*` 且校验归属；响应带 `X-Report-Sha256` | 如需 PDF 导出，限制 HTML 内外部资源加载（本实现输出自包含 HTML） |
| 报告对象存储 | 本地目录（按报告 id 生成路径）；写失败走 outbox 重试，超 3 次进 dead-letter | 替换为 S3/OSS + 服务端加密 + 桶策略最小权限 |

## 已知设计取舍

- **审计哈希链不是存证**：`prev_hash → entry_hash` 能发现篡改，但无法阻止有数据库写权限的人整链重算。需要强存证请外接 WORM 存储或可信时间戳。
- **报告渲染为自包含 HTML**：Jinja2 自动转义 + 无外部资源，当前不提供 PDF 导出；若引入 PDF/浏览器打印，需额外限制外链与 SSRF。
- **参数文件为仓内文件**：生产应通过参数发布审批流 + 定时 ETL PR 流程更新（见 `docs/DATA_GOVERNANCE.md`），不直接在容器内改文件。
- **反思 L3（LLM 语义复核）未启用**：当前 L1 规则 + L2 交叉校验为硬门槛；语义级绕过依赖规则覆盖，需持续补充规则与回归用例。
