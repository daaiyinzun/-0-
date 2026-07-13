# 发布前安全审计

审计对象：`codex-thread-doctor` 0.2.0 发布候选初始版本。

结论：未发现密钥、真实对话、账号信息、本机路径或运行时数据库进入项目树；未发现高危远程执行或联网外传行为。初审发现的高、中、低优先级问题均已在 0.3.0 中处理，21 项合成测试及打包后 EXE 闭环通过。

## 高优先级

### SEC-001：多文件修复失败时可能留下部分修改

- 初审位置：`codex_thread_doctor.py:558`；修复位置：`codex_thread_doctor.py:641`（`repair_indexes`）
- 影响：目录数据库修改成功后，如果会话索引或全局映射写入失败，工具只返回失败，不会自动恢复已经完成的修改。
- 状态：已修复。整次修复失败时恢复本次操作前的备份，成功后重新审计。

### SEC-002：恢复过程缺少完整性校验和失败回滚

- 初审位置：`codex_thread_doctor.py:375`、`codex_thread_doctor.py:820`；修复位置：`codex_thread_doctor.py:420`、`codex_thread_doctor.py:955`、`codex_thread_doctor.py:1026`
- 影响：备份文件被截断或意外改动时无法在覆盖前识别；恢复多个文件时，中途失败可能留下部分恢复状态。
- 状态：已修复。新版清单记录文件存在性、大小和 SHA-256；恢复前验证，恢复失败时回到恢复前状态。旧版 schema 1 备份仍可恢复，但因历史清单没有哈希，只能做结构验证。

## 中优先级

### SEC-003：可能回退到旧版状态数据库

- 初审位置：`codex_thread_doctor.py:116`；修复位置：`codex_thread_doctor.py:149`（`discover_state_db`）
- 影响：如果最新 `state_N.sqlite` 使用未知结构，当前实现会继续寻找较旧的兼容数据库，可能依据过期数据修复派生索引。
- 状态：已修复。只接受版本号最高的状态数据库；未知结构必须失败关闭。

### SEC-004：异常信息可能进入“脱敏”报告

- 初审位置：`codex_thread_doctor.py:1021`、`doctor_gui.py:37-46`；修复位置：`codex_thread_doctor.py:81`、`doctor_gui.py:37`
- 影响：操作系统异常通常包含本机绝对路径；当前代码会把 `str(exc)` 直接放入可导出的报告。
- 状态：已修复。异常在进入报告或 watcher 日志前统一清理用户目录、绝对路径和 UUID。

### SEC-005：CI 只在发布流程中运行

- 初审位置：`.github/workflows/release.yml:3-12`；修复位置：`.github/workflows/ci.yml:1`、`.github/workflows/release.yml:9`、`.github/workflows/release.yml:52`
- 影响：普通 push 和 pull request 不会自动运行测试；发布工作流默认拥有仓库写权限。
- 状态：已修复。新增 Windows Python 3.11-3.13 只读 CI；发布工作流默认只读，仅标签发布任务申请 `contents: write`，构建 checkout 不持久化凭据。

## 低优先级

### SEC-006：源码安装脚本依赖 Codex 内部 Python 路径

- 初审位置：`install.ps1:26-34`；修复位置：`install.ps1:26`
- 影响：该路径不是修复器的公开运行时契约，Codex 更新后可能变化，也会让用户误以为工具依赖 Codex 私有组件。
- 状态：已修复。Release 优先使用 EXE；源码回退只查找系统可用的 Python。

### SEC-007：UAC 配置写后验证失败未自动回滚

- 复审位置：`codex_thread_doctor.py:861`（`fix_uac`）
- 影响：目标配置写入后若验证失败，旧版只提示用户手工恢复。
- 状态：已修复。验证目标键及必须保留的 `sandbox_mode`、`network_access`；任何异常自动恢复原配置。GUI 在任一检查失败或不支持时也会阻止一键修复（`doctor_gui.py:49`）。

## 已通过检查

- 项目树没有 `.sqlite`、`.db`、`.jsonl`、日志、备份、导出报告或软链接。
- 关键字扫描没有发现真实 API Key、Token、Cookie、密码、私有 URL、代理或内网地址。
- 用户名、`C:\Users\...`、设备 ID 和真实 UUID 均未出现。
- 运行时代码只使用 Python 标准库；不包含第三方源码、图标、图片或二进制文件。
- GUI 清单使用 `asInvoker`，不会主动申请管理员权限。
- 两个实际构建的 EXE 均已从 PE 资源中验证包含 `asInvoker`；CLI 用合成数据完成检查、修复、复检闭环。

## 剩余风险

- Codex 本地数据格式不是本项目控制的稳定接口；这是已公开说明的实验性兼容风险，工具通过 schema 校验失败关闭。
- GitHub Actions 使用官方 action 的主版本标签而非固定 commit SHA。当前通过只读权限、禁用构建 checkout 凭据和隔离发布写权限降低风险；后续可在依赖更新流程成熟后改为 SHA 固定和 Dependabot。
- 未签名 Windows EXE 可能触发 SmartScreen；项目不会用关闭 SmartScreen 或要求管理员权限规避。

## Git 历史

初始发布候选没有 `.git` 目录，因此没有旧提交或已删除文件需要清洗。发布前将从这份脱敏目录初始化新仓库，避免继承历史开发目录。
