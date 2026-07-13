# 双端对话记录修复器（Codex Thread Doctor）

一个面向 Windows 的非官方 Codex 辅助工具，处理两类本地问题：手机 Remote 任务已经保存到电脑却没有出现在桌面端，以及普通任务反复触发 Codex 沙箱 UAC。

> 本项目不是 OpenAI 官方项目，也未获得 OpenAI 授权。它实验性读取 Codex Desktop 的本地派生数据格式；Codex 更新后可能需要同步适配。

## 使用

1. 从 GitHub Release 下载 `codex-thread-doctor.exe`；它免安装，也不会主动申请管理员权限。
2. 双击运行，等待窗口显示“正常、需要注意、可修复、暂不支持、检查失败”中的一种状态。
3. 若显示“可修复”，先完全退出 Codex，再点一次“立即修复”；完成后重新打开 Codex。

[中文使用指南](docs/zh-CN/使用指南.md)

## 它会做什么

- 只读检查已落地会话与桌面派生索引是否一致。
- 能安全修复时，先生成带 SHA-256 校验的本地备份，再原子更新并复检。
- 识别 `network_proxy`、动态端口与重复 sandbox setup 同时出现的 UAC 冲突，只关闭有明确证据的实验性代理。
- 导出不含对话正文、本机路径和稳定标识符的诊断报告。

只读检查就是本项目的 dry run：GUI 打开后的首次检查、`audit` 和 `diagnose-uac` 都不会修改文件。

## 它不会做什么

- 不合并、改写或伪造聊天正文。
- 手机任务没有生成本地 state/rollout 时，不会伪造线程。
- 不关闭防火墙，不启用 `danger-full-access`，不自动降低沙箱隔离。
- 不联网上传对话、数据库、路径、日志或诊断数据。

## Release 文件

- `codex-thread-doctor.exe`：普通用户使用的图形界面版本。
- `codex-thread-doctor-cli.exe`：高级用户和自动化使用的命令行版本。
- `SHA256SUMS.txt`：两个 EXE 的 SHA-256。
- `install.ps1` / `uninstall.ps1`：可选后台监控；普通用户不需要安装。

## 开发

要求 Windows 10/11 和 Python 3.11+；运行时代码只使用 Python 标准库。

```powershell
python -B -m unittest discover -s tests -v
powershell -NoProfile -ExecutionPolicy Bypass -File .\tests\validate_powershell.ps1
```

- [架构与数据流](docs/architecture.md)
- [安全审计](docs/security-review.md)
- [贡献指南](CONTRIBUTING.md)
- [安全问题报告](SECURITY.md)

## 许可证

项目源码采用 MIT License。Release 使用 PyInstaller 构建；其 bootloader exception 允许分发生成的组合程序，详见 [第三方说明](THIRD_PARTY_NOTICES.md)。
