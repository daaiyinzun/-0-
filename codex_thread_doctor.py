#!/usr/bin/env python3
"""Audit and repair selected Codex Desktop local-state problems on Windows."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt


VERSION = "0.3.0"
REPORT_SCHEMA_VERSION = 1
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


class DoctorError(RuntimeError):
    pass


class UnsupportedSchema(DoctorError):
    pass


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


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def default_data_home() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return base / "CodexThreadDoctor"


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
        raise DoctorError("æ‰¾ä¸åˆ° state_*.sqliteã€‚è¯·ç¡®è®¤ CODEX_HOMEï¼Œæˆ–å…ˆå¯åŠ¨ä¸€æ¬¡ Codexã€‚")
    candidate = candidates[0]
    try:
        with closing(connect_ro(candidate)) as con:
            columns = table_columns(con, "threads")
    except sqlite3.Error as exc:
        raise UnsupportedSchema(
            f"æœ€æ–°çŠ¶æ€æ•°æ®åº“ {candidate.name} æ— æ³•è¯»å–ï¼›ä¸ä¼šå›é€€åˆ°æ—§ç‰ˆæœ¬ã€‚"
        ) from exc
    missing = EXPECTED_THREAD_COLUMNS - columns
    if missing:
        raise UnsupportedSchema(
            f"æœ€æ–°çŠ¶æ€æ•°æ®åº“ {candidate.name} çš„ threads ç»“æ„ä¸å—æ”¯æŒï¼›"
            "ä¸ä¼šä½¿ç”¨å¯èƒ½è¿‡æœŸçš„æ—§æ•°æ®åº“ã€‚"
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


def read_source_threads(state_db: Path) -> tuple[list[ThreadRow], list[str]]:
    with closing(connect_ro(state_db)) as con:
        columns = table_columns(con, "threads")
        missing = EXPECTED_THREAD_COLUMNS - columns
        if missing:
            raise UnsupportedSchema(f"threads ç¼ºå°‘å­—æ®µï¼š{sorted(missing)}")
        created_ms = "created_at_ms" if "created_at_ms" in columns else "NULL AS created_at_ms"
        updated_ms = "updated_at_ms" if "updated_at_ms" in columns else "NULL AS updated_at_ms"
        rollout = "rollout_path" if "rollout_path" in columns else "NULL AS rollout_path"
        rows = con.execute(
            f"""
            SELECT id, title, first_user_message, created_at, updated_at,
                   {created_ms}, {updated_ms}, cwd, source, model_provider,
                   git_branch, archived, thread_source, {rollout}
            FROM threads
            WHERE thread_source = 'user'
               OR (thread_source IS NULL AND source NOT LIKE '{{%')
            ORDER BY updated_at ASC, id ASC
            """
        ).fetchall()

    active: list[ThreadRow] = []
    archived: list[str] = []
    for row in rows:
        if int(row["archived"] or 0):
            archived.append(str(row["id"]))
            continue
        cwd = normalize_cwd(row["cwd"])
        created = float(row["created_at_ms"] or 0) / 1000 or float(row["created_at"] or 0)
        updated = float(row["updated_at_ms"] or 0) / 1000 or float(row["updated_at"] or 0)
        active.append(ThreadRow(
            thread_id=str(row["id"]),
            title=normalize_title(row["title"], row["first_user_message"], cwd),
            created_at=created,
            updated_at=updated,
            cwd=cwd,
            source_kind=source_kind(row["source"]),
            model_provider=str(row["model_provider"] or ""),
            git_branch=row["git_branch"],
            missing_desktop_registration=row["thread_source"] is None,
            rollout_path=str(row["rollout_path"]) if row["rollout_path"] else None,
        ))
    return active, archived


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
            detail.append(f"ç¼ºå°‘å­—æ®µ {sorted(missing)}")
        if not required_tables <= tables:
            detail.append(f"ç¼ºå°‘è¡¨ {sorted(required_tables - tables)}")
        raise UnsupportedSchema("local_thread_catalog ç»“æ„ä¸å—æ”¯æŒï¼š" + "ï¼›".join(detail))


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


def read_global_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UnsupportedSchema(f".codex-global-state.json æ— æ³•è§£æï¼š{exc}") from exc
    if not isinstance(value, dict):
        raise UnsupportedSchema(".codex-global-state.json é¡¶å±‚ä¸æ˜¯å¯¹è±¡")
    return value


def inspect_indexes(codex_home: Path) -> tuple[dict[str, int], list[ThreadRow], list[str]]:
    state_db = discover_state_db(codex_home)
    catalog_db = catalog_path(codex_home)
    if not catalog_db.exists():
        raise DoctorError("æ‰¾ä¸åˆ° sqlite/codex-dev.dbã€‚è¯·å…ˆå®Œæ•´å¯åŠ¨ä¸€æ¬¡ Codexã€‚")
    threads, archived = read_source_threads(state_db)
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
            or float(row["source_created_at"] or 0) != thread.created_at
            or float(row["source_updated_at"] or 0) != thread.updated_at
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
    if global_state is not None:
        ids = global_state.get("projectless-thread-ids", [])
        hints = global_state.get("thread-workspace-root-hints", {})
        outputs = global_state.get("thread-projectless-output-directories", {})
        if not isinstance(ids, list) or not isinstance(hints, dict) or not isinstance(outputs, dict):
            raise UnsupportedSchema("projectless æ˜ å°„æ ¼å¼ä¸å—æ”¯æŒ")
        known_ids = {item for item in ids if isinstance(item, str)}
        roots = {item for item in hints.values() if isinstance(item, str) and item}
        for thread in threads:
            if not thread.missing_desktop_registration or thread.thread_id in known_ids:
                continue
            root = choose_workspace_root(thread.cwd, roots)
            if root and looks_like_generated_projectless(thread.cwd, root):
                projectless_missing += 1

    rollout_missing = sum(
        1 for thread in threads
        if thread.rollout_path and not Path(normalize_cwd(thread.rollout_path)).exists()
    )
    findings = {
        "materialized_user_threads": len(threads),
        "catalog_missing_or_stale": stale_catalog,
        "session_index_missing_or_stale": stale_index,
        "projectless_mappings_missing": projectless_missing,
        "archived_catalog_entries": archived_catalog,
        "referenced_rollouts_missing": rollout_missing,
    }
    return findings, threads, archived


def audit(codex_home: Path) -> dict[str, Any]:
    findings, _, _ = inspect_indexes(codex_home)
    repair_count = sum(findings[key] for key in (
        "catalog_missing_or_stale", "session_index_missing_or_stale",
        "projectless_mappings_missing", "archived_catalog_entries",
    ))
    if repair_count:
        status = "repairable"
        summary = "æ£€æµ‹åˆ°å·²è½åœ°ä¼šè¯çš„æ´¾ç”Ÿç´¢å¼•ä¸ä¸€è‡´ï¼Œå¯ä»¥ä¿®å¤ã€‚"
        next_steps = ["å…³é—­ Codex åè¿è¡Œ repair-index --apply", "é‡æ–°æ‰“å¼€ Codex å¹¶æ ¸å¯¹ä¾§è¾¹æ "]
    elif findings["referenced_rollouts_missing"]:
        status = "warning"
        summary = "ç´¢å¼•ä¸€è‡´ï¼Œä½†æœ‰çŠ¶æ€è®°å½•å¼•ç”¨çš„ rollout æ–‡ä»¶ä¸å­˜åœ¨ã€‚"
        next_steps = ["ä¸è¦ä¼ªé€ ä¼šè¯ï¼›ä¿ç•™è¯Šæ–­æŠ¥å‘Šå¹¶é‡æ–°å‘é€æ‰‹æœºä»»åŠ¡"]
    else:
        status = "healthy"
        summary = "æœªå‘ç°å¯ä¿®å¤çš„æœ¬åœ°ä»»åŠ¡ç´¢å¼•ä¸ä¸€è‡´ã€‚"
        next_steps = []
    return result("audit", status, summary, findings=findings, next_steps=next_steps, privacy="redacted")


def sqlite_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
   ïm:¶‰Ëkºwµç}É­ÍÁ…•}İÉ¥Ñ”ˆ°€‰¹•Ñİ½É­}…•ÍÌˆ¤è€‰İ½É­ÍÁ…•}İÉ¥Ñ•}¹•Ñİ½É­}…•ÍÌˆ°(€€€€€€€õm­•åt¤™½È­•ä¥¸ÁÉ•Í•ÉÙ•‘}­•åÌ¤è(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–g–—–B;–>G:Ã¦v{n»š‚šÊgºÇ¢ºûö»–>GR–>c–2[ˆ¤(€€€•á•ÁĞá•ÁÑ¥½¸…Ì•áŒè(€€€€€€€ÑÉäè(€€€€€€€€€€€•¹ÑÉ¥•Ì€ô±½…‘}‰…­ÕÁ}•¹ÑÉ¥•Ì¡‰…­ÕÁ}‘¥È°•áÁ•Ñ•‘}‰…­ÕÁ}¥õ‰…­ÕÁ}¥¤(€€€€€€€€€€€…ÁÁ±å}‰…­ÕÁ}•¹ÑÉ¥•Ì¡½‘•á}¡½µ”°‰…­ÕÁ}‘¥È°•¹ÑÉ¥•Ì¤(€€€€€€€•á•ÁĞá•ÁÑ¥½¸…ÌÉ½±±‰…­}•áŒè(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È (€€€€€€€€€€€€€€€€‹¦7ö»’ş»–’7’â·šZ·’âS¢«–*£–n{šîk–’Ç¢Ò—¾òo¢¾ß–sš¶‹’öÿR£¾òhˆ€¬É•‘…Ñ}Ñ•áĞ¡É½±±‰…­}•áŒ¤(€€€€€€€€€€€€¤™É½´•áŒ(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹¦7ö»’ş»–’7šr«–º3š"C¾ò3–ŞË¢«–*£š‹–’7–:šZ’îÛ¾òhˆ€¬É•‘…Ñ}Ñ•áĞ¡•áŒ¤¤™É½´•áŒ(€€€™¥¹…±±äè(€€€€€€€Ñ•µÁ½É…Éä¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€É•ÑÕÉ¸É•ÍÕ±Ğ (€€€€€€€€‰™¥àµÕ…Œˆ°€‰¡•…±Ñ¡äˆ°€‹¦7ö»’ş»–’7–º3š"C¢¾ß–º3–£¦–ë–æÛ¦7šZÃš&O–ò ½‘•ãˆ°(€€€€€€€‰…­ÕÁ}¥õ‰…­ÕÁ}¥°(€€€€€€€¡…¹•Ìõ¡…¹•Ì°(€€€€€€€ÁÉ•Í•ÉÙ•õì(€€€€€€€€€€€€‰Í…¹‘‰½á}µ½‘”ˆèÙ•É¥™ä¹•Ğ  ˆˆ°€‰Í…¹‘‰½á}µ½‘”ˆ¤¤°(€€€€€€€€€€€€‰İ½É­ÍÁ…•}İÉ¥Ñ•}¹•Ñİ½É­}…•ÍÌˆèÙ•É¥™ä¹•Ğ  ‰Í…¹‘‰½á}İ½É­ÍÁ…•}İÉ¥Ñ”ˆ°€‰¹•Ñİ½É­}…•ÍÌˆ¤¤°(€€€€€€€ô°(€€€€¤(()‘•˜…Ñ½µ¥}É•ÍÑ½É”¡Í½ÕÉ”èA…Ñ °Ñ…É•ĞèA…Ñ ¤€´ø9½¹”è(€€€Ñ…É•Ğ¹Á…É•¹Ğ¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€Ñ•µÁ½É…Éä€ôÑ…É•Ğ¹İ¥Ñ¡}¹…µ”¡Ñ…É•Ğ¹¹…µ”€¬˜ˆ¹‘½Ñ½ÈµÉ•ÍÑ½É”µí½Ì¹•ÑÁ¥ ¥ô¹ÑµÀˆ¤(€€€ÑÉäè(€€€€€€€Í¡ÕÑ¥°¹½ÁäÈ¡Í½ÕÉ”°Ñ•µÁ½É…Éä¤(€€€€€€€½Ì¹É•Á±…”¡Ñ•µÁ½É…Éä°Ñ…É•Ğ¤(€€€™¥¹…±±äè(€€€€€€€Ñ•µÁ½É…Éä¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(()‘•˜…Ñ½µ¥}ÍÅ±¥Ñ•}É•ÍÑ½É”¡Í½ÕÉ”èA…Ñ °Ñ…É•ĞèA…Ñ ¤€´ø9½¹”è(€€€Ñ…É•Ğ¹Á…É•¹Ğ¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€Ñ•µÁ½É…Éä€ôÑ…É•Ğ¹İ¥Ñ¡}¹…µ”¡Ñ…É•Ğ¹¹…µ”€¬˜ˆ¹‘½Ñ½ÈµÉ•ÍÑ½É”µí½Ì¹•ÑÁ¥ ¥ô¹ÑµÀˆ¤(€€€ÑÉäè(€€€€€€€Ñ•µÁ½É…Éä¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€€€€€ÍÅ±¥Ñ•}‰…­ÕÀ¡Í½ÕÉ”°Ñ•µÁ½É…Éä¤(€€€€€€€½Ì¹É•Á±…”¡Ñ•µÁ½É…Éä°Ñ…É•Ğ¤(€€€™¥¹…±±äè(€€€€€€€Ñ•µÁ½É…Éä¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(()‘•˜±½…‘}‰…­ÕÁ}•¹ÑÉ¥•Ì (€€€‰…­ÕÁ}‘¥ÈèA…Ñ °(€€€€¨°(€€€•áÁ•Ñ•‘}‰…­ÕÁ}¥èÍÑÈğ9½¹”€ô9½¹”°(¤€´ø±¥ÍÑm‘¥ÑmÍÑÈ°¹åutè(€€€µ…¹¥™•ÍÑ}Á…Ñ €ô‰…­ÕÁ}‘¥È€¼€‰µ…¹¥™•ÍĞ¹©Í½¸ˆ(€€€ÑÉäè(€€€€€€€µ…¹¥™•ÍĞ€ô©Í½¸¹±½…‘Ì¡µ…¹¥™•ÍÑ}Á…Ñ ¹É•…‘}Ñ•áĞ¡•¹½‘¥¹œô‰ÕÑ˜´àˆ¤¤(€€€•á•ÁĞ€¡=MÉÉ½È°©Í½¸¹)M=9•½‘•ÉÉ½È¤…Ì•áŒè(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È¡˜‹–’’î÷šâ–6Wš^ƒšÎW¢¾ï–>[¾òií•áôˆ¤™É½´•áŒ(€€€Í¡•µ…}Ù•ÉÍ¥½¸€ôµ…¹¥™•ÍĞ¹•Ğ ‰Í¡•µ…}Ù•ÉÍ¥½¸ˆ¤(€€€¥˜Í¡•µ…}Ù•ÉÍ¥½¸¹½Ğ¥¸ìÄ°€Éôè(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šâ–6W&#šr³’â7–>_šR¿š2ˆ¤(€€€¥˜•áÁ•Ñ•‘}‰…­ÕÁ}¥¥Ì¹½Ğ9½¹”…¹µ…¹¥™•ÍĞ¹•Ğ ‰‰…­ÕÁ}¥ˆ¤€„ô•áÁ•Ñ•‘}‰…­ÕÁ}¥è(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷ò[–>ß’â;šâ–6W’â7’â¢Óˆ¤(€€€•¹ÑÉ¥•Ì€ôµ…¹¥™•ÍĞ¹•Ğ ‰™¥±•Ìˆ¤(€€€¥˜¹½Ğ¥Í¥¹ÍÑ…¹”¡•¹ÑÉ¥•Ì°±¥ÍĞ¤½È¹½Ğ•¹ÑÉ¥•Ìè(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šâ–6W’â·šÊ‡šr'–>¿š‹–’7šZ’îÛˆ¤(€€€¹½Éµ…±¥é•è±¥ÍÑm‘¥ÑmÍÑÈ°¹åut€ômt(€€€Í••¸èÍ•ÑmÍÑÉt€ôÍ•Ğ ¤(€€€™½È•¹ÑÉä¥¸•¹ÑÉ¥•Ìè(€€€€€€€¥˜¹½Ğ¥Í¥¹ÍÑ…¹”¡•¹ÑÉä°‘¥Ğ¤½È•¹ÑÉä¹•Ğ ‰­•äˆ¤¹½Ğ¥¸	-UA}%1}95Lè(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šâ–6W–2–B¯šr«~—šZ’îÛÆï–z/ˆ¤(€€€€€€€­•ä€ô•¹ÑÉål‰­•ä‰t(€€€€€€€¥˜­•ä¥¸Í••¸è(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šâ–6W–2–B¯¦7–’7šZ’îÛÆï–z/ˆ¤(€€€€€€€Í••¸¹…‘¡­•ä¤(€€€€€€€¥˜•¹ÑÉä¹•Ğ ‰ÍÑ½É•ˆ¤€„ô	-UA}%1}95Mm­•åtè(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šZ’îÛ–B7’â;šâ–6W’â7’â¢Óˆ¤(€€€€€€€ÁÉ•Í•¹Ğ€ô‰½½°¡•¹ÑÉä¹•Ğ ‰ÁÉ•Í•¹Ğˆ°QÉÕ”¤¤(€€€€€€€Í½ÕÉ”€ô‰…­ÕÁ}‘¥È€¼	-UA}%1}95Mm­•åt(€€€€€€€¥˜¹½ĞÁÉ•Í•¹Ğè(€€€€€€€€€€€¥˜Í½ÕÉ”¹•á¥ÍÑÌ ¤è(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šâ–6W’â;òë–’ÇšZ’îÛ*Ûš’â7’â¢Óˆ¤(€€€€€€€•±¥˜¹½ĞÍ½ÕÉ”¹¥Í}™¥±” ¤è(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È¡˜‹–’’î÷šZ’îÛòë–’Ç¾òií	-UA}%1}95Mm­•åuôˆ¤(€€€€€€€•±¥˜Í¡•µ…}Ù•ÉÍ¥½¸€ôô€Èè(€€€€€€€€€€€•áÁ•Ñ•‘}Í¥é”€ô•¹ÑÉä¹•Ğ ‰Í¥é”ˆ¤(€€€€€€€€€€€•áÁ•Ñ•‘}¡…Í €ô•¹ÑÉä¹•Ğ ‰Í¡„ÈÔØˆ¤(€€€€€€€€€€€¥˜¹½Ğ¥Í¥¹ÍÑ…¹”¡•áÁ•Ñ•‘}Í¥é”°¥¹Ğ¤½È•áÁ•Ñ•‘}Í¥é”€ğ€Àè(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šZ’îÛ–’Ÿ–Â?¢ºÃ–öWš^ƒšV#ˆ¤(€€€€€€€€€€€¥˜¹½Ğ¥Í¥¹ÍÑ…¹”¡•áÁ•Ñ•‘}¡…Í °ÍÑÈ¤½È¹½ĞÉ”¹™Õ±±µ…Ñ ¡È‰lÀ´å„µ™uìØÑôˆ°•áÁ•Ñ•‘}¡…Í ¤è(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷šZ’îÛ–N#–â3¢ºÃ–öWš^ƒšV#ˆ¤(€€€€€€€€€€€¥˜Í½ÕÉ”¹ÍÑ…Ğ ¤¹ÍÑ}Í¥é”€„ô•áÁ•Ñ•‘}Í¥é”½È™¥±•}Í¡„ÈÔØ¡Í½ÕÉ”¤€„ô•áÁ•Ñ•‘}¡…Í è(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È¡˜‹–’’î÷–º3šVÓšŸš‚‡¦ª3–’Ç¢Ò—¾òií	-UA}%1}95Mm­•åuôˆ¤(€€€€€€€¹½Éµ…±¥é•¹…ÁÁ•¹¡ì‰­•äˆè­•ä°€‰ÁÉ•Í•¹ĞˆèÁÉ•Í•¹Ñô¤(€€€É•ÑÕÉ¸¹½Éµ…±¥é•(()‘•˜…ÁÁ±å}‰…­ÕÁ}•¹ÑÉ¥•Ì (€€€½‘•á}¡½µ”èA…Ñ °(€€€‰…­ÕÁ}‘¥ÈèA…Ñ °(€€€•¹ÑÉ¥•Ìè±¥ÍÑm‘¥ÑmÍÑÈ°¹åut°(¤€´ø±¥ÍÑmÍÑÉtè(€€€Ñ…É•ÑÌ€ôÑ…É•Ñ}™¥±•Ì¡½‘•á}¡½µ”¤(€€€É•ÍÑ½É•è±¥ÍÑmÍÑÉt€ômt(€€€™½È•¹ÑÉä¥¸•¹ÑÉ¥•Ìè(€€€€€€€­•ä€ô•¹ÑÉål‰­•ä‰t(€€€€€€€Ñ…É•Ğ€ôÑ…É•ÑÍm­•åt(€€€€€€€¥˜¹½Ğ•¹ÑÉål‰ÁÉ•Í•¹Ğ‰tè(€€€€€€€€€€€Ñ…É•Ğ¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€€€€€•±Í”è(€€€€€€€€€€€Í½ÕÉ”€ô‰…­ÕÁ}‘¥È€¼	-UA}%1}95Mm­•åt(€€€€€€€€€€€¥˜­•ä€ôô€‰…Ñ…±½œˆè(€€€€€€€€€€€€€€€…Ñ½µ¥}ÍÅ±¥Ñ•}É•ÍÑ½É”¡Í½ÕÉ”°Ñ…É•Ğ¤(€€€€€€€€€€€•±Í”è(€€€€€€€€€€€€€€€…Ñ½µ¥}É•ÍÑ½É”¡Í½ÕÉ”°Ñ…É•Ğ¤(€€€€€€€É•ÍÑ½É•¹…ÁÁ•¹¡­•ä¤(€€€É•ÑÕÉ¸É•ÍÑ½É•(()‘•˜É•ÍÑ½É•}‰…­ÕÀ¡½‘•á}¡½µ”èA…Ñ °‘…Ñ…}¡½µ”èA…Ñ °‰…­ÕÁ}¥èÍÑÈ¤€´ø‘¥ÑmÍÑÈ°¹åtè(€€€¥˜¹½ĞÉ”¹™Õ±±µ…Ñ ¡È‰mµi„µèÀ´ä¹|µt¬ˆ°‰…­ÕÁ}¥¤è(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–’’î÷ò[–>ßš‚ó–ò?š^ƒšV#ˆ¤(€€€‰…­ÕÁÍ}É½½Ğ€ô€¡‘…Ñ…}¡½µ”€¼€‰‰…­ÕÁÌˆ¤¹É•Í½±Ù” ¤(€€€‰…­ÕÁ}‘¥È€ô€¡‰…­ÕÁÍ}É½½Ğ€¼‰…­ÕÁ}¥¤¹É•Í½±Ù” ¤(€€€¥˜‰…­ÕÁ}‘¥È¹Á…É•¹Ğ€„ô‰…­ÕÁÍ}É½½Ğ½È¹½Ğ‰…­ÕÁ}‘¥È¹¥Í}‘¥È ¤è(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹š&û’â7–"Ãš2–ºk–’’î÷ò[–>ßˆ¤(€€€•¹ÑÉ¥•Ì€ô±½…‘}‰…­ÕÁ}•¹ÑÉ¥•Ì¡‰…­ÕÁ}‘¥È°•áÁ•Ñ•‘}‰…­ÕÁ}¥õ‰…­ÕÁ}¥¤(€€€­•åÌ€ôm•¹ÑÉål‰­•ä‰t™½È•¹ÑÉä¥¸•¹ÑÉ¥•Ít(€€€ÁÉ•}É•ÍÑ½É•}¥€ôÉ•…Ñ•}‰…­ÕÀ¡‘…Ñ…}¡½µ”°½‘•á}¡½µ”°­•åÌ°€‰ÁÉ”µÉ•ÍÑ½É”ˆ¤(€€€ÁÉ•}É•ÍÑ½É•}‘¥È€ô‘…Ñ…}¡½µ”€¼€‰‰…­ÕÁÌˆ€¼ÁÉ•}É•ÍÑ½É•}¥(€€€ÑÉäè(€€€€€€€É•ÍÑ½É•€ô…ÁÁ±å}‰…­ÕÁ}•¹ÑÉ¥•Ì¡½‘•á}¡½µ”°‰…­ÕÁ}‘¥È°•¹ÑÉ¥•Ì¤(€€€•á•ÁĞá•ÁÑ¥½¸…Ì•áŒè(€€€€€€€ÑÉäè(€€€€€€€€€€€É½±±‰…­}•¹ÑÉ¥•Ì€ô±½…‘}‰…­ÕÁ}•¹ÑÉ¥•Ì (€€€€€€€€€€€€€€€ÁÉ•}É•ÍÑ½É•}‘¥È°•áÁ•Ñ•‘}‰…­ÕÁ}¥õÁÉ•}É•ÍÑ½É•}¥(€€€€€€€€€€€€¤(€€€€€€€€€€€…ÁÁ±å}‰…­ÕÁ}•¹ÑÉ¥•Ì¡½‘•á}¡½µ”°ÁÉ•}É•ÍÑ½É•}‘¥È°É½±±‰…­}•¹ÑÉ¥•Ì¤(€€€€€€€•á•ÁĞá•ÁÑ¥½¸…ÌÉ½±±‰…­}•áŒè(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È (€€€€€€€€€€€€€€€€‹š‹–’7’â·šZ·’âSš‹–’7–&7*Ûš–n{šîk–’Ç¢Ò—¾òo¢¾ß–sš¶‹’öÿR£¾òhˆ€¬É•‘…Ñ}Ñ•áĞ¡É½±±‰…­}•áŒ¤(€€€€€€€€€€€€¤™É½´•áŒ(€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹š‹–’7šr«–º3š"C¾ò3–ŞË–n{–"Ãš‹–’7–&7*Ûš¾òhˆ€¬É•‘…Ñ}Ñ•áĞ¡•áŒ¤¤™É½´•áŒ(€€€É•ÑÕÉ¸É•ÍÕ±Ğ (€€€€€€€€‰É•ÍÑ½É”ˆ°€‰¡•…±Ñ¡äˆ°€‹–’’î÷š‹–’7–º3š"C¢¾ß–º3–£¦7–B¼½‘•ãˆ°(€€€€€€€É•ÍÑ½É•‘}‰…­ÕÁ}¥õ‰…­ÕÁ}¥°ÁÉ•}É•ÍÑ½É•}‰…­ÕÁ}¥õÁÉ•}É•ÍÑ½É•}¥°É•ÍÑ½É•õÉ•ÍÑ½É•°(€€€€¤(()½¹Ñ•áÑµ…¹…•È)‘•˜ÁÉ½•ÍÍ}±½¬¡±½­}Á…Ñ èA…Ñ °İ…¥Ğè‰½½°€ô…±Í”¤€´ø%Ñ•É…Ñ½Ém9½¹•tè(€€€±½­}Á…Ñ ¹Á…É•¹Ğ¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€¡…¹‘±”€ô±½­}Á…Ñ ¹½Á•¸ ‰„­ˆˆ¤(€€€¥˜¡…¹‘±”¹Í••¬ À°½Ì¹M-}9¤€ôô€Àè(€€€€€€€¡…¹‘±”¹İÉ¥Ñ”¡ˆˆÀˆ¤(€€€€€€€¡…¹‘±”¹™±ÕÍ  ¤(€€€¡…¹‘±”¹Í••¬ À¤(€€€¥˜½Ì¹¹…µ”€ôô€‰¹Ğˆè(€€€€€€€µ½‘”€ôµÍÙÉĞ¹1-}1=,¥˜İ…¥Ğ•±Í”µÍÙÉĞ¹1-}9	1,(€€€€€€€ÑÉäè(€€€€€€€€€€€µÍÙÉĞ¹±½­¥¹œ¡¡…¹‘±”¹™¥±•¹¼ ¤°µ½‘”°€Ä¤(€€€€€€€•á•ÁĞ=MÉÉ½È…Ì•áŒè(€€€€€€€€€€€¡…¹‘±”¹±½Í” ¤(€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‹–>›’â’â¨½‘•àQ¡É•…½Ñ½Èƒ–º{’ú/š¶–r£¢şC¢†3ˆ¤™É½´•áŒ(€€€ÑÉäè(€€€€€€€å¥•±(€€€™¥¹…±±äè(€€€€€€€¥˜½Ì¹¹…µ”€ôô€‰¹Ğˆè(€€€€€€€€€€€¡…¹‘±”¹Í••¬ À¤(€€€€€€€€€€€ÑÉäè(€€€€€€€€€€€€€€€µÍÙÉĞ¹±½­¥¹œ¡¡…¹‘±”¹™¥±•¹¼ ¤°µÍÙÉĞ¹1-}U91,°€Ä¤(€€€€€€€€€€€•á•ÁĞ=MÉÉ½Èè(€€€€€€€€€€€€€€€Á…ÍÌ(€€€€€€€¡…¹‘±”¹±½Í” ¤(()‘•˜…ÁÁ•¹‘}İ…Ñ¡}±½œ¡±½}Á…Ñ èA…Ñ °±¥¹”èÍÑÈ°µ…á}‰åÑ•Ìè¥¹Ğ€ô€È€¨€ÄÀÈĞ€¨€ÄÀÈĞ¤€´ø9½¹”è(€€€¥˜±½}Á…Ñ ¹•á¥ÍÑÌ ¤…¹±½}Á…Ñ ¹ÍÑ…Ğ ¤¹ÍÑ}Í¥é”€øôµ…á}‰åÑ•Ìè(€€€€€€€É½Ñ…Ñ•€ô±½}Á…Ñ ¹İ¥Ñ¡}ÍÕ™™¥à¡±½}Á…Ñ ¹ÍÕ™™¥à€¬€ˆ¸Äˆ¤(€€€€€€€É½Ñ…Ñ•¹Õ¹±¥¹¬¡µ¥ÍÍ¥¹}½¬õQÉÕ”¤(€€€€€€€½Ì¹É•Á±…”¡±½}Á…Ñ °É½Ñ…Ñ•¤(€€€İ¥Ñ ±½}Á…Ñ ¹½Á•¸ ‰„ˆ°•¹½‘¥¹œô‰ÕÑ˜´àˆ°¹•İ±¥¹”ô‰q¸ˆ¤…Ì±½œè(€€€€€€€±½œ¹İÉ¥Ñ”¡±¥¹”¹ÉÍÑÉ¥À ‰qÉq¸ˆ¤€¬€‰q¸ˆ¤(()‘•˜İ…Ñ ¡½‘•á}¡½µ”èA…Ñ °‘…Ñ…}¡½µ”èA…Ñ °¥¹Ñ•ÉÙ…°è™±½…Ğ¤€´ø9½¹”è(€€€±½}‘¥È€ô‘…Ñ…}¡½µ”€¼€‰±½Ìˆ(€€€±½}‘¥È¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€±½}Á…Ñ €ô±½}‘¥È€¼€‰İ…Ñ ¹±½œˆ(€€€İ¥Ñ ÁÉ½•ÍÍ}±½¬¡‘…Ñ…}¡½µ”€¼€‰±½­Ìˆ€¼€‰İ…Ñ ¹±½¬ˆ¤è(€€€€€€€…ÁÁ•¹‘}İ…Ñ¡}±½œ¡±½}Á…Ñ °˜‰íÕÑ}¹½Ü ¥ôİ…Ñ¡•ÈÍÑ…ÉÑ•¥¹Ñ•ÉÙ…°õí¥¹Ñ•ÉÙ…±ôˆ¤(€€€€€€€İ¡¥±”QÉÕ”è(€€€€€€€€€€€ÑÉäè(€€€€€€€€€€€€€€€É•Á½ÉĞ€ô…Õ‘¥Ğ¡½‘•á}¡½µ”¤(€€€€€€€€€€€€€€€¥˜É•Á½ÉÑl‰ÍÑ…ÑÕÌ‰t€ôô€‰É•Á…¥É…‰±”ˆè(€€€€€€€€€€€€€€€€€€€É•Á…¥É•€ôÉ•Á…¥É}¥¹‘•á•Ì¡½‘•á}¡½µ”°‘…Ñ…}¡½µ”¤(€€€€€€€€€€€€€€€€€€€…ÁÁ•¹‘}İ…Ñ¡}±½œ (€€€€€€€€€€€€€€€€€€€€€€€±½}Á…Ñ °˜‰íÕÑ}¹½Ü ¥ôí©Í½¸¹‘ÕµÁÌ¡É•Á…¥É•°•¹ÍÕÉ•}…Í¥¤õ…±Í”¥ôˆ(€€€€€€€€€€€€€€€€€€€€¤(€€€€€€€€€€€•á•ÁĞá•ÁÑ¥½¸…Ì•áŒè€€Œİ…Ñ¡•ÈµÕÍĞÉ•µ…¥¸½‰Í•ÉÙ…‰±”¥¹ÍÑ•…½˜Í¥±•¹Ñ±ä‘å¥¹œ(€€€€€€€€€€€€€€€…ÁÁ•¹‘}İ…Ñ¡}±½œ (€€€€€€€€€€€€€€€€€€€±½}Á…Ñ °(€€€€€€€€€€€€€€€€€€€˜‰íÕÑ}¹½Ü ¥ô™…¥±•íÑåÁ”¡•áŒ¤¹}}¹…µ•}}ôèíÉ•‘…Ñ}Ñ•áĞ¡•áŒ¥ôˆ°(€€€€€€€€€€€€€€€€¤(€€€€€€€€€€€Ñ¥µ”¹Í±••À¡¥¹Ñ•ÉÙ…°¤(()‘•˜…‘‘}½µµ½¹}Á…Ñ¡Ì¡Á…ÉÍ•Èè…ÉÁ…ÉÍ”¹ÉÕµ•¹ÑA…ÉÍ•È¤€´ø9½¹”è(€€€Á…ÉÍ•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ½‘•àµ¡½µ”ˆ°ÑåÁ”õA…Ñ °‘•™…Õ±Ğõ‘•™…Õ±Ñ}½‘•á}¡½µ” ¤°¡•±Àô‰½‘•à‘…Ñ„‘¥É•Ñ½Éäˆ¤(€€€Á…ÉÍ•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ‘…Ñ„µ¡½µ”ˆ°ÑåÁ”õA…Ñ °‘•™…Õ±Ğõ‘•™…Õ±Ñ}‘…Ñ…}¡½µ” ¤°¡•±Àô‰½Ñ½È‰…­ÕÁÌ½±½Ì‘¥É•Ñ½Éäˆ¤(€€€Á…ÉÍ•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ©Í½¸ˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰AÉ¥¹Ğµ…¡¥¹”µÉ•…‘…‰±”)M=8ˆ¤(€€€Á…ÉÍ•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ½ÕÑÁÕĞˆ°ÑåÁ”õA…Ñ °¡•±Àô‰±Í¼İÉ¥Ñ”„É•‘…Ñ•)M=8É•Á½ÉĞˆ¤(()‘•˜‰Õ¥±‘}Á…ÉÍ•È ¤€´ø…ÉÁ…ÉÍ”¹ÉÕµ•¹ÑA…ÉÍ•Èè(€€€Á…ÉÍ•È€ô…ÉÁ…ÉÍ”¹ÉÕµ•¹ÑA…ÉÍ•È¡ÁÉ½œô‰½‘•àµÑ¡É•…µ‘½Ñ½Èˆ°‘•ÍÉ¥ÁÑ¥½¸õ}}‘½}|¤(€€€Á…ÉÍ•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µÙ•ÉÍ¥½¸ˆ°…Ñ¥½¸ô‰Ù•ÉÍ¥½¸ˆ°Ù•ÉÍ¥½¸õ˜ˆ”¡ÁÉ½œ¥ÌíYIM%=9ôˆ¤(€€€½µµ…¹‘Ì€ôÁ…ÉÍ•È¹…‘‘}ÍÕ‰Á…ÉÍ•ÉÌ¡‘•ÍĞô‰½µµ…¹ˆ°É•ÅÕ¥É•õQÉÕ”¤((€€€…Õ‘¥Ñ}Á…ÉÍ•È€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰…Õ‘¥Ğˆ°¡•±Àô‰I•…µ½¹±äÑ…Í¬µ¥¹‘•à…Õ‘¥Ğˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡…Õ‘¥Ñ}Á…ÉÍ•È¤((€€€É•Á…¥È€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰É•Á…¥Èµ¥¹‘•àˆ°¡•±Àô‰I•Á…¥È‘•É¥Ù•Ñ…Í¬¥¹‘•á•Ìˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡É•Á…¥È¤(€€€É•Á…¥È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ…ÁÁ±äˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰I•ÅÕ¥É•Ñ¼µ½‘¥™ä½‘•à™¥±•Ìˆ¤((€€€‘¥…¹½Í”€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰‘¥…¹½Í”µÕ…Œˆ°¡•±Àô‰I•…µ½¹±äÉ•Á•…Ñ•µU‘¥…¹½Í¥Ìˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡‘¥…¹½Í”¤((€€€™¥à€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰™¥àµÕ…Œˆ°¡•±Àô‰ÁÁ±ä„¹…ÉÉ½İ±äÍ½Á•U½¹™¥ÕÉ…Ñ¥½¸™¥àˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡™¥à¤(€€€™¥à¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ…ÁÁ±äˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰I•ÅÕ¥É•Ñ¼µ½‘¥™ä½¹™¥œ¹Ñ½µ°ˆ¤(€€€™¥à¹…‘‘}…ÉÕµ•¹Ğ ˆ´µÍ•ĞµÕ¹•±•Ù…Ñ•ˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰‘Ù…¹•èÕÍ”Õ¹•±•Ù…Ñ•]¥¹‘½İÌÍ…¹‘‰½àˆ¤(€€€™¥à¹…‘‘}…ÉÕµ•¹Ğ (€€€€€€€€ˆ´µ…•ÁĞµİ•…­•Èµ¥Í½±…Ñ¥½¸ˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°(€€€€€€€¡•±Àô‰I•ÅÕ¥É•…­¹½İ±•‘µ•¹Ğİ¡•¸€´µÍ•ĞµÕ¹•±•Ù…Ñ•¥ÌÕÍ•ˆ°(€€€€¤((€€€É•ÍÑ½É”€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰É•ÍÑ½É”ˆ°¡•±Àô‰I•ÍÑ½É”…¸…ÕÑ½µ…Ñ¥Œ‰…­ÕÀˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡É•ÍÑ½É”¤(€€€É•ÍÑ½É”¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ‰…­ÕÀˆ°É•ÅÕ¥É•õQÉÕ”°¡•±Àô‰	…­ÕÀ%Í¡½İ¸‰ä„É•Á…¥È½µµ…¹ˆ¤(€€€É•ÍÑ½É”¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ…ÁÁ±äˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰I•ÅÕ¥É•Ñ¼½Ù•ÉİÉ¥Ñ”ÕÉÉ•¹Ğ™¥±•Ìˆ¤((€€€İ…Ñ¡•È€ô½µµ…¹‘Ì¹…‘‘}Á…ÉÍ•È ‰İ…Ñ ˆ°¡•±Àô‰½¹Ñ¥¹Õ½ÕÍ±ä…Õ‘¥Ğ…¹É•Á…¥È¥¹‘•á•Ìˆ¤(€€€…‘‘}½µµ½¹}Á…Ñ¡Ì¡İ…Ñ¡•È¤(€€€İ…Ñ¡•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ…ÁÁ±äˆ°…Ñ¥½¸ô‰ÍÑ½É•}ÑÉÕ”ˆ°¡•±Àô‰I•ÅÕ¥É•™½È…ÕÑ½µ…Ñ¥ŒÉ•Á…¥ÉÌˆ¤(€€€İ…Ñ¡•È¹…‘‘}…ÉÕµ•¹Ğ ˆ´µ¥¹Ñ•ÉÙ…°ˆ°ÑåÁ”õ™±½…Ğ°‘•™…Õ±ĞôÄÔ¸À°¡•±Àô‰M•½¹‘Ì‰•Ñİ••¸¡•­Ì€¡µ¥¹¥µÕ´€Ô¤ˆ¤(€€€É•ÑÕÉ¸Á…ÉÍ•È(()‘•˜İÉ¥Ñ•}É•Á½ÉĞ¡Á…Ñ èA…Ñ °Á…å±½…è‘¥ÑmÍÑÈ°¹åt¤€´ø9½¹”è(€€€Á…Ñ ¹Á…É•¹Ğ¹µ­‘¥È¡Á…É•¹ÑÌõQÉÕ”°•á¥ÍÑ}½¬õQÉÕ”¤(€€€Á…Ñ ¹İÉ¥Ñ•}Ñ•áĞ¡©Í½¸¹‘ÕµÁÌ¡Á…å±½…°•¹ÍÕÉ•}…Í¥¤õ…±Í”°¥¹‘•¹ĞôÈ¤€¬€‰q¸ˆ°•¹½‘¥¹œô‰ÕÑ˜´àˆ¤(()‘•˜•µ¥Ğ¡Á…å±½…è‘¥ÑmÍÑÈ°¹åt°€¨°©Í½¹}½ÕÑÁÕĞè‰½½°°½ÕÑÁÕĞèA…Ñ ğ9½¹”¤€´ø9½¹”è(€€€¥˜½ÕÑÁÕĞè(€€€€€€€İÉ¥Ñ•}É•Á½ÉĞ¡½ÕÑÁÕĞ°Á…å±½…¤(€€€¥˜©Í½¹}½ÕÑÁÕĞè(€€€€€€€ÁÉ¥¹Ğ¡©Í½¸¹‘ÕµÁÌ¡Á…å±½…°•¹ÍÕÉ•}…Í¥¤õ…±Í”¤¤(€€€€€€€É•ÑÕÉ¸(€€€ÁÉ¥¹Ğ¡˜‰míÁ…å±½…‘lÍÑ…ÑÕÌuõtíÁ…å±½…‘lÍÕµµ…Éäuôˆ¤(€€€™¥¹‘¥¹Ì€ôÁ…å±½…¹•Ğ ‰™¥¹‘¥¹Ìˆ¤(€€€¥˜¥Í¥¹ÍÑ…¹”¡™¥¹‘¥¹Ì°‘¥Ğ¤è(€€€€€€€™½È­•ä°Ù…±Õ”¥¸™¥¹‘¥¹Ì¹¥Ñ•µÌ ¤è(€€€€€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€í­•åôèíÙ…±Õ•ôˆ¤(€€€¡…¹•Ì€ôÁ…å±½…¹•Ğ ‰¡…¹•Ìˆ¤(€€€¥˜¥Í¥¹ÍÑ…¹”¡¡…¹•Ì°‘¥Ğ¤è(€€€€€€€™½È­•ä°Ù…±Õ”¥¸¡…¹•Ì¹¥Ñ•µÌ ¤è(€€€€€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€í­•åôèíÙ…±Õ•ôˆ¤(€€€•±¥˜¥Í¥¹ÍÑ…¹”¡¡…¹•Ì°±¥ÍĞ¤è(€€€€€€€™½ÈÙ…±Õ”¥¸¡…¹•Ìè(€€€€€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€¡…¹•èíÙ…±Õ•ôˆ¤(€€€¥˜Á…å±½…¹•Ğ ‰‰…­ÕÁ}¥ˆ¤è(€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€‰…­ÕÁ}¥èíÁ…å±½…‘l‰…­ÕÁ}¥uôˆ¤(€€€¥˜Á…å±½…¹•Ğ ‰ÁÉ•}É•ÍÑ½É•}‰…­ÕÁ}¥ˆ¤è(€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€ÁÉ•}É•ÍÑ½É•}‰…­ÕÁ}¥èíÁ…å±½…‘lÁÉ•}É•ÍÑ½É•}‰…­ÕÁ}¥uôˆ¤(€€€¥˜½ÕÑÁÕĞè(€€€€€€€ÁÉ¥¹Ğ¡˜ˆ€É•Á½ÉÑ}İÉ¥ÑÑ•¸èí½ÕÑÁÕÑôˆ¤(()‘•˜µ…¥¸¡…ÉØè±¥ÍÑmÍÑÉtğ9½¹”€ô9½¹”¤€´ø¥¹Ğè(€€€Á…ÉÍ•È€ô‰Õ¥±‘}Á…ÉÍ•È ¤(€€€…ÉÌ€ôÁ…ÉÍ•È¹Á…ÉÍ•}…ÉÌ¡…ÉØ¤(€€€©Í½¹}½ÕÑÁÕĞ€ô‰½½°¡•Ñ…ÑÑÈ¡…ÉÌ°€‰©Í½¸ˆ°…±Í”¤¤(€€€½ÕÑÁÕĞ€ô•Ñ…ÑÑÈ¡…ÉÌ°€‰½ÕÑÁÕĞˆ°9½¹”¤(€€€ÑÉäè(€€€€€€€½‘•á}¡½µ”€ô…ÉÌ¹½‘•á}¡½µ”¹•áÁ…¹‘ÕÍ•È ¤¹É•Í½±Ù” ¤(€€€€€€€‘…Ñ…}¡½µ”€ô…ÉÌ¹‘…Ñ…}¡½µ”¹•áÁ…¹‘ÕÍ•È ¤¹É•Í½±Ù” ¤(€€€€€€€¥˜…ÉÌ¹½µµ…¹€ôô€‰…Õ‘¥Ğˆè(€€€€€€€€€€€Á…å±½…€ô…Õ‘¥Ğ¡½‘•á}¡½µ”¤(€€€€€€€•±¥˜…ÉÌ¹½µµ…¹€ôô€‰É•Á…¥Èµ¥¹‘•àˆè(€€€€€€€€€€€¥˜¹½Ğ…ÉÌ¹…ÁÁ±äè(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‰É•Á…¥Èµ¥¹‘•àƒšb¿’ş»šRç–F÷’î“¾òo¢¾ß–#¢şC¢†0…Õ‘¥Ó¾ò3–7šb;†»šŞï–*€€´µ…ÁÁ±çˆ¤(€€€€€€€€€€€İ¥Ñ ÁÉ½•ÍÍ}±½¬¡‘…Ñ…}¡½µ”€¼€‰±½­Ìˆ€¼€‰É•Á…¥È¹±½¬ˆ°İ…¥ĞõQÉÕ”¤è(€€€€€€€€€€€€€€€Á…å±½…€ôÉ•Á…¥É}¥¹‘•á•Ì¡½‘•á}¡½µ”°‘…Ñ…}¡½µ”¤(€€€€€€€•±¥˜…ÉÌ¹½µµ…¹€ôô€‰‘¥…¹½Í”µÕ…Œˆè(€€€€€€€€€€€Á…å±½…€ô‘¥…¹½Í•}Õ…Œ¡½‘•á}¡½µ”¤(€€€€€€€•±¥˜…ÉÌ¹½µµ…¹€ôô€‰™¥àµÕ…Œˆè(€€€€€€€€€€€¥˜¹½Ğ…ÉÌ¹…ÁÁ±äè(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‰™¥àµÕ…Œƒšb¿’ş»šRç–F÷’î“¾òo¢¾ß–#¢şC¢†0‘¥…¹½Í”µÕ…¾ò3–7šb;†»šŞï–*€€´µ…ÁÁ±çˆ¤(€€€€€€€€€€€İ¥Ñ ÁÉ½•ÍÍ}±½¬¡‘…Ñ…}¡½µ”€¼€‰±½­Ìˆ€¼€‰É•Á…¥È¹±½¬ˆ°İ…¥ĞõQÉÕ”¤è(€€€€€€€€€€€€€€€Á…å±½…€ô™¥á}Õ…Œ (€€€€€€€€€€€€€€€€€€€½‘•á}¡½µ”°‘…Ñ…}¡½µ”°(€€€€€€€€€€€€€€€€€€€Í•Ñ}Õ¹•±•Ù…Ñ•õ…ÉÌ¹Í•Ñ}Õ¹•±•Ù…Ñ•°(€€€€€€€€€€€€€€€€€€€…•ÁÑ}İ•…­•É}¥Í½±…Ñ¥½¸õ…ÉÌ¹…•ÁÑ}İ•…­•É}¥Í½±…Ñ¥½¸°(€€€€€€€€€€€€€€€€¤(€€€€€€€•±¥˜…ÉÌ¹½µµ…¹€ôô€‰É•ÍÑ½É”ˆè(€€€€€€€€€€€¥˜¹½Ğ…ÉÌ¹…ÁÁ±äè(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‰É•ÍÑ½É”ƒ’òk¢šn[–öO–&7šZ’îÛ¾òo¢¾ß†»¢º“–’’î÷ò[–>ß–æÛšŞï–*€€´µ…ÁÁ±çˆ¤(€€€€€€€€€€€İ¥Ñ ÁÉ½•ÍÍ}±½¬¡‘…Ñ…}¡½µ”€¼€‰±½­Ìˆ€¼€‰É•Á…¥È¹±½¬ˆ°İ…¥ĞõQÉÕ”¤è(€€€€€€€€€€€€€€€Á…å±½…€ôÉ•ÍÑ½É•}‰…­ÕÀ¡½‘•á}¡½µ”°‘…Ñ…}¡½µ”°…ÉÌ¹‰…­ÕÀ¤(€€€€€€€•±¥˜…ÉÌ¹½µµ…¹€ôô€‰İ…Ñ ˆè(€€€€€€€€€€€¥˜¹½Ğ…ÉÌ¹…ÁÁ±äè(€€€€€€€€€€€€€€€É…¥Í”½Ñ½ÉÉÉ½È ‰İ…Ñ ƒ’òk¢«–*£’ş»–’7¾òo–ş¦†ïšb;†»šŞï–*€€´µ…ÁÁ±çˆ¤(€€€€€€€€€€€İ…Ñ ¡½‘•á}¡½µ”°‘…Ñ…}¡½µ”°µ…à Ô¸À°…ÉÌ¹¥¹Ñ•ÉÙ…°¤¤(€€€€€€€€€€€É•ÑÕÉ¸€À(€€€€€€€•±Í”è(€€€€€€€€€€€Á…ÉÍ•È¹•ÉÉ½È ‰Õ¹­¹½İ¸½µµ…¹ˆ¤(€€€€€€€€€€€É•ÑÕÉ¸€ĞÀ(€€€•á•ÁĞU¹ÍÕÁÁ½ÉÑ•‘M¡•µ„…Ì•áŒè(€€€€€€€Á…å±½…€ôÉ•ÍÕ±Ğ (€€€€€€€€€€€…ÉÌ¹½µµ…¹°(€€€€€€€€€€€€‰Õ¹ÍÕÁÁ½ÉÑ•ˆ°(€€€€€€€€€€€É•‘…Ñ}Ñ•áĞ¡•áŒ¤°(€€€€€€€€€€€¹•áÑ}ÍÑ•ÁÌõl‹’â7¢š–òë¢†3’ş»šRç¾òoš>C’ê“¢ÇšV?š*—–F(‰t°(€€€€€€€€€€€ÁÉ¥Ù…äô‰É•‘…Ñ•ˆ°(€€€€€€€€¤(€€€•á•ÁĞ€¡½Ñ½ÉÉÉ½È°¥±•9½Ñ½Õ¹‘ÉÉ½È°A•Éµ¥ÍÍ¥½¹ÉÉ½È°ÍÅ±¥Ñ”Ì¹ÉÉ½È°=MÉÉ½È°©Í½¸¹)M=9•½‘•ÉÉ½È¤…Ì•áŒè(€€€€€€€Á…å±½…€ôÉ•ÍÕ±Ğ (€€€€€€€€€€€…ÉÌ¹½µµ…¹°(€€€€€€€€€€€€‰™…¥±•ˆ°(€€€€€€€€€€€É•‘…Ñ}Ñ•áĞ¡•áŒ¤°(€€€€€€€€€€€¹•áÑ}ÍÑ•ÁÌõl‹–Ï¦^´½‘•àƒ–B;¦7¢¾W¾ò3š"[š>C’ê“¢ÇšV?š*—–F(‰t°(€€€€€€€€€€€ÁÉ¥Ù…äô‰É•‘…Ñ•ˆ°(€€€€€€€€¤(€€€•µ¥Ğ¡Á…å±½…°©Í½¹}½ÕÑÁÕĞõ©Í½¹}½ÕÑÁÕĞ°½ÕÑÁÕĞõ½ÕÑÁÕĞ¤(€€€É•ÑÕÉ¸a%Q}=L¹•Ğ¡Á…å±½…‘l‰ÍÑ…ÑÕÌ‰t°€ĞÀ¤(()¥˜}}¹…µ•}|€ôô€‰}}µ…¥¹}|ˆè(€€€É…¥Í”MåÍÑ•µá¥Ğ¡µ…¥¸ ¤¤