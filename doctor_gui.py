#!/usr/bin/env python3
"""Simple Windows GUI for Codex Thread Doctor."""

from __future__ import annotations

import json
import queue
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import codex_thread_doctor as core


STATUS_LABELS = {
    "healthy": "正常",
    "warning": "需要注意",
    "repairable": "可修复",
    "unsupported": "暂不支持",
    "failed": "检查失败",
}

STATUS_COLORS = {
    "healthy": ("#e8f5e9", "#1b5e20"),
    "warning": ("#fff8e1", "#8a5300"),
    "repairable": ("#e3f2fd", "#0d47a1"),
    "unsupported": ("#f3e5f5", "#5b246d"),
    "failed": ("#ffebee", "#8e1b1b"),
}


def safe_check(command: str, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return operation()
    except core.UnsupportedSchema as exc:
        return core.result(command, "unsupported", core.redact_text(exc), privacy="redacted")
    except (
        core.DoctorError, FileNotFoundError, PermissionError,
        sqlite3.Error, OSError, json.JSONDecodeError,
    ) as exc:
        return core.result(command, "failed", core.redact_text(exc), privacy="redacted")


def combined_status(report: dict[str, dict[str, Any]]) -> str:
    statuses = {item.get("status", "failed") for item in report.values()}
    for status in ("failed", "unsupported", "repairable", "warning", "healthy"):
        if status in statuses:
            return status
    return "failed"


def collect_report(codex_home: Path) -> dict[str, dict[str, Any]]:
    return {
        "threads": safe_check("audit", lambda: core.audit(codex_home)),
        "uac": safe_check("diagnose-uac", lambda: core.diagnose_uac(codex_home)),
    }


def friendly_line(kind: str, item: dict[str, Any]) -> str:
    status = item.get("status", "failed")
    label = STATUS_LABELS.get(status, status)
    if kind == "threads":
        messages = {
            "healthy": "没有发现对话列表不同步。",
            "warning": "发现不完整记录，但没有足够信息安全补回。",
            "repairable": "发现已经保存、但没有正确显示的对话。",
            "unsupported": "当前 Codex 数据格式较新，请更新修复器。",
            "failed": "暂时无法读取对话状态，请关闭 Codex 后重试。",
        }
        name = "对话同步"
    else:
        messages = {
            "healthy": "没有发现已知的重复 UAC 冲突。",
            "warning": "发现需要人工确认的设置，工具不会自动降低安全级别。",
            "repairable": "发现可安全处理的重复 UAC 配置冲突。",
            "unsupported": "当前配置格式暂不支持。",
            "failed": "暂时无法完成 UAC 检查。",
        }
        name = "UAC 弹窗"
    return f"{name}：{label} — {messages.get(status, item.get('summary', ''))}"


def repair_detected(
    report: dict[str, dict[str, Any]],
    codex_home: Path,
    data_home: Path,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    with core.process_lock(data_home / "locks" / "repair.lock", wait=True):
        if report.get("threads", {}).get("status") == "repairable":
            results.append(safe_check("repair-index", lambda: core.repair_indexes(codex_home, data_home)))
        if report.get("uac", {}).get("status") == "repairable":
            results.append(safe_check(
                "fix-uac",
                lambda: core.fix_uac(
                    codex_home,
                    data_home,
                    set_unelevated=False,
                    accept_weaker_isolation=False,
                ),
            ))
    return results


class DoctorWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.codex_home = core.default_codex_home().expanduser().resolve()
        self.data_home = core.default_data_home().expanduser().resolve()
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.report: dict[str, dict[str, Any]] = {}

        root.title("Codex Thread Doctor")
        root.geometry("680x470")
        root.minsize(620, 430)
        root.option_add("*Font", ("Microsoft YaHei UI", 10))

        outer = ttk.Frame(root, padding=22)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="Codex Thread Doctor", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w")
        ttk.Label(
            outer,
            text="免安装。打开后自动检查；检查过程不会修改 Codex。",
            foreground="#555555",
        ).pack(anchor="w", pady=(3, 16))

        self.status_badge = tk.Label(
            outer,
            text="正在检查…",
            padx=14,
            pady=7,
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self.status_badge.pack(anchor="w")

        self.summary = ttk.Label(outer, text="正在读取本机状态，请稍候。", wraplength=620)
        self.summary.pack(anchor="w", fill="x", pady=(12, 8))

        self.details = tk.Text(
            outer,
            height=8,
            wrap="word",
            relief="solid",
            borderwidth=1,
            padx=12,
            pady=10,
            background="#fafafa",
        )
        self.details.pack(fill="both", expand=True, pady=(0, 14))
        self.details.configure(state="disabled")

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x")
        self.repair_button = ttk.Button(buttons, text="立即修复", command=self.begin_repair, state="disabled")
        self.repair_button.pack(side="left")
        self.retry_button = ttk.Button(buttons, text="重新检查", command=self.begin_scan, state="disabled")
        self.retry_button.pack(side="left", padx=(8, 0))
        self.export_button = ttk.Button(buttons, text="导出诊断报告", command=self.export_report, state="disabled")
        self.export_button.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="退出", command=root.destroy).pack(side="right")

        ttk.Label(
            outer,
            text="状态会直接告诉你下一步：正常无需操作；可修复时会出现“立即修复”；其余状态不会强行修改。",
            foreground="#666666",
            wraplength=630,
        ).pack(anchor="w", pady=(14, 0))

        self.root.after(150, self.begin_scan)
        self.root.after(100, self.poll_events)

    def set_details(self, text: str) -> None:
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")

    def set_status(self, status: str, summary: str) -> None:
        background, foreground = STATUS_COLORS.get(status, STATUS_COLORS["failed"])
        self.status_badge.configure(
            text=STATUS_LABELS.get(status, status),
            background=background,
            foreground=foreground,
        )
        self.summary.configure(text=summary)

    def begin_scan(self) -> None:
        self.set_status("warning", "正在检查对话同步和 UAC 设置，请稍候。")
        self.set_details("检查过程只读，不会修改任何文件。")
        self.repair_button.configure(state="disabled")
        self.retry_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        threading.Thread(target=self.scan_worker, daemon=True).start()

    def scan_worker(self) -> None:
        self.events.put(("scan", collect_report(self.codex_home)))

    def show_scan(self, report: dict[str, dict[str, Any]]) -> None:
        self.report = report
        status = combined_status(report)
        summaries = {
            "healthy": "检查完成，没有需要处理的问题。",
            "warning": "检查完成。下面有一项需要你注意，但工具不会冒险修改。",
            "repairable": "检查完成。已找到可以安全修复的问题。",
            "unsupported": "检查完成，但当前 Codex 数据格式暂不支持。",
            "failed": "检查没有完整完成，请根据下面提示重试。",
        }
        self.set_status(status, summaries[status])
        self.set_details("\n\n".join((friendly_line("threads", report["threads"]), friendly_line("uac", report["uac"]))))
        self.repair_button.configure(state="normal" if status == "repairable" else "disabled")
        self.retry_button.configure(state="normal")
        self.export_button.configure(state="normal")

    def begin_repair(self) -> None:
        if combined_status(self.report) != "repairable":
            return
        confirmed = messagebox.askyesno(
            "确认修复",
            "请先完全退出 Codex，避免它同时写入本地状态；修复器窗口可以保持打开。\n\n"
            "工具会自动备份，只处理刚刚检测到的可修复问题。确认 Codex 已退出并继续？",
        )
        if not confirmed:
            return
        self.set_status("warning", "正在备份并修复，请不要关闭此窗口。")
        self.set_details("备份和修复由工具自动完成，无需手工编辑配置或数据库。")
        self.repair_button.configure(state="disabled")
        self.retry_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        threading.Thread(target=self.repair_worker, daemon=True).start()

    def repair_worker(self) -> None:
        try:
            results = repair_detected(self.report, self.codex_home, self.data_home)
        except Exception as exc:
            results = [core.result(
                "guided-repair", "failed", core.redact_text(exc), privacy="redacted"
            )]
        self.events.put(("repair", results))

    def show_repair(self, results: list[dict[str, Any]]) -> None:
        failures = [item for item in results if item.get("status") != "healthy"]
        if failures:
            self.set_status("failed", "部分或全部修复未完成，没有强行继续。")
            self.set_details("\n".join(item.get("summary", "未知错误") for item in failures))
            self.retry_button.configure(state="normal")
            self.export_button.configure(state="normal")
            return
        backups = [item.get("backup_id") for item in results if item.get("backup_id")]
        detail = "修复完成。请完全退出并重新打开 Codex。"
        if backups:
            detail += "\n\n自动备份编号：" + "、".join(backups)
        self.set_status("healthy", "修复完成，请重新启动 Codex。")
        self.set_details(detail)
        self.retry_button.configure(state="normal")
        self.export_button.configure(state="normal")
        messagebox.showinfo("修复完成", "修复已经完成。请完全退出并重新打开 Codex。")

    def export_report(self) -> None:
        if not self.report:
            return
        target = filedialog.asksaveasfilename(
            title="保存脱敏诊断报告",
            defaultextension=".json",
            initialfile="codex-thread-doctor-report.json",
            filetypes=[("JSON", "*.json")],
        )
        if not target:
            return
        payload = {
            "schema_version": core.REPORT_SCHEMA_VERSION,
            "tool_version": core.VERSION,
            "status": combined_status(self.report),
            "generated_at": core.utc_now(),
            "checks": self.report,
            "privacy": "redacted",
        }
        core.write_report(Path(target), payload)
        messagebox.showinfo("已保存", "脱敏报告已保存。提交前仍建议用记事本快速检查。")

    def poll_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "scan":
                    self.show_scan(payload)
                elif event == "repair":
                    self.show_repair(payload)
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(100, self.poll_events)


def launch_gui() -> int:
    root = tk.Tk()
    DoctorWindow(root)
    root.mainloop()
    return 0


def main() -> int:
    if len(sys.argv) > 1:
        return core.main(sys.argv[1:])
    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
