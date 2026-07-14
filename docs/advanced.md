# 0.4.0 高级说明

普通用户不需要本页命令。修改命令均要求显式 `--apply`，并在修改前备份。

```powershell
.\codex-thread-doctor-cli.exe audit
.\codex-thread-doctor-cli.exe rescue-check --hours 24
.\codex-thread-doctor-cli.exe diagnose-uac
.\codex-thread-doctor-cli.exe repair-index --apply
.\codex-thread-doctor-cli.exe fix-uac --apply
.\codex-thread-doctor-cli.exe metadata-refresh --apply
.\codex-thread-doctor-cli.exe restore --backup <备份编号> --apply
```

只有明确接受隔离强度降低时，才可运行：

```powershell
.\codex-thread-doctor-cli.exe fix-uac --set-unelevated --accept-weaker-isolation --apply
```

## 自动保护

GUI 的“开启自动保护”会为当前 Windows 用户安装 watcher，不要求管理员权限。高级包也可使用：

```powershell
.\install.ps1 -EnableWatch
.\uninstall.ps1
.\uninstall.ps1 -PurgeData
```

watcher 只自动修复会话列表、派生索引和确定安全的无项目映射。它不会取消归档、改变项目归属、创建恢复副本、修改 UAC、恢复旧备份或删除数据。

## 审计分类

- `active_unmapped_projectless`：活动普通任务缺少无项目映射；`cwd` 可以是用户主目录、盘符根或其他非日期目录。
- `archived_remote_threads`：需要用户确认是否用 Codex 原生能力取消归档。
- `subagent_threads`：只报告，绝不伪装成普通任务。
- `project_membership_mismatch`：项目归属与映射不一致，需要用户确认。
- `mobile_source_missing`：源记录不存在，不能伪造正文。
- `live_state_conflicts`：桌面端持续覆盖全局状态；有限重试后冷却，等待状态变化。

写入前会先确认 Codex 没有持续写入或独占目录数据库；否则在备份和修改前延期。写入全局状态会比较修改时间、大小和 SHA-256，读取最新内容后合并，原子替换并重新读取验证。修复器会忽略自己的写入事件；失败时回滚。

## 移动救援与恢复副本

`rescue-check` 只返回最近记录的脱敏标题、时间和分类，不返回正文。归档、项目归属和恢复副本必须使用 10 分钟一次性代码；代码与任务、动作、备份和状态指纹绑定，使用一次或状态变化后失效。

恢复副本分两级确认：第一次只迁移标题、关键上下文、最近进度和未完成事项；第二次明确确认后才尽可能导入更多可读取历史。附件必须先预览；单文件不超过 25MB，单次不超过 100MB。密钥、Token、Cookie、`.env`、私钥、证书、SQLite、JSONL、日志、备份、缓存、重解析点和允许目录外文件均拒绝复制。

正文不存在时只能创建“线索任务”，并标注“原对话正文未恢复”。源记录和元数据都不存在时明确报告无法恢复。

## 加密元数据

DPAPI 快照仅保存任务 ID、标题、时间、类型、归档状态、项目归属、工作目录指纹、源记录/派生索引状态和恢复关系，不保存正文。普通卸载保留；只有 `-PurgeData` 删除。公开报告始终脱敏。
