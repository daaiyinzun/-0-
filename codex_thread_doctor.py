#!/usr/bin/env python3
"""Audit and repair selected Codex Desktop local-state problems on Windows."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

if os.name == "nt":
    import msvcrt


VERSION = "0.4.0"
REPORT_SCHEMA_VERSION = 2
EXIT_CODES = {"healthy": 0, "warning": 10, "repairable": 20, "unsupported": 30, "failed": 40}
ALLOWED_SOURCE_KINDS = {"cli", "vscode", "exec", "appServer", "custom", "unknown"}
EXPECTED_THREAD_COLUMNS = {
    "id", "title", "first_user_message", "created_at", "updated_at", "cwd",
    "source", "model_provider", "git_branch", "archived", "thread_source",
}
EXPECTED_CATALOG_COLUMNS = {
    "host_id", "thread_id", "display_title", "source_created_at",
    "source_updated_at", "cwd", "source_kind", "source_detail",
    "model_provider", "git_branch", "observation_sequence", "missing_candidate",
}
BACKUP_FILE_NAMES = {
    "catalog": "codex-dev.db",
    "session_index": "session_index.jsonl",
    "global_state": ".codex-global-state.json",
    "config": "config.toml",
}
AUDIT_CATEGORIES = (
    "active_unmapped_projectless",
    "archived_remote_threads",
    "subagent_threads",
    "project_membership_mismatch",
    "mobile_source_missing",
    "live_state_conflicts",
)
MOBILE_RESCUE_PROMPT = (
    "请连接当前账号已配对的 Windows 主机，只读检查最近24小时内的 Codex 任务是否存在源记录、"
    "归档异常、项目归属异常或派生索引缺失。先返回脱敏报告，不修改文件，不恢复归档，"
    "不创建副本，等待我确认。"
)
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_ATTACHMENT_BATCH_BYTES = 100 * 1024 * 1024
SELF_WRITE_TTL_SECONDS = 30.0
CATALOG_TIMESTAMP_TOLERANCE_SECONDS = 0.0015
_SELF_WRITES: dict[str, tuple[str, float]] = {}


class DoctorError(RuntimeError):
    pass


class UnsupportedSchema(DoctorError):
    pass


class LiveStateConflict(DoctorError):
    """Codex kept replacing a live state file after bounded merge retries."""

    code = "live_state_conflict"


@dataclass(frozen=True)
class ThreadRow:
    thread_id: str
    title: str
    created_at: float
    updated_at: float
    cwd: str
    source_kind: str
    model_provider: str
    git_branch: str | None
    missing_desktop_registration: bool
    rollout_path: str | None
    thread_source: str | None = "user"
    archived: bool = False


@dataclass(frozen=True)
class FileSnapshot:
    exists: bool
    mtime_ns: int
    size: int
    digest: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def default_data_home() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "CodexThreadDoctor"


def version_tuple(value: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", value.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def detect_local_update(directory: Path, current: str = VERSION) -> str | None:
    """Read an optional local notice; never downloads or opens anything."""
    path = directory / "latest-version.txt"
    try:
        available = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    current_tuple = version_tuple(current)
    available_tuple = version_tuple(available)
    if current_tuple is None or available_tuple is None or available_tuple <= current_tuple:
        return None
    return available


def redact_text(value: object) -> str:
    """Remove local paths and stable identifiers before text enters a report."""
    text = str(value)
    private_roots = {
        str(Path.home()),
        os.environ.get("USERPROFILE", ""),
        os.environ.get("HOME", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("CODEX_HOME", ""),
    }
    for root in sorted((item for item in private_roots if item), key=len, reverse=True):
        text = text.replace(root, "<local-path>")
        text = text.replace(root.replace("\\", "/"), "<local-path>")
    text = re.sub(
        r"(?i)([\"'])(?:\\\\\?\\)?[A-Z]:\\.*?\1",
        "<local-path>",
        text,
    )
    text = re.sub(
        r"(?i)(?:\\\\\?\\)?[A-Z]:\\[^\s\r\n\"'<>|]*",
        "<local-path>",
        text,
    )
    text = re.sub(r"(?i)(?:/Users|/home)/[^\s\"']+", "<local-path>", text)
    text = re.sub(
        r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        "<id>",
        text,
    )
    return text


def result(command: str, status: str, summary: str, **details: Any) -> dict[str, Any]:
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool_version": VERSION,
        "command": command,
        "status": status,
        "summary": summary,
        "generated_at": utc_now(),
        **details,
    }


def connect_ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def connect_rw(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    return con


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})")}


def numeric_state_version(path: Path) -> int:
    match = re.fullmatch(r"state_(\d+)\.sqlite", path.name, re.IGNORECASE)
    return int(match.group(1)) if match else -1


def discover_state_db(codex_home: Path) -> Path:
    candidates = sorted(codex_home.glob("state_*.sqlite"), key=numeric_state_version, reverse=True)
    if not candidates:
        raise DoctorError("找不到 state_*.sqlite。请确认 CODEX_HOME，或先启动一次 Codex。")
    candidate = candidates[0]
    try:
        with closing(connect_ro(candidate)) as con:
            columns = table_columns(con, "threads")
    except sqlite3.Error as exc:
        raise UnsupportedSchema(
            f"最新状态数据库 {candidate.name} 无法读取；不会回退到旧版本。"
        ) from exc
    missing = EXPECTED_THREAD_COLUMNS - columns
    if missing:
        raise UnsupportedSchema(
            f"最新状态数据库 {candidate.name} 的 threads 结构不受支持；"
            "不会使用可能过期的旧数据库。"
        )
    return candidate


def normalize_cwd(value: str | None) -> str:
    value = value or ""
    return value[4:] if value.startswith("\\\\?\\") else value


def normalize_title(title: str | None, first_message: str | None, cwd: str) -> str:
    for value in (title, first_message):
        if not value:
            continue
        for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            cleaned = " ".join(line.split()).strip()
            if cleaned:
                return cleaned[:500]
    return Path(cwd).name or cwd or "Untitled Codex task"


def source_kind(value: str | None) -> str:
    return value if value in ALLOWED_SOURCE_KINDS else "unknown"


def _is_subagent_source(thread_source: str | None, source: str | None) -> bool:
    if thread_source == "subagent":
        return True
    if not source or not source.lstrip().startswith("{"):
        return False
    try:
        payload = json.loads(source)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and "subagent" in payload


def read_thread_inventory(
    state_db: Path,
) -> tuple[list[ThreadRow], list[ThreadRow], list[ThreadRow]]:
    with closing(connect_ro(state_db)) as con:
        columns = table_columns(con, "threads")
        missing = EXPECTED_THREAD_COLUMNS - columns
        if missing:
            raise UnsupportedSchema(f"threads 缺少字段：{sorted(missing)}")
        created_ms = "created_at_ms" if "created_at_ms" in columns else "NULL AS created_at_ms"
        updated_ms = "updated_at_ms" if "updated_at_ms" in columns else "NULL AS updated_at_ms"
        rollout = "rollout_path" if "rollout_path" in columns else "NULL AS rollout_path"
        rows = con.execute(
            f"""
            SELECT id, title, first_user_message, created_at, updated_at,
                   {created_ms}, {updated_ms}, cwd, source, model_provider,
                   git_branch, archived, thread_source, {rollout}
            FROM threads
            ORDER BY updated_at ASC, id ASC
            """
        ).fetchall()

    active: list[ThreadRow] = []
    archived: list[ThreadRow] = []
    subagents: list[ThreadRow] = []
    for row in rows:
        raw_source = str(row["source"] or "")
        row_thread_source = str(row["thread_source"]) if row["thread_source"] else None
        is_subagent = _is_subagent_source(row_thread_source, raw_source)
        is_user_compatible = row_thread_source == "user" or (
            row_thread_source is None and not raw_source.lstrip().startswith("{")
        )
        if not is_subagent and not is_user_compatible:
            continue
        cwd = normalize_cwd(row["cwd"])
        created = float(row["created_at_ms"] or 0) / 1000 or float(row["created_at"] or 0)
        updated = float(row["updated_at_ms"] or 0) / 1000 or float(row["updated_at"] or 0)
        item = ThreadRow(
            thread_id=str(row["id"]),
            title=normalize_title(row["title"], row["first_user_message"], cwd),
            created_at=created,
            updated_at=updated,
            cwd=cwd,
            source_kind=source_kind(raw_source),
            model_provider=str(row["model_provider"] or ""),
            git_branch=row["git_branch"],
            missing_desktop_registration=row_thread_source is None,
            rollout_path=str(row["rollout_path"]) if row["rollout_path"] else None,
            thread_source=row_thread_source,
            archived=bool(row["archived"]),
        )
        if is_subagent:
            subagents.append(item)
        elif item.archived:
            archived.append(item)
        else:
            active.append(item)
    return active, archived, subagents


def read_source_threads(state_db: Path) -> tuple[list[ThreadRow], list[str]]:
    """Compatibility wrapper used by the index repair path."""
    active, archived, _ = read_thread_inventory(state_db)
    return active, [thread.thread_id for thread in archived]


def catalog_path(codex_home: Path) -> Path:
    return codex_home / "sqlite" / "codex-dev.db"


def validate_catalog_schema(con: sqlite3.Connection) -> None:
    columns = table_columns(con, "local_thread_catalog")
    missing = EXPECTED_CATALOG_COLUMNS - columns
    required_tables = {
        "local_thread_catalog_sync_state", "local_thread_catalog_metadata",
    }
    tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if missing or not required_tables <= tables:
        detail = []
        if missing:
            detail.append(f"缺少字段 {sorted(missing)}")
        if not required_tables <= tables:
            detail.append(f"缺少表 {sorted(required_tables - tables)}")
        raise UnsupportedSchema("local_thread_catalog 结构不受支持：" + "；".join(detail))


def current_index_titles(index_path: Path) -> dict[str, str]:
    rows: dict[str, str] = {}
    if not index_path.exists():
        return rows
    for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            item = json.loads(line)
            if isinstance(item.get("id"), str) and isinstance(item.get("thread_name"), str):
                rows[item["id"]] = item["thread_name"]
        except (json.JSONDecodeError, TypeError):
            continue
    return rows


def path_is_under(path: str, root: str) -> bool:
    try:
        full = os.path.normcase(os.path.abspath(path))
        parent = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([full, parent]) == parent
    except (ValueError, OSError):
        return False


def choose_workspace_root(cwd: str, roots: set[str]) -> str | None:
    matches = [root for root in roots if root and path_is_under(cwd, root)]
    return max(matches, key=len, default=None)


def looks_like_generated_projectless(cwd: str, root: str) -> bool:
    try:
        relative = Path(os.path.abspath(cwd)).relative_to(Path(os.path.abspath(root)))
    except (ValueError, OSError):
        return False
    parts = relative.parts
    return len(parts) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]) is not None


def string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def string_values(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    return [item for item in value.values() if isinstance(item, str) and item]


def catalog_timestamps_match(left: Any, right: float) -> bool:
    return abs(float(left or 0) - right) <= CATALOG_TIMESTAMP_TOLERANCE_SECONDS


def registered_project_roots(global_state: dict[str, Any] | None) -> set[str]:
    if not global_state:
        return set()
    return set(string_list(global_state.get("electron-saved-workspace-roots")))


def configured_projectless_roots(global_state: dict[str, Any] | None) -> set[str]:
    if not global_state:
        return set()
    project_roots = registered_project_roots(global_state)
    roots = set(string_values(global_state.get("thread-workspace-root-hints")))
    return {root for root in roots if root not in project_roots}


def is_registered_project_path(cwd: str, project_roots: set[str]) -> bool:
    return any(path_is_under(cwd, root) for root in project_roots)


def choose_projectless_root(
    thread: ThreadRow,
    global_state: dict[str, Any],
    explicit_root: Path | None = None,
) -> str | None:
    if explicit_root is not None:
        return str(explicit_root)
    roots = configured_projectless_roots(global_state)
    nested = choose_workspace_root(thread.cwd, roots)
    if nested:
        return nested
    if len(roots) == 1:
        return next(iter(roots))
    return None


def safe_task_directory_name(title: str, limit: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]', "-", title)
    cleaned = " ".join(cleaned.split()).strip(" .")
    if not cleaned:
        cleaned = "Codex任务"
    return cleaned[:limit].rstrip(" .") or "Codex任务"


def planned_projectless_output(
    thread: ThreadRow,
    root: str,
    reserved: set[str],
) -> Path:
    try:
        stamp = datetime.fromtimestamp(thread.created_at).astimezone().strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d")
    base = Path(root) / stamp
    name = safe_task_directory_name(thread.title)
    candidate = base / name
    suffix = 2
    while str(candidate).casefold() in reserved or candidate.exists():
        candidate = base / f"{name}（{suffix}）"
        suffix += 1
    reserved.add(str(candidate).casefold())
    return candidate / "outputs"


def read_global_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UnsupportedSchema(f".codex-global-state.json 无法解析：{exc}") from exc
    if not isinstance(value, dict):
        raise UnsupportedSchema(".codex-global-state.json 顶层不是对象")
    return value


def recent_live_conflict_count(data_home: Path | None) -> int:
    if data_home is None:
        return 0
    path = data_home / "events" / "live-state-conflicts.json"
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return 0
    if not isinstance(values, list):
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    count = 0
    for value in values:
        try:
            timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        if timestamp >= cutoff:
            count += 1
    return count


def inspect_indexes(
    codex_home: Path,
    data_home: Path | None = None,
    workspace_root: Path | None = None,
) -> tuple[dict[str, int], list[ThreadRow], list[str]]:
    state_db = discover_state_db(codex_home)
    catalog_db = catalog_path(codex_home)
    if not catalog_db.exists():
        raise DoctorError("找不到 sqlite/codex-dev.db。请先完整启动一次 Codex。")
    threads, archived_rows, subagents = read_thread_inventory(state_db)
    archived = [thread.thread_id for thread in archived_rows]
    with closing(connect_ro(catalog_db)) as con:
        validate_catalog_schema(con)
        catalog_rows = {
            str(row["thread_id"]): row
            for row in con.execute(
                "SELECT thread_id,display_title,source_created_at,source_updated_at,cwd,"
                "source_kind,model_provider,git_branch,missing_candidate "
                "FROM local_thread_catalog WHERE host_id='local'"
            )
        }

    stale_catalog = 0
    for thread in threads:
        row = catalog_rows.get(thread.thread_id)
        if row is None or (
            row["display_title"] != thread.title
            or not catalog_timestamps_match(row["source_created_at"], thread.created_at)
            or not catalog_timestamps_match(row["source_updated_at"], thread.updated_at)
            or normalize_cwd(row["cwd"]) != thread.cwd
            or row["source_kind"] != thread.source_kind
            or row["model_provider"] != thread.model_provider
            or row["git_branch"] != thread.git_branch
            or int(row["missing_candidate"] or 0) != 0
        ):
            stale_catalog += 1

    index_titles = current_index_titles(codex_home / "session_index.jsonl")
    stale_index = sum(index_titles.get(t.thread_id) != t.title for t in threads)
    archived_catalog = sum(thread_id in catalog_rows for thread_id in archived)

    global_state = read_global_state(codex_home / ".codex-global-state.json")
    projectless_missing = 0
    safe_projectless = 0
    project_membership_mismatch = 0
    if global_state is not None:
        ids = global_state.get("projectless-thread-ids", [])
        hints = global_state.get("thread-workspace-root-hints", {})
        outputs = global_state.get("thread-projectless-output-directories", {})
        if not isinstance(ids, list) or not isinstance(hints, dict) or not isinstance(outputs, dict):
            raise UnsupportedSchema("projectless 映射格式不受支持")
        known_ids = {item for item in ids if isinstance(item, str)}
        project_roots = registered_project_roots(global_state)
        for thread in threads:
            is_project = is_registered_project_path(thread.cwd, project_roots)
            if thread.thread_id in known_ids:
                hint = hints.get(thread.thread_id)
                output = outputs.get(thread.thread_id)
                if is_project or not isinstance(hint, str) or not isinstance(output, str) or not path_is_under(output, hint):
                    project_membership_mismatch += 1
                continue
            if thread.missing_desktop_registration and not is_project:
                projectless_missing += 1
                if choose_projectless_root(thread, global_state, workspace_root):
                    safe_projectless += 1

    rollout_missing = sum(
        1 for thread in threads
        if thread.rollout_path and not Path(normalize_cwd(thread.rollout_path)).exists()
    )
    archived_remote = sum(
        1 for thread in archived_rows
        if thread.missing_desktop_registration
    )
    findings = {
        "materialized_user_threads": len(threads),
        "catalog_missing_or_stale": stale_catalog,
        "session_index_missing_or_stale": stale_index,
        "projectless_mappings_missing": projectless_missing,
        "safe_projectless_mappings": safe_projectless,
        "archived_catalog_entries": archived_catalog,
        "referenced_rollouts_missing": rollout_missing,
        "active_unmapped_projectless": projectless_missing,
        "archived_remote_threads": archived_remote,
        "subagent_threads": len(subagents),
        "project_membership_mismatch": project_membership_mismatch,
        "mobile_source_missing": rollout_missing,
        "live_state_conflicts": recent_live_conflict_count(data_home),
    }
    return findings, threads, archived


def audit(
    codex_home: Path,
    data_home: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    findings, _, _ = inspect_indexes(codex_home, data_home, workspace_root)
    repair_count = sum(findings[key] for key in (
        "catalog_missing_or_stale", "session_index_missing_or_stale",
        "safe_projectless_mappings", "archived_catalog_entries",
    ))
    help_count = (
        findings["active_unmapped_projectless"] - findings["safe_projectless_mappings"]
        + findings["archived_remote_threads"]
        + findings["project_membership_mismatch"]
        + findings["mobile_source_missing"]
        + findings["live_state_conflicts"]
    )
    if repair_count:
        status = "repairable"
        summary = "检测到已落地会话的派生索引不一致，可以修复。"
        next_steps = ["关闭 Codex 后运行 repair-index --apply", "重新打开 Codex 并核对侧边栏"]
    elif help_count:
        status = "warning"
        summary = "发现需要用户确认或无法由本机安全自动处理的记录。"
        next_steps = ["不要伪造会话；生成脱敏反馈或使用移动端救援入口"]
    else:
        status = "healthy"
        summary = "未发现可修复的本地任务索引不一致。"
        next_steps = []
    return result("audit", status, summary, findings=findings, next_steps=next_steps, privacy="redacted")


def sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bytes_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def file_snapshot(path: Path) -> FileSnapshot:
    if not path.exists():
        return FileSnapshot(False, 0, 0, "")
    stat = path.stat()
    return FileSnapshot(True, stat.st_mtime_ns, stat.st_size, file_sha256(path))


def snapshots_match(left: FileSnapshot, right: FileSnapshot) -> bool:
    return left == right


def remember_self_write(path: Path, digest: str) -> None:
    _SELF_WRITES[str(path.resolve())] = (digest, time.monotonic() + SELF_WRITE_TTL_SECONDS)


def consume_self_write(path: Path) -> bool:
    key = str(path.resolve())
    item = _SELF_WRITES.get(key)
    if item is None:
        return False
    digest, expires = item
    if time.monotonic() > expires:
        _SELF_WRITES.pop(key, None)
        return False
    try:
        current = file_sha256(path)
    except OSError:
        return False
    if current != digest:
        return False
    _SELF_WRITES.pop(key, None)
    return True


def codex_desktop_running() -> bool:
    if os.name != "nt":
        return False

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_ulong),
            ("cntUsage", ctypes.c_ulong),
            ("th32ProcessID", ctypes.c_ulong),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_ulong),
            ("cntThreads", ctypes.c_ulong),
            ("th32ParentProcessID", ctypes.c_ulong),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_ulong),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid_handle:
        return True
    entry = ProcessEntry32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return True
        while True:
            name = entry.szExeFile.casefold()
            if name in {"codex.exe", "chatgpt.exe"}:
                return True
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return False


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def codex_state_is_quiet(codex_home: Path, observation_seconds: float = 0.25) -> bool:
    """Return False when Codex is changing or exclusively holding a repair target."""
    if _same_path(codex_home, default_codex_home()) and codex_desktop_running():
        return False
    paths = [
        catalog_path(codex_home),
        codex_home / "session_index.jsonl",
        codex_home / ".codex-global-state.json",
    ]
    try:
        before = [file_snapshot(path) for path in paths]
        time.sleep(observation_seconds)
        after = [file_snapshot(path) for path in paths]
    except (OSError, PermissionError):
        return False
    return before == after


def new_backup_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def target_files(codex_home: Path) -> dict[str, Path]:
    return {
        "catalog": catalog_path(codex_home),
        "session_index": codex_home / "session_index.jsonl",
        "global_state": codex_home / ".codex-global-state.json",
        "config": codex_home / "config.toml",
    }


def create_backup(data_home: Path, codex_home: Path, keys: list[str], kind: str) -> str:
    backup_id = new_backup_id()
    backup_dir = data_home / "backups" / backup_id
    backup_dir.mkdir(parents=True, exist_ok=False)
    files: list[dict[str, Any]] = []
    targets = target_files(codex_home)
    for key in keys:
        target = targets[key]
        stored_name = BACKUP_FILE_NAMES[key]
        entry: dict[str, Any] = {
            "key": key,
            "stored": stored_name,
            "present": target.exists(),
        }
        if not target.exists():
            files.append(entry)
            continue
        stored = backup_dir / stored_name
        if key == "catalog":
            sqlite_backup(target, stored)
        else:
            shutil.copy2(target, stored)
        entry["size"] = stored.stat().st_size
        entry["sha256"] = file_sha256(stored)
        files.append(entry)
    manifest = {
        "schema_version": 2,
        "backup_id": backup_id,
        "created_at": utc_now(),
        "kind": kind,
        "files": files,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return backup_id


def append_session_index(index_path: Path, threads: list[ThreadRow], retries: int = 5) -> int:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(retries):
        exists = index_path.exists()
        original = index_path.read_bytes() if exists else b""
        before = file_snapshot(index_path)
        known: dict[str, str] = {}
        for raw_line in original.decode("utf-8", errors="replace").splitlines():
            try:
                item = json.loads(raw_line)
                if isinstance(item.get("id"), str) and isinstance(item.get("thread_name"), str):
                    known[item["id"]] = item["thread_name"]
            except (json.JSONDecodeError, TypeError):
                continue
        pending = [thread for thread in threads if known.get(thread.thread_id) != thread.title]
        if not pending:
            return 0
        suffix = bytearray()
        if original and not original.endswith((b"\n", b"\r")):
            suffix.extend(b"\n")
        for thread in pending:
            updated = datetime.fromtimestamp(thread.updated_at, timezone.utc).isoformat().replace("+00:00", "Z")
            suffix.extend((json.dumps({
                "id": thread.thread_id,
                "thread_name": thread.title,
                "updated_at": updated,
            }, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        temporary = index_path.with_name(index_path.name + f".doctor-{os.getpid()}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(original)
                handle.write(suffix)
                handle.flush()
                os.fsync(handle.fileno())
            if not snapshots_match(before, file_snapshot(index_path)):
                time.sleep(0.05 * (attempt + 1))
                continue
            os.replace(temporary, index_path)
            expected = original + bytes(suffix)
            if index_path.read_bytes() == expected:
                remember_self_write(index_path, bytes_sha256(expected))
                return len(pending)
            time.sleep(0.05 * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)
    raise LiveStateConflict("live_state_conflict：会话索引持续变化；已停止，未强行覆盖。")


UPSERT_SQL = """
INSERT INTO local_thread_catalog (
  host_id, thread_id, display_title, source_created_at, source_updated_at,
  cwd, source_kind, source_detail, model_provider, git_branch,
  observation_sequence, missing_candidate
) VALUES ('local', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0)
ON CONFLICT(host_id, thread_id) DO UPDATE SET
  display_title=excluded.display_title,
  source_created_at=excluded.source_created_at,
  source_updated_at=excluded.source_updated_at,
  cwd=excluded.cwd,
  source_kind=excluded.source_kind,
  source_detail=excluded.source_detail,
  model_provider=excluded.model_provider,
  git_branch=excluded.git_branch,
  observation_sequence=excluded.observation_sequence,
  missing_candidate=0
