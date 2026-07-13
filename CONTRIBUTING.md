# Contributing

欢迎提交问题和改进。请遵守以下边界：

- 不要上传真实 Codex 对话、数据库、rollout、日志、配置、备份、截图或本机路径。
- 测试只能使用人工生成数据；新增修复必须先有只读诊断和失败关闭测试。
- 普通用户流程保持简短，低层格式和排障细节放在 `docs/`。
- 不要新增关闭防火墙、默认提权、`danger-full-access` 或静默降低隔离的方案。

提交前运行：

```powershell
python -B -m unittest discover -s tests -v
powershell -NoProfile -ExecutionPolicy Bypass -File .\tests\validate_powershell.ps1
```

建议将行为修改、测试和文档分成可审阅的提交；Pull Request 说明应包含风险、回滚方式和合成测试覆盖。
