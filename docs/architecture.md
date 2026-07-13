# 架构与数据流

## 能力边界

Codex Thread Doctor 不读取或合并聊天正文。它以 `state_N.sqlite` 中已经落地的用户任务为来源，只修复桌面端可重建的派生索引，并诊断本地沙箱配置和日志。

Codex 本地表结构不是本项目控制的公开稳定接口，因此属于实验性支持。版本号最高的状态数据库若无法识别，工具会停止；不会回退到可能过期的旧数据库。

## 数据流

```text
state_N.sqlite（只读来源）
        |
        +--> audit --> 脱敏状态 / GUI
        |
        +--> repair-index --apply
                |
                +--> 自动备份 + SHA-256
                +--> codex-dev.db 派生目录
                +--> session_index.jsonl 派生索引
                +--> .codex-global-state.json 项目less映射
                +--> 复检；失败则自动回滚

config.toml + 最近沙箱日志（只读诊断）
        |
        +--> diagnose-uac
                |
                +--> 有 network_proxy 冲突证据时，fix-uac 只关闭该实验项
```

## 分层

- 状态发现层：定位最高版本数据库、验证 schema、读取用户任务。
- 解析与比较层：标准化标题、路径和来源，比较派生索引。
- 文件操作层：SQLite backup、原子替换、锁、哈希、恢复与回滚。
- 业务层：`audit`、`repair-index`、`diagnose-uac`、`fix-uac`、`restore`、`watch`。
- 入口层：CLI 与 Tkinter GUI；GUI 只调用同一业务接口，不复制修复算法。

当前保持单文件核心是有意的发布取舍：代码规模仍适合审计，且可减少 PyInstaller 和源码运行的入口复杂度。若后续新增第三类修复能力，再按上述层次拆包，避免为目录结构而重写稳定逻辑。

## 安全约束

- 所有修改命令都要求显式 `--apply`；GUI 只在诊断为 `repairable` 时启用按钮。
- 修改前备份；备份记录存在性、大小和 SHA-256。
- 多文件修复和恢复失败时，使用本次操作前的备份回滚。
- 不认识的 schema、持续并发写入、权限不足或完整性失败均停止。
- 报告只包含计数、布尔值、状态和已清理的错误文本。
