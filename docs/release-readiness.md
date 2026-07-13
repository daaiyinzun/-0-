# 0.3.0 发布前报告

状态：本地发布候选已完成；尚未配置 remote、push 或创建 GitHub Release。

## 项目

- 名称：双端对话记录修复器（Codex Thread Doctor）
- 平台：Windows 10/11
- 入口：普通用户 GUI、可选 CLI 和 watcher
- 核心能力：修复已落地 Codex Remote 任务的派生索引；诊断并窄范围处理 `network_proxy` 重复 sandbox setup/UAC 冲突
- 明确边界：不读取、合并或伪造聊天正文；任务未落地时只报告，不能恢复
- 版本：0.3.0

架构保持为可审计的单文件核心加独立 GUI；状态发现、比较、文件操作、业务命令和入口已在函数层分离。若未来新增第三类修复能力，再按 `docs/architecture.md` 拆包，避免发布前为目录结构重写稳定逻辑。

## 安全与隐私

- 凭据形状扫描：0 命中。
- 用户名、本机路径、真实线程 ID、代理和内网地址扫描：0 命中。
- 真实 SQLite、JSONL、日志、配置、备份、报告和二进制：0 个进入 Git 树。
- 备份：新版清单记录存在性、大小和 SHA-256。
- 写入：原子替换或 SQLite backup；修复和恢复失败时自动回滚。
- 兼容：最新 schema 未知时停止，不回退旧数据库。
- 报告：异常路径和 UUID 在导出或写日志前清理。
- 权限：GUI/CLI 内嵌清单均验证为 `asInvoker`。
- 网络：运行时代码没有上传或外发功能。

初审详情与逐项处理见 `docs/security-review.md`。

## 测试与手动验证

- Python 自动测试：21 项，通过。
- PowerShell 5.1 语法、严格 UTF-8、指南命令与长度检查：通过。
- GitHub Actions YAML 解析：通过。
- Python AST 解析：通过。
- PyInstaller 6.21.0 实际构建：GUI EXE 与 CLI EXE 均成功。
- PE manifest 检查：两个 EXE 均包含 `asInvoker`。
- 打包后 CLI 合成闭环：`repairable → backup/repair → healthy`，通过。
- PyInstaller 警告：仅缺少 Windows 构建中预期的 POSIX 条件模块，无项目模块缺失。

未在本轮对真实 `~/.codex` 运行修复，也未启动 GUI 读取真实状态。

## 许可证

建议保持 MIT：运行时代码只有 Python 标准库，项目不含第三方源码、素材或二进制；MIT 与工具用途和低门槛贡献目标匹配。Apache-2.0 的显式专利条款在当前依赖结构下没有明显必要。

Release 的构建依赖 PyInstaller 6.21.0。其 GPL 2.0-or-later bootloader exception 允许分发生成的组合程序，不要求本项目改为 GPL；详情见 `THIRD_PARTY_NOTICES.md`。

## Git

- 新仓库从脱敏候选初始化，没有继承历史开发目录。
- 默认分支：`main`。
- 提交按核心工具、测试与 CI、文档与发布准备拆分。
- 提交身份仅在本仓库设置为 `daaiyinzun <daaiyinzun@users.noreply.github.com>`；全局 Git 配置未修改。
- remote：未配置。
- 工作树：应保持干净。

## GitHub 建议

- 目标：`daaiyinzun/-0-`
- 可见性：Public
- 简介：`Safely repair missing Codex Remote thread indexes and diagnose repeated Windows sandbox UAC prompts.`
- Topics：`codex`、`codex-desktop`、`windows`、`remote`、`sqlite`、`uac`、`python`、`tkinter`、`backup`、`troubleshooting`
- 首个 Release：`v0.3.0`

当前会话没有可用的 Edge 控制接口，GitHub CLI 也未安装，因此尚未确认目标仓库是否已有默认分支或文件。获得“允许上传”后，必须先在已登录页面核对仓库状态；若非空，停止并比较，不能强推或覆盖。

## 将上传

```text
.github/workflows/ci.yml
.github/workflows/release.yml
.gitattributes
.gitignore
CHANGELOG.md
CONTRIBUTING.md
LICENSE
README.md
SECURITY.md
THIRD_PARTY_NOTICES.md
codex_thread_doctor.py
doctor_gui.py
install.ps1
uninstall.ps1
windows/codex-thread-doctor.manifest
tests/test_doctor.py
tests/test_gui.py
tests/validate_powershell.ps1
docs/architecture.md
docs/security-review.md
docs/release-readiness.md
docs/zh-CN/使用指南.md
```

## 不会上传

```text
旧任务目录和隔离测试目录
work/ 下的 PyInstaller、PyYAML、构建缓存、EXE 和合成数据库
真实 state_*.sqlite、codex-dev.db、session_index.jsonl
.codex-global-state.json、config.toml、rollout、日志和备份
迁移脚本、会话导出、截图、本机路径和账号会话信息
本地 .git 目录本身
```

只有用户明确回复“允许上传”后，才可核对目标仓库、配置 remote、push，并通过 `v0.3.0` 标签触发 Release。
