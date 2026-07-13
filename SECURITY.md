# Security Policy

## 支持范围

安全修复优先应用于最新版本。Codex 本地格式发生变化时，旧版本可能只返回“暂不支持”。

## 报告安全问题

优先使用 GitHub 仓库的 **Security → Report a vulnerability** 私密报告入口。若该入口尚未启用，请只创建一条不含敏感细节的 Issue，请求维护者提供私密沟通方式。

不要在 Issue、Pull Request 或附件中提交：

- `state_*.sqlite`、`codex-dev.db`、`.codex-global-state.json`；
- rollout、原始日志、备份、截图或导出的真实对话；
- Token、Cookie、账号信息、本机路径、设备 ID 或代理配置。

请尽量使用人工生成的最小复现数据，说明工具版本、Codex 版本、Windows 版本、预期结果和实际状态。
