# 安全策略（Security Policy）

## 支持的版本

| 版本 | 安全更新 |
|---|---|
| 0.2.x | ✅ |
| < 0.2 | ❌ |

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

## 已知设计取舍

- **审计哈希链不是存证**：`prev_hash → entry_hash` 能发现篡改，但无法阻止有数据库写权限的人整链重算。需要强存证请外接 WORM 存储或可信时间戳。
- **报告渲染未实现**：当前无 HTML/PDF 渲染，故无对应模板注入面；接入渲染时请对全部输出做转义。
- **参数文件为仓内文件**：生产应改为带审批流的发布流程（见 `docs/DATA_GOVERNANCE.md`），不直接在容器内改文件。