WHERE excluded.source_updated_at IS NOT local_thread_catalog.source_updated_at
   OR local_thread_catalog.display_title IS NOT excluded.display_title
   OR local_thread_catalog.source_created_at IS NOT excluded.source_created_at
   OR local_thread_catalog.cwd IS NOT excluded.cwd
   OR local_thread_catalog.source_kind IS NOT excluded.source_kind
   OR local_thread_catalog.model_provider IS NOT excluded.model_provider
   OR local_thread_catalog.git_branch IS NOT excluded.git_branch
   OR local_thread_catalog.missing_candidate != 0
"""


def repair_catalog(path: Path, threads: list[ThreadRow], archived: list[str]) -> dict[str, int]:
    with closing(connect_rw(path)) as con:
        validate_catalog_schema(con)
        con.execute("BEGIN IMMEDIATE")
        state = con.execute(
            "SELECT observation_sequence FROM local_thread_catalog_sync_state WHERE host_id='local'"
        ).fetchone()
        sequence = int(state[0] if state else 0)
        changed = 0
        for thread in threads:
            sequence += 1
            before = con.total_changes
            con.execute(UPSERT_SQL, (
                thread.thread_id, thread.title, thread.created_at, thread.updated_at,
                thread.cwd, thread.source_kind, thread.model_provider, thread.git_branch, sequence,
            ))
            changed += con.total_changes - before
        removed = 0
        if archived:
            placeholders = ",".join("?" for _ in archived)
            before = con.total_changes
            con.execute(
                f"DELETE FROM local_thread_catalog WHERE host_id='local' AND thread_id IN ({placeholders})",
                archived,
            )
            removed = con.total_changes - before
        watermark = max((thread.updated_at for thread in threads), default=None)
        con.execute(
            """
            INSERT INTO local_thread_catalog_sync_state
              (host_id, watermark_updated_at, initial_build_complete, observation_sequence)
            VALUES ('local', ?, 1, ?)
            ON CONFLICT(host_id) DO UPDATE SET
              watermark_updated_at=excluded.watermark_updated_at,
              initial_build_complete=1,
              observation_sequence=MAX(local_thread_catalog_sync_state.observation_sequence,
                                       excluded.observation_sequence)
            """,
            (watermark, sequence),
        )
        if changed or removed:
            con.execute("UPDATE local_thread_catalog_metadata SET catalog_revision=catalog_revision+1 WHERE id=1")
        con.commit()
    return {"catalog_inserted_or_updated": changed, "catalog_archived_removed": removed}


def atomic_json_update(
    path: Path,
    transform: Callable[[dict[str, Any]], int],
    retries: int = 5,
    cooldown: float = 0.05,
) -> int:
    """Merge against the latest JSON and verify an atomic replacement survived."""
    for attempt in range(retries):
        original = path.read_bytes()
        before = file_snapshot(path)
        try:
            data = json.loads(original.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise UnsupportedSchema(f"{path.name} 无法解析：{exc}") from exc
        if not isinstance(data, dict):
            raise UnsupportedSchema(f"{path.name} 顶层不是对象")
        changed = int(transform(data))
        if not changed:
            return 0
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        expected_digest = bytes_sha256(encoded)
        temporary = path.with_name(path.name + f".doctor-{os.getpid()}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if not snapshots_match(before, file_snapshot(path)):
                time.sleep(cooldown * (attempt + 1))
                continue
            os.replace(temporary, path)
            try:
                verification = path.read_bytes()
            except OSError:
                verification = b""
            if verification == encoded and bytes_sha256(verification) == expected_digest:
                remember_self_write(path, expected_digest)
                return changed
            time.sleep(cooldown * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)
    raise LiveStateConflict(
        "live_state_conflict：Codex 全局状态连续覆盖修复器写入；已达到重试上限并进入冷却。"
    )


def repair_projectless_state(
    path: Path,
    threads: list[ThreadRow],
    workspace_root: Path | None = None,
    created_directories: list[Path] | None = None,
) -> int:
    if not path.exists():
        return 0

    def transform(data: dict[str, Any]) -> int:
        ids = data.setdefault("projectless-thread-ids", [])
        hints = data.setdefault("thread-workspace-root-hints", {})
        outputs = data.setdefault("thread-projectless-output-directories", {})
        if not isinstance(ids, list) or not isinstance(hints, dict) or not isinstance(outputs, dict):
            raise UnsupportedSchema("projectless 映射格式不受支持")
        known = {item for item in ids if isinstance(item, str)}
        project_roots = registered_project_roots(data)
        reserved = {
            str(Path(item).parent).casefold()
            for item in outputs.values()
            if isinstance(item, str) and item
        }
        changed = 0
        for thread in threads:
            if not thread.missing_desktop_registration or thread.thread_id in known:
                continue
            if is_registered_project_path(thread.cwd, project_roots):
                continue
            root = choose_projectless_root(thread, data, workspace_root)
            if root is None:
                continue
            output = planned_projectless_output(thread, root, reserved)
            ids.append(thread.thread_id)
            known.add(thread.thread_id)
            hints[thread.thread_id] = root
            outputs[thread.thread_id] = str(output)
            plans.append(output)
            changed += 1
        return changed

    plans: list[Path] = []
    changed = atomic_json_update(path, transform)
    for output in plans:
        if output.exists():
            continue
        output.mkdir(parents=True, exist_ok=False)
        if created_directories is not None:
            created_directories.append(output)
    return changed


def record_live_state_conflict(data_home: Path) -> None:
    path = data_home / "events" / "live-state-conflicts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        values = []
    if not isinstance(values, list):
        values = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    kept: list[str] = []
    for value in values:
        try:
            timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        if timestamp >= cutoff:
            kept.append(str(value))
    kept.append(utc_now())
    temporary = path.with_name(path.name + f".doctor-{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(kept, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def remove_created_output_directories(paths: list[Path]) -> None:
    for output in reversed(paths):
        current = output
        for _ in range(3):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent


def repair_indexes(
    codex_home: Path,
    data_home: Path,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    if not codex_state_is_quiet(codex_home):
        raise DoctorError("Codex 仍在写入或占用状态文件；已在备份和修改前停止。请完全关闭 Codex 后重试。")
    findings, threads, archived = inspect_indexes(codex_home, data_home, workspace_root)
    repair_count = sum(findings[key] for key in (
        "catalog_missing_or_stale", "session_index_missing_or_stale",
        "safe_projectless_mappings", "archived_catalog_entries",
    ))
    if not repair_count:
        return result("repair-index", "healthy", "没有需要修改的派生索引。", findings=findings)
    backup_id = create_backup(
        data_home, codex_home, ["catalog", "session_index", "global_state"], "repair-index"
    )
    backup_dir = data_home / "backups" / backup_id
    created_directories: list[Path] = []
    try:
        changes = repair_catalog(catalog_path(codex_home), threads, archived)
        changes["session_index_appended"] = append_session_index(
            codex_home / "session_index.jsonl", threads
        )
        changes["projectless_registrations_added"] = repair_projectless_state(
            codex_home / ".codex-global-state.json",
            threads,
            workspace_root,
            created_directories,
        )
        verification = audit(codex_home, data_home, workspace_root)
        if verification["status"] == "repairable":
            raise DoctorError("修复后复检仍发现派生索引不一致。")
    except Exception as exc:
        if isinstance(exc, LiveStateConflict):
            record_live_state_conflict(data_home)
        try:
            entries = load_backup_entries(backup_dir, expected_backup_id=backup_id)
            apply_backup_entries(codex_home, backup_dir, entries)
            remove_created_output_directories(created_directories)
        except Exception as rollback_exc:
            raise DoctorError(
                "修复中断且自动回滚失败；请保留备份并停止使用："
                + redact_text(rollback_exc)
            ) from exc
        raise DoctorError(
            "修复未完成，已自动恢复原文件：" + redact_text(exc)
        ) from exc
    final_status = "healthy" if verification["status"] == "healthy" else "warning"
    summary = (
        "派生索引修复完成。请完全重启 Codex。"
        if final_status == "healthy"
        else "安全的派生索引已修复；仍有事项需要用户确认。"
    )
    return result(
        "repair-index", final_status, summary,
        backup_id=backup_id, changes=changes, verified=True,
        verification_status=verification["status"],
    )


def parse_simple_toml(path: Path) -> dict[tuple[str, str], Any]:
    values: dict[tuple[str, str], Any] = {}
    if not path.exists():
        return values
    section = ""
    for raw in path.read_text(encoding="utf-8", errors="strict").splitlines():
        stripped = raw.strip()
        header = re.fullmatch(r"\[([^\]]+)\]", stripped)
        if header:
            section = header.group(1).strip()
            continue
        if not stripped or stripped.startswith("#") or "=" not in raw:
            continue
        key, raw_value = raw.split("=", 1)
        key = key.strip()
        value_text = raw_value.split("#", 1)[0].strip()
        if value_text.lower() in {"true", "false"}:
            value: Any = value_text.lower() == "true"
        elif len(value_text) >= 2 and value_text[0] == value_text[-1] and value_text[0] in {'"', "'"}:
            value = value_text[1:-1]
        else:
            value = value_text
        values[(section, key)] = value
    return values


def set_toml_value(text: str, section: str, key: str, value: bool | str) -> str:
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    encoded = "true" if value is True else "false" if value is False else json.dumps(value)
    section_start: int | None = None
    section_end = len(lines)
    current = ""
    key_line: int | None = None
    for index, line in enumerate(lines):
        header = re.fullmatch(r"\s*\[([^\]]+)\]\s*(?:#.*)?(?:\r?\n)?", line)
        if header:
            if section_start is not None and section_end == len(lines):
                section_end = index
            current = header.group(1).strip()
            if current == section:
                section_start = index
                section_end = len(lines)
            continue
        if current == section and re.match(rf"\s*{re.escape(key)}\s*=", line):
            key_line = index
            break
    if key_line is not None:
        line = lines[key_line]
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        body = line[:-len(ending)] if ending else line
        comment_index = body.find("#")
        comment = ""
        if comment_index >= 0:
            comment = " " + body[comment_index:].lstrip()
            body = body[:comment_index]
        prefix_match = re.match(rf"(\s*{re.escape(key)}\s*=\s*)", body)
        prefix = prefix_match.group(1) if prefix_match else f"{key} = "
        lines[key_line] = prefix + encoded + comment + ending
        return "".join(lines)
    if section_start is not None:
        lines.insert(section_end, f"{key} = {encoded}{newline}")
        return "".join(lines)
    separator = "" if not text or text.endswith(("\n", "\r")) else newline
    return text + separator + f"[{section}]{newline}{key} = {encoded}{newline}"


def candidate_log_directories(codex_home: Path) -> list[Path]:
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    candidates = [codex_home / "log", codex_home / "logs", local / "OpenAI" / "Codex" / "logs"]
    packages = local / "Packages"
    try:
        if packages.exists():
            for package in packages.glob("OpenAI.Codex*"):
                candidates.extend([package / "LocalState", package / "LocalCache"])
    except OSError:
        pass
    return candidates


def scan_uac_logs(codex_home: Path, max_files: int = 200) -> dict[str, Any]:
    cutoff = time.time() - 14 * 24 * 60 * 60
    files: list[Path] = []
    for directory in candidate_log_directories(codex_home):
        try:
            exists = directory.exists()
        except OSError:
            exists = False
        if not exists:
            continue
        try:
            for path in directory.rglob("*"):
                if len(files) >= max_files:
                    break
                try:
                    if path.is_file() and path.suffix.lower() in {".log", ".txt", ".jsonl"} and path.stat().st_mtime >= cutoff:
                        files.append(path)
                except OSError:
                    continue
        except OSError:
            continue
    setup_hits = 0
    refresh_hits = 0
    ports: set[int] = set()
    for path in files:
        try:
            with path.open("rb") as handle:
                size = path.stat().st_size
                if size > 524288:
                    handle.seek(-524288, os.SEEK_END)
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        lowered = text.lower()
        setup_hits += lowered.count("codex-windows-sandbox-setup.exe")
        setup_hits += lowered.count("sandbox setup required")
        refresh_hits += lowered.count("setup refresh")
        for match in re.finditer(
            r"(?:stored_ports|desired_ports|proxy[_ -]?port|local[_ -]?port)[^0-9]{0,40}(\d{4,5})",
            lowered,
        ):
            port = int(match.group(1))
            if 1024 <= port <= 65535:
                ports.add(port)
    return {
        "recent_log_files_scanned": len(files),
        "sandbox_setup_markers": setup_hits,
        "setup_refresh_markers": refresh_hits,
        "distinct_dynamic_ports": len(ports),
        "dynamic_port_change_detected": len(ports) >= 2,
    }


def diagnose_uac(codex_home: Path) -> dict[str, Any]:
    config = codex_home / "config.toml"
    if not config.exists():
        return result(
            "diagnose-uac", "warning", "找不到 config.toml；未修改任何设置。",
            findings={"config_found": False}, next_steps=["确认 CODEX_HOME 后重试"], privacy="redacted",
        )
    values = parse_simple_toml(config)
    network_proxy = values.get(("features", "network_proxy"))
    network_access = values.get(("sandbox_workspace_write", "network_access"))
    windows_sandbox = values.get(("windows", "sandbox"))
    sandbox_mode = values.get(("", "sandbox_mode"))
    logs = scan_uac_logs(codex_home)
    conflict = network_proxy is True and (
        logs["dynamic_port_change_detected"]
        or logs["sandbox_setup_markers"] > 0
        or logs["setup_refresh_markers"] > 0
    )
    findings = {
        "config_found": True,
        "sandbox_mode": sandbox_mode,
        "windows_sandbox": windows_sandbox,
        "workspace_write_network_access": network_access,
        "experimental_network_proxy": network_proxy,
        "network_proxy_setup_conflict": conflict,
        **logs,
    }
    if conflict:
        status = "repairable"
        summary = "检测到实验性 network_proxy 与重复沙箱 setup/动态端口证据同时存在。"
        next_steps = ["运行 fix-uac --apply，然后完全重启 Codex"]
    elif network_proxy is True:
        status = "warning"
        summary = "network_proxy 已开启，但当前日志不足以证明它造成重复 UAC；不会自动修改。"
        next_steps = ["再次触发一次问题后重跑 diagnose-uac"]
    elif windows_sandbox == "elevated":
        status = "warning"
        summary = "Windows 沙箱处于 elevated；需要管理员 setup 的概率较高。"
        next_steps = ["阅读高级章节后再决定是否切换 unelevated"]
    else:
        status = "healthy"
        summary = "未检测到已知的 network_proxy 重复 setup 冲突。"
        next_steps = []
    return result("diagnose-uac", status, summary, findings=findings, next_steps=next_steps, privacy="redacted")


def fix_uac(
    codex_home: Path,
    data_home: Path,
    *,
    set_unelevated: bool,
    accept_weaker_isolation: bool,
) -> dict[str, Any]:
    if set_unelevated and not accept_weaker_isolation:
        raise DoctorError("切换 unelevated 必须同时添加 --accept-weaker-isolation。")
    diagnosis = diagnose_uac(codex_home)
    config = codex_home / "config.toml"
    if not config.exists():
        raise DoctorError("找不到 config.toml；已停止。")
    findings = diagnosis.get("findings", {})
    changes: list[str] = []
    original = config.read_text(encoding="utf-8")
    updated = original
    if findings.get("network_proxy_setup_conflict"):
        updated = set_toml_value(updated, "features", "network_proxy", False)
        changes.append("features.network_proxy: true -> false")
    if set_unelevated and findings.get("windows_sandbox") != "unelevated":
        updated = set_toml_value(updated, "windows", "sandbox", "unelevated")
        changes.append("windows.sandbox -> unelevated")
    if not changes:
        return result(
            "fix-uac", "healthy", "没有满足安全修改条件的设置；未修改 config.toml。",
            diagnosis=diagnosis,
        )
    backup_id = create_backup(data_home, codex_home, ["config"], "fix-uac")
    backup_dir = data_home / "backups" / backup_id
    temporary = config.with_name(config.name + f".doctor-{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, config)
        verify = parse_simple_toml(config)
        if "features.network_proxy: true -> false" in changes and verify.get(("features", "network_proxy")) is not False:
            raise DoctorError("写入后验证 network_proxy 失败。")
        if set_unelevated and verify.get(("windows", "sandbox")) != "unelevated":
            raise DoctorError("写入后验证 windows.sandbox 失败。")
        preserved_keys = (
            ("", "sandbox_mode"),
            ("sandbox_workspace_write", "network_access"),
        )
        if any(verify.get(key) != findings.get({
            ("", "sandbox_mode"): "sandbox_mode",
            ("sandbox_workspace_write", "network_access"): "workspace_write_network_access",
        }[key]) for key in preserved_keys):
            raise DoctorError("写入后发现非目标沙箱设置发生变化。")
    except Exception as exc:
        try:
            entries = load_backup_entries(backup_dir, expected_backup_id=backup_id)
            apply_backup_entries(codex_home, backup_dir, entries)
        except Exception as rollback_exc:
            raise DoctorError(
                "配置修复中断且自动回滚失败；请停止使用：" + redact_text(rollback_exc)
            ) from exc
        raise DoctorError("配置修复未完成，已自动恢复原文件：" + redact_text(exc)) from exc
    finally:
        temporary.unlink(missing_ok=True)
    return result(
        "fix-uac", "healthy", "配置修复完成。请完全退出并重新打开 Codex。",
        backup_id=backup_id,
        changes=changes,
        preserved={
            "sandbox_mode": verify.get(("", "sandbox_mode")),
            "workspace_write_network_access": verify.get(("sandbox_workspace_write", "network_access")),
        },
    )


def atomic_restore(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".doctor-restore-{os.getpid()}.tmp")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_sqlite_restore(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".doctor-restore-{os.getpid()}.tmp")
    try:
        temporary.unlink(missing_ok=True)
        sqlite_backup(source, temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def load_backup_entries(
    backup_dir: Path,
    *,
    expected_backup_id: str | None = None,
) -> list[dict[str, Any]]:
    manifest_path = backup_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DoctorError(f"备份清单无法读取：{exc}") from exc
    schema_version = manifest.get("schema_version")
    if schema_version not in {1, 2}:
        raise DoctorError("备份清单版本不受支持。")
    if expected_backup_id is not None and manifest.get("backup_id") != expected_backup_id:
        raise DoctorError("备份编号与清单不一致。")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise DoctorError("备份清单中没有可恢复文件。")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("key") not in BACKUP_FILE_NAMES:
            raise DoctorError("备份清单包含未知文件类型。")
        key = entry["key"]
        if key in seen:
            raise DoctorError("备份清单包含重复文件类型。")
        seen.add(key)
        if entry.get("stored") != BACKUP_FILE_NAMES[key]:
            raise DoctorError("备份文件名与清单不一致。")
        present = bool(entry.get("present", True))
        source = backup_dir / BACKUP_FILE_NAMES[key]
        if not present:
            if source.exists():
                raise DoctorError("备份清单与缺失文件状态不一致。")
        elif not source.is_file():
            raise DoctorError(f"备份文件缺失：{BACKUP_FILE_NAMES[key]}")
        elif schema_version == 2:
            expected_size = entry.get("size")
            expected_hash = entry.get("sha256")
            if not isinstance(expected_size, int) or expected_size < 0:
                raise DoctorError("备份文件大小记录无效。")
            if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
                raise DoctorError("备份文件哈希记录无效。")
            if source.stat().st_size != expected_size or file_sha256(source) != expected_hash:
                raise DoctorError(f"备份完整性校验失败：{BACKUP_FILE_NAMES[key]}")
        normalized.append({"key": key, "present": present})
    return normalized


def apply_backup_entries(
    codex_home: Path,
    backup_dir: Path,
    entries: list[dict[str, Any]],
) -> list[str]:
    targets = target_files(codex_home)
    restored: list[str] = []
    for entry in entries:
        key = entry["key"]
        target = targets[key]
        if not entry["present"]:
            target.unlink(missing_ok=True)
        else:
            source = backup_dir / BACKUP_FILE_NAMES[key]
            if key == "catalog":
                atomic_sqlite_restore(source, target)
            else:
                atomic_restore(source, target)
        restored.append(key)
    return restored


def restore_backup(codex_home: Path, data_home: Path, backup_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", backup_id):
        raise DoctorError("备份编号格式无效。")
    backups_root = (data_home / "backups").resolve()
    backup_dir = (backups_root / backup_id).resolve()
    if backup_dir.parent != backups_root or not backup_dir.is_dir():
        raise DoctorError("找不到指定备份编号。")
    entries = load_backup_entries(backup_dir, expected_backup_id=backup_id)
    keys = [entry["key"] for entry in entries]
    pre_restore_id = create_backup(data_home, codex_home, keys, "pre-restore")
    pre_restore_dir = data_home / "backups" / pre_restore_id
    try:
        restored = apply_backup_entries(codex_home, backup_dir, entries)
    except Exception as exc:
        try:
            rollback_entries = load_backup_entries(
                pre_restore_dir, expected_backup_id=pre_restore_id
            )
            apply_backup_entries(codex_home, pre_restore_dir, rollback_entries)
        except Exception as rollback_exc:
            raise DoctorError(
                "恢复中断且恢复前状态回滚失败；请停止使用：" + redact_text(rollback_exc)
            ) from exc
        raise DoctorError("恢复未完成，已回到恢复前状态：" + redact_text(exc)) from exc
    return result(
        "restore", "healthy", "备份恢复完成。请完全重启 Codex。",
        restored_backup_id=backup_id, pre_restore_backup_id=pre_restore_id, restored=restored,
    )


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob_from_bytes(payload: bytes) -> tuple[_DataBlob, Any]:
    buffer = ctypes.create_string_buffer(payload or b"\0")
    blob = _DataBlob(len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    return blob, buffer


def dpapi_protect(payload: bytes) -> bytes:
    if os.name != "nt":
        raise UnsupportedSchema("DPAPI 仅在 Windows 当前用户上下文中可用。")
    source, source_buffer = _blob_from_bytes(payload)
    output = _DataBlob()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(source), "CodexThreadDoctor", None, None, None, flags, ctypes.byref(output)
    )
    del source_buffer
    if not ok:
        raise DoctorError("DPAPI 加密失败。")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(output.pbData)


def dpapi_unprotect(payload: bytes) -> bytes:
    if os.name != "nt":
        raise UnsupportedSchema("DPAPI 仅在 Windows 当前用户上下文中可用。")
    source, source_buffer = _blob_from_bytes(payload)
    output = _DataBlob()
    flags = 0x1
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, flags, ctypes.byref(output)
    )
    del source_buffer
    if not ok:
        raise DoctorError("DPAPI 解密失败；数据可能属于其他 Windows 用户或已损坏。")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(output.pbData)


def read_encrypted_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    raw = path.read_bytes()
    if not raw.startswith(b"CTD4\0"):
        raise UnsupportedSchema("加密元数据格式不受支持。")
    try:
        value = json.loads(dpapi_unprotect(raw[5:]).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UnsupportedSchema("加密元数据无法解析。") from exc
    if not isinstance(value, dict):
        raise UnsupportedSchema("加密元数据顶层不是对象。")
    return value


def write_encrypted_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = b"CTD4\0" + dpapi_protect(plaintext)
    temporary = path.with_name(path.name + f".doctor-{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if read_encrypted_json(path) != value:
            raise DoctorError("加密元数据写入后验证失败。")
    finally:
        temporary.unlink(missing_ok=True)


def _parse_timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _retained(values: object, days: int, now: datetime) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    cutoff = now - timedelta(days=days)
    return [
        item for item in values
        if isinstance(item, dict)
        and (stamp := _parse_timestamp(item.get("recorded_at"))) is not None
        and stamp >= cutoff
    ]


def metadata_path(data_home: Path) -> Path:
    return data_home / "state" / "metadata.dpapi"


def update_metadata_snapshot(codex_home: Path, data_home: Path) -> dict[str, Any]:
    state_db = discover_state_db(codex_home)
    active, archived, subagents = read_thread_inventory(state_db)
    global_state = read_global_state(codex_home / ".codex-global-state.json") or {}
    projectless = set(string_list(global_state.get("projectless-thread-ids")))
    project_roots = registered_project_roots(global_state)
    now = datetime.now(timezone.utc)
    state = read_encrypted_json(metadata_path(data_home), {"schema_version": 1})
    snapshots = _retained(state.get("snapshots"), 30, now)
    records: list[dict[str, Any]] = []
    for thread in [*active, *archived, *subagents]:
        records.append({
            "task_id": thread.thread_id,
            "title": thread.title,
            "updated_at": thread.updated_at,
            "type": "subagent" if thread.thread_source == "subagent" else "user",
            "archived": thread.archived,
            "project_membership": "project" if is_registered_project_path(thread.cwd, project_roots)
            else "projectless" if thread.thread_id in projectless else "unmapped",
            "cwd_fingerprint": bytes_sha256(os.path.normcase(thread.cwd).encode("utf-8")),
            "source_exists": bool(thread.rollout_path and Path(normalize_cwd(thread.rollout_path)).exists()),
            "derived_index_expected": not thread.archived and thread.thread_source != "subagent",
        })
    snapshots.append({"recorded_at": utc_now(), "tasks": records})
    state.update({
        "schema_version": 1,
        "snapshots": snapshots,
        "events": _retained(state.get("events"), 7, now),
        "recovery_relations": state.get("recovery_relations", []),
    })
    write_encrypted_json(metadata_path(data_home), state)
    return {"tasks": len(records), "snapshots": len(snapshots), "encrypted": True}


def confirmation_path(data_home: Path) -> Path:
    return data_home / "state" / "confirmations.dpapi"


def issue_confirmation_code(
    data_home: Path,
    task_fingerprint: str,
    action: str,
    backup_id: str,
    state_fingerprint: str,
    ttl_seconds: int = 600,
) -> str:
    if not 1 <= ttl_seconds <= 600:
        raise DoctorError("确认码有效期不能超过10分钟。")
    now = datetime.now(timezone.utc)
    state = read_encrypted_json(confirmation_path(data_home), {"schema_version": 1, "records": []})
    records = []
    for item in state.get("records", []):
        if not isinstance(item, dict) or item.get("used"):
            continue
        expires = _parse_timestamp(item.get("expires_at"))
        if expires is not None and expires > now:
            records.append(item)
    code = f"{secrets.randbelow(10000):04d}"
    salt = secrets.token_hex(16)
    records.append({
        "code_hash": bytes_sha256(f"{salt}:{code}".encode("ascii")),
        "salt": salt,
        "task_fingerprint": task_fingerprint,
        "action": action,
        "backup_id": backup_id,
        "state_fingerprint": state_fingerprint,
        "issued_at": utc_now(),
        "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z"),
        "used": False,
    })
    write_encrypted_json(confirmation_path(data_home), {"schema_version": 1, "records": records})
    return code


def consume_confirmation_code(
    data_home: Path,
    code: str,
    task_fingerprint: str,
    action: str,
    backup_id: str,
    state_fingerprint: str,
) -> bool:
    state = read_encrypted_json(confirmation_path(data_home), {"schema_version": 1, "records": []})
    now = datetime.now(timezone.utc)
    matched = False
    for item in state.get("records", []):
        if not isinstance(item, dict) or item.get("used"):
            continue
        expires = _parse_timestamp(item.get("expires_at"))
        expected = bytes_sha256(f"{item.get('salt', '')}:{code}".encode("ascii", errors="ignore"))
        bound = (
            item.get("task_fingerprint") == task_fingerprint
            and item.get("action") == action
            and item.get("backup_id") == backup_id
            and item.get("state_fingerprint") == state_fingerprint
        )
        if expires is not None and expires > now and secrets.compare_digest(str(item.get("code_hash")), expected) and bound:
            item["used"] = True
            matched = True
            break
    write_encrypted_json(confirmation_path(data_home), state)
    return matched


def register_recovery_relation(
    data_home: Path,
    source_fingerprint: str,
    recovery_task_id: str,
    scope: str,
) -> bool:
    """Record a recovery copy once; returns False for an existing source/scope pair."""
    path = metadata_path(data_home)
    state = read_encrypted_json(path, {"schema_version": 1})
    relations = state.get("recovery_relations", [])
    if not isinstance(relations, list):
        raise UnsupportedSchema("恢复副本关系格式不受支持。")
    for item in relations:
        if (
            isinstance(item, dict)
            and item.get("source_fingerprint") == source_fingerprint
            and item.get("scope") == scope
        ):
            return False
    relations.append({
        "source_fingerprint": source_fingerprint,
        "recovery_task_id": recovery_task_id,
        "scope": scope,
        "recorded_at": utc_now(),
    })
    state.update({"schema_version": 1, "recovery_relations": relations})
    write_encrypted_json(path, state)
    return True


def _is_reparse_point(path: Path) -> bool:
    stat = path.lstat()
    return bool(getattr(stat, "st_file_attributes", 0) & 0x400) or path.is_symlink()


def validate_recovery_attachments(paths: list[Path], allowed_root: Path) -> dict[str, Any]:
    root = allowed_root.resolve()
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    total = 0
    banned_suffixes = {".sqlite", ".db", ".jsonl", ".log", ".key", ".pem", ".pfx", ".p12"}
    banned_names = {".env", "id_rsa", "id_ed25519"}
    for source in paths:
        try:
            if _is_reparse_point(source):
                raise DoctorError("重解析点或符号链接")
            resolved = source.resolve(strict=True)
            if not path_is_under(str(resolved), str(root)):
                raise DoctorError("不在允许目录内")
            if not resolved.is_file():
                raise DoctorError("不是普通文件")
            if resolved.name.lower() in banned_names or resolved.suffix.lower() in banned_suffixes:
                raise DoctorError("敏感或内部数据类型")
            size = resolved.stat().st_size
            if size > MAX_ATTACHMENT_BYTES:
                raise DoctorError("单个文件超过25MB")
            if total + size > MAX_ATTACHMENT_BATCH_BYTES:
                raise DoctorError("单次总计超过100MB")
            total += size
            accepted.append({"name": resolved.name, "size": size})
        except (OSError, DoctorError) as exc:
            rejected.append({"name": source.name, "reason": redact_text(exc)})
    return {"accepted": accepted, "rejected": rejected, "total_bytes": total}


def redacted_mobile_title(title: str) -> str:
    return "任务-" + bytes_sha256(title.encode("utf-8"))[:8]


def mobile_rescue_check(codex_home: Path, hours: int = 24) -> dict[str, Any]:
    if not 1 <= hours <= 168:
        raise DoctorError("移动端只读检查范围必须在1到168小时之间。")
    active, archived, _ = read_thread_inventory(discover_state_db(codex_home))
    global_state = read_global_state(codex_home / ".codex-global-state.json") or {}
    known = set(string_list(global_state.get("projectless-thread-ids")))
    hints = global_state.get("thread-workspace-root-hints", {})
    outputs = global_state.get("thread-projectless-output-directories", {})
    project_roots = registered_project_roots(global_state)
    cutoff = time.time() - hours * 3600
    tasks: list[dict[str, Any]] = []
    counts = {key: 0 for key in AUDIT_CATEGORIES}
    for thread in [*active, *archived]:
        if thread.updated_at < cutoff:
            continue
        issues: list[str] = []
        if thread.archived and thread.missing_desktop_registration:
            issues.append("archived_remote_threads")
        if (
            not thread.archived and thread.missing_desktop_registration
            and thread.thread_id not in known
            and not is_registered_project_path(thread.cwd, project_roots)
        ):
            issues.append("active_unmapped_projectless")
        if thread.rollout_path and not Path(normalize_cwd(thread.rollout_path)).exists():
            issues.append("mobile_source_missing")
        if thread.thread_id in known:
            hint = hints.get(thread.thread_id) if isinstance(hints, dict) else None
            output = outputs.get(thread.thread_id) if isinstance(outputs, dict) else None
            if (
                is_registered_project_path(thread.cwd, project_roots)
                or not isinstance(hint, str)
                or not isinstance(output, str)
                or not path_is_under(output, hint)
            ):
                issues.append("project_membership_mismatch")
        for issue in issues:
            counts[issue] += 1
        if issues:
            tasks.append({
                "title": redacted_mobile_title(thread.title),
                "updated_at": datetime.fromtimestamp(thread.updated_at, timezone.utc).isoformat().replace("+00:00", "Z"),
                "issues": issues,
            })
    requires_confirmation = counts["archived_remote_threads"] > 0 or counts["project_membership_mismatch"] > 0
    return result(
        "rescue-check", "warning" if requires_confirmation else "repairable" if counts["active_unmapped_projectless"] else "healthy",
        "Windows 主机已完成只读检查。" if tasks else "Windows 主机在线，最近记录未发现异常。",
        host_online=True,
        hours=hours,
        counts=counts,
        tasks=tasks,
        body_included=False,
        requires_confirmation=requires_confirmation,
        confirmation_ttl_minutes=10,
    )


@contextmanager
def process_lock(lock_path: Path, wait: bool = False) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    if os.name == "nt":
        mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError as exc:
            handle.close()
            raise DoctorError("另一个 Codex Thread Doctor 实例正在运行。") from exc
    try:
        yield
    finally:
        if os.name == "nt":
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        handle.close()


def append_watch_log(log_path: Path, line: str, max_bytes: int = 2 * 1024 * 1024) -> None:
    if log_path.exists() and log_path.stat().st_size >= max_bytes:
        rotated = log_path.with_suffix(log_path.suffix + ".1")
        rotated.unlink(missing_ok=True)
        os.replace(log_path, rotated)
    with log_path.open("a", encoding="utf-8", newline="\n") as log:
        log.write(line.rstrip("\r\n") + "\n")


def watch(codex_home: Path, data_home: Path, interval: float) -> None:
    log_dir = data_home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "watch.log"
    with process_lock(data_home / "locks" / "watch.lock"):
        append_watch_log(log_path, f"{utc_now()} watcher started interval={interval}")
        conflict_streak = 0
        paused_snapshot: FileSnapshot | None = None
        while True:
            try:
                global_state_path = codex_home / ".codex-global-state.json"
                if paused_snapshot is not None:
                    current = file_snapshot(global_state_path)
                    if snapshots_match(paused_snapshot, current):
                        time.sleep(max(60.0, interval))
                        continue
                    paused_snapshot = None
                    conflict_streak = 0
                if consume_self_write(global_state_path) or consume_self_write(codex_home / "session_index.jsonl"):
                    append_watch_log(log_path, f"{utc_now()} watcher ignored self write")
                    time.sleep(interval)
                    continue
                report = audit(codex_home, data_home)
                if watcher_safe_repair_available(report):
                    if not codex_state_is_quiet(codex_home, min(1.0, interval / 2)):
                        append_watch_log(log_path, f"{utc_now()} watcher deferred while Codex is active")
                        time.sleep(interval)
                        continue
                    repaired = repair_indexes(codex_home, data_home)
                    append_watch_log(
                        log_path, f"{utc_now()} {json.dumps(repaired, ensure_ascii=False)}"
                    )
                update_metadata_snapshot(codex_home, data_home)
                conflict_streak = 0
            except LiveStateConflict as exc:
                conflict_streak += 1
                record_live_state_conflict(data_home)
                append_watch_log(log_path, f"{utc_now()} {exc.code} attempt={conflict_streak}")
                if conflict_streak >= 3:
                    paused_snapshot = file_snapshot(codex_home / ".codex-global-state.json")
                    append_watch_log(log_path, f"{utc_now()} {exc.code} cooldown_until_state_changes")
            except Exception as exc:  # watcher must remain observable instead of silently dying
                append_watch_log(
                    log_path,
                    f"{utc_now()} failed {type(exc).__name__}: {redact_text(exc)}",
                )
            time.sleep(interval)


def watcher_safe_repair_available(report: dict[str, Any]) -> bool:
    if report.get("status") != "repairable":
        return False
    findings = report.get("findings", {})
    return any(int(findings.get(key, 0) or 0) > 0 for key in (
        "catalog_missing_or_stale",
        "session_index_missing_or_stale",
        "safe_projectless_mappings",
        "archived_catalog_entries",
    ))


WATCH_TASK_NAME = "Codex Thread Doctor Watch"


def watcher_is_installed() -> bool:
    if os.name != "nt":
        return False
    completed = subprocess.run(
        ["schtasks.exe", "/Query", "/TN", WATCH_TASK_NAME],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0


def install_auto_protection(entry_path: Path, data_home: Path, interval: int = 15) -> dict[str, Any]:
    if os.name != "nt":
        raise UnsupportedSchema("自动保护安装仅支持 Windows。")
    if not 5 <= interval <= 3600:
        raise DoctorError("自动保护检查间隔必须在5到3600秒之间。")
    install_dir = data_home / "bin"
    install_dir.mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False):
        installed = install_dir / "codex-thread-doctor.exe"
        shutil.copy2(entry_path, installed)
        command = [str(installed), "--watch", "--interval", str(interval)]
    else:
        installed = install_dir / "codex_thread_doctor.py"
        shutil.copy2(Path(__file__), installed)
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        command = [str(pythonw if pythonw.exists() else Path(sys.executable)), str(installed), "watch", "--apply", "--interval", str(interval)]
    task_command = subprocess.list2cmdline(command)
    completed = subprocess.run(
        [
            "schtasks.exe", "/Create", "/TN", WATCH_TASK_NAME,
            "/TR", task_command, "/SC", "ONLOGON", "/RL", "LIMITED", "/F",
        ],
        check=False,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0:
        raise DoctorError("无法安装当前用户级自动保护：" + redact_text(completed.stderr or completed.stdout))
    subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result(
        "install-watch", "healthy", "自动保护已为当前 Windows 用户开启。",
        requires_admin=False, interval_seconds=interval,
    )


def add_common_paths(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--codex-home", type=Path, default=default_codex_home(), help="Codex data directory")
    parser.add_argument("--data-home", type=Path, default=default_data_home(), help="Doctor backups/logs directory")
    parser.add_argument("--workspace-root", type=Path, help="Projectless output workspace root")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--output", type=Path, help="Also write a redacted JSON report")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codex-thread-doctor", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)

    audit_parser = commands.add_parser("audit", help="Read-only task-index audit")
    add_common_paths(audit_parser)

    repair = commands.add_parser("repair-index", help="Repair derived task indexes")
    add_common_paths(repair)
    repair.add_argument("--apply", action="store_true", help="Required to modify Codex files")

    diagnose = commands.add_parser("diagnose-uac", help="Read-only repeated-UAC diagnosis")
    add_common_paths(diagnose)

    fix = commands.add_parser("fix-uac", help="Apply a narrowly scoped UAC configuration fix")
    add_common_paths(fix)
    fix.add_argument("--apply", action="store_true", help="Required to modify config.toml")
    fix.add_argument("--set-unelevated", action="store_true", help="Advanced: use unelevated Windows sandbox")
    fix.add_argument(
        "--accept-weaker-isolation", action="store_true",
        help="Required acknowledgment when --set-unelevated is used",
    )

    restore = commands.add_parser("restore", help="Restore an automatic backup")
    add_common_paths(restore)
    restore.add_argument("--backup", required=True, help="Backup ID shown by a repair command")
    restore.add_argument("--apply", action="store_true", help="Required to overwrite current files")

    watcher = commands.add_parser("watch", help="Continuously audit and repair indexes")
    add_common_paths(watcher)
    watcher.add_argument("--apply", action="store_true", help="Required for automatic repairs")
    watcher.add_argument("--interval", type=float, default=15.0, help="Seconds between checks (minimum 5)")

    rescue = commands.add_parser("rescue-check", help="Read-only mobile rescue audit")
    add_common_paths(rescue)
    rescue.add_argument("--hours", type=int, default=24, help="Recent time window (1-168 hours)")

    metadata = commands.add_parser("metadata-refresh", help="Refresh encrypted metadata snapshot")
    add_common_paths(metadata)
    metadata.add_argument("--apply", action="store_true", help="Required to write DPAPI metadata")
    return parser


def write_report(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def emit(payload: dict[str, Any], *, json_output: bool, output: Path | None) -> None:
    if output:
        write_report(output, payload)
    if json_output:
        print(json.dumps(payload, ensure_ascii=False))
        return
    print(f"[{payload['status']}] {payload['summary']}")
    findings = payload.get("findings")
    if isinstance(findings, dict):
        for key, value in findings.items():
            print(f"  {key}: {value}")
    changes = payload.get("changes")
    if isinstance(changes, dict):
        for key, value in changes.items():
            print(f"  {key}: {value}")
    elif isinstance(changes, list):
        for value in changes:
            print(f"  changed: {value}")
    if payload.get("backup_id"):
        print(f"  backup_id: {payload['backup_id']}")
    if payload.get("pre_restore_backup_id"):
        print(f"  pre_restore_backup_id: {payload['pre_restore_backup_id']}")
    if output:
        print(f"  report_written: {output}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    json_output = bool(getattr(args, "json", False))
    output = getattr(args, "output", None)
    try:
        codex_home = args.codex_home.expanduser().resolve()
        data_home = args.data_home.expanduser().resolve()
        workspace_root = getattr(args, "workspace_root", None)
        if workspace_root is not None:
            workspace_root = workspace_root.expanduser().resolve()
        if args.command == "audit":
            payload = audit(codex_home, data_home, workspace_root)
        elif args.command == "repair-index":
            if not args.apply:
                raise DoctorError("repair-index 是修改命令；请先运行 audit，再明确添加 --apply。")
            if not codex_state_is_quiet(codex_home):
                raise DoctorError("Codex 仍在运行或占用状态文件；未创建锁、备份或修改。请完全关闭 Codex 后重试。")
            with process_lock(data_home / "locks" / "repair.lock", wait=True):
                payload = repair_indexes(codex_home, data_home, workspace_root)
        elif args.command == "diagnose-uac":
            payload = diagnose_uac(codex_home)
        elif args.command == "fix-uac":
            if not args.apply:
                raise DoctorError("fix-uac 是修改命令；请先运行 diagnose-uac，再明确添加 --apply。")
            with process_lock(data_home / "locks" / "repair.lock", wait=True):
                payload = fix_uac(
                    codex_home, data_home,
                    set_unelevated=args.set_unelevated,
                    accept_weaker_isolation=args.accept_weaker_isolation,
                )
        elif args.command == "restore":
            if not args.apply:
                raise DoctorError("restore 会覆盖当前文件；请确认备份编号并添加 --apply。")
            with process_lock(data_home / "locks" / "repair.lock", wait=True):
                payload = restore_backup(codex_home, data_home, args.backup)
        elif args.command == "watch":
            if not args.apply:
                raise DoctorError("watch 会自动修复；必须明确添加 --apply。")
            watch(codex_home, data_home, max(5.0, args.interval))
            return 0
        elif args.command == "rescue-check":
            payload = mobile_rescue_check(codex_home, args.hours)
        elif args.command == "metadata-refresh":
            if not args.apply:
                raise DoctorError("metadata-refresh 会写入本机 DPAPI 元数据；必须明确添加 --apply。")
            details = update_metadata_snapshot(codex_home, data_home)
            payload = result("metadata-refresh", "healthy", "加密元数据快照已更新。", details=details)
        else:
            parser.error("unknown command")
            return 40
    except UnsupportedSchema as exc:
        payload = result(
            args.command,
            "unsupported",
            redact_text(exc),
            next_steps=["不要强行修改；提交脱敏报告"],
            privacy="redacted",
        )
    except (DoctorError, FileNotFoundError, PermissionError, sqlite3.Error, OSError, json.JSONDecodeError) as exc:
        payload = result(
            args.command,
            "failed",
            redact_text(exc),
            next_steps=["关闭 Codex 后重试，或提交脱敏报告"],
            privacy="redacted",
            error_code=getattr(exc, "code", None),
        )
    emit(payload, json_output=json_output, output=output)
    return EXIT_CODES.get(payload["status"], 40)


if __name__ == "__main__":
    raise SystemExit(main())
