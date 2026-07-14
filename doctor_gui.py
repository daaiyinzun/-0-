#!/usr/bin/env python3
"""Native Windows GUI for Codex Thread Doctor."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

import codex_thread_doctor as core


STATUS_LABELS = {
    "healthy": "正常",
    "repairable": "可以修复",
    "help": "需要帮助",
}

ISSUE_URL = "https://github.com/daaiyinzun/-0-/issues/new"


def safe_check(command: str, operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return operation()
    except core.UnsupportedSchema as exc:
        return core.result(command, "unsupported", core.redact_text(exc), privacy="redacted")
    except Exception as exc:
        return core.result(command, "failed", core.redact_text(exc), privacy="redacted")


def combined_status(report: dict[str, dict[str, Any]]) -> str:
    statuses = {item.get("status", "failed") for item in report.values()}
    if statuses & {"failed", "unsupported", "warning"}:
        return "help"
    if "repairable" in statuses:
        return "repairable"
    return "healthy"


def collect_report(codex_home: Path, data_home: Path) -> dict[str, dict[str, Any]]:
    return {
        "threads": safe_check("audit", lambda: core.audit(codex_home, data_home)),
        "uac": safe_check("diagnose-uac", lambda: core.diagnose_uac(codex_home)),
    }


def friendly_line(kind: str, item: dict[str, Any]) -> str:
    internal = item.get("status", "failed")
    public = "healthy" if internal == "healthy" else "repairable" if internal == "repairable" else "help"
    label = STATUS_LABELS[public]
    if kind == "threads":
        name = "对话记录"
        messages = {
            "healthy": "已经保存的任务列表一致。",
            "repairable": "发现可以安全补回的任务列表信息。",
            "help": "发现需要确认或无法自动处理的记录。",
        }
    else:
        name = "Windows 运行环境"
        messages = {
            "healthy": "没有发现已知的重复权限提示冲突。",
            "repairable": "发现可以安全调整的冲突设置。",
            "help": "需要查看反馈或由高级用户确认。",
        }
    return f"{name}：{label} - {messages[public]}"


def repair_detected(
    report: dict[str, dict[str, Any]],
    codex_home: Path,
    data_home: Path,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if report.get("threads", {}).get("status") == "repairable":
        results.append(safe_check("repair-index", lambda: core.repair_indexes(codex_home, data_home)))
    if report.get("uac", {}).get("status") == "repairable":
        results.append(
            safe_check(
                "fix-uac",
                lambda: core.fix_uac(
                    codex_home,
                    data_home,
                    set_unelevated=False,
                    accept_weaker_isolation=False,
                ),
            )
        )
    return results


def codex_files_stable(codex_home: Path, observation_seconds: float = 1.0) -> bool:
    return core.codex_state_is_quiet(codex_home, observation_seconds)


def public_feedback_payload(report: dict[str, dict[str, Any]]) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    for name, item in report.items():
        findings = item.get("findings", {})
        checks[name] = {
            "status": item.get("status", "failed"),
            "summary": core.redact_text(item.get("summary", "")),
            "findings": {
                str(key): value
                for key, value in findings.items()
                if isinstance(value, (bool, int, float)) or value is None
            },
        }
    return {
        "schema_version": core.REPORT_SCHEMA_VERSION,
        "tool_version": core.VERSION,
        "status": combined_status(report),
        "generated_at": core.utc_now(),
        "privacy": "redacted-no-title-path-id-account-or-body",
        "checks": checks,
    }


def launch_codex_desktop() -> bool:
    if os.name != "nt":
        return False
    script = (
        "$app=Get-StartApps | Where-Object { $_.Name -like '*Codex*' } | Select-Object -First 1;"
        "if($app){Start-Process explorer.exe ('shell:AppsFolder\\'+$app.AppID);exit 0};exit 1"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0


def copy_to_clipboard(hwnd: int, text: str) -> None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    encoded = (text + "\0").encode("utf-16-le")
    handle = kernel32.GlobalAlloc(0x0002, len(encoded))
    if not handle:
        raise core.DoctorError("无法分配剪贴板内存。")
    pointer = kernel32.GlobalLock(handle)
    ctypes.memmove(pointer, encoded, len(encoded))
    kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(hwnd):
        kernel32.GlobalFree(handle)
        raise core.DoctorError("无法打开剪贴板。")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            kernel32.GlobalFree(handle)
            raise core.DoctorError("无法写入剪贴板。")
        handle = None
    finally:
        user32.CloseClipboard()


if os.name == "nt":
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    LRESULT = ctypes.c_ssize_t
    MESSAGE_ARGTYPES = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, *MESSAGE_ARGTYPES)

    def _configure_message_api(user32: Any) -> None:
        user32.SendMessageW.argtypes = MESSAGE_ARGTYPES
        user32.SendMessageW.restype = LRESULT
        user32.PostMessageW.argtypes = MESSAGE_ARGTYPES
        user32.PostMessageW.restype = wintypes.BOOL
        user32.DefWindowProcW.argtypes = MESSAGE_ARGTYPES
        user32.DefWindowProcW.restype = LRESULT

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]


class NativeDoctorWindow:
    WM_COMMAND = 0x0111
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_SETFONT = 0x0030
    WM_APP_RESULT = 0x8001
    BS_DEFPUSHBUTTON = 0x00000001
    SW_SHOW = 5
    MB_OK = 0x00000000
    MB_ICONERROR = 0x00000010
    MB_ICONINFORMATION = 0x00000040
    MB_YESNO = 0x00000004
    MB_ICONQUESTION = 0x00000020
    IDYES = 6

    ID_PRIMARY = 1001
    ID_PROTECT = 1002
    ID_MOBILE = 1003
    ID_ADVANCED = 1004
    ID_RESCAN = 1005

    def __init__(self) -> None:
        if os.name != "nt":
            raise core.UnsupportedSchema("图形界面仅支持 Windows。")
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32
        self.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self.user32.LoadCursorW.restype = wintypes.HANDLE
        self.user32.CreateWindowExW.restype = wintypes.HWND
        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        self.user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        self.user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        _configure_message_api(self.user32)
        self.user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        ctypes.windll.gdi32.GetStockObject.restype = wintypes.HANDLE
        self.hinstance = self.kernel32.GetModuleHandleW(None)
        self.codex_home = core.default_codex_home()
        self.data_home = core.default_data_home()
        self.report: dict[str, dict[str, Any]] = {}
        self.phase = "scan"
        self.pending: tuple[str, Any] | None = None
        self.pending_lock = threading.Lock()
        self.controls: dict[str, int] = {}

        class_name = f"CodexThreadDoctor-{os.getpid()}"
        self._wndproc = WNDPROC(self._window_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = self.hinstance
        wc.hCursor = self.user32.LoadCursorW(None, 32512)
        wc.hbrBackground = ctypes.c_void_p(6)  # COLOR_WINDOW + 1
        wc.lpszClassName = class_name
        if not self.user32.RegisterClassW(ctypes.byref(wc)):
            raise core.DoctorError("无法注册 Windows 窗口。")
        self.hwnd = self.user32.CreateWindowExW(
            0,
            class_name,
            f"双端对话记录修复器 {core.VERSION}",
            0x00CF0000 & ~0x00010000,
            200,
            120,
            700,
            520,
            None,
            None,
            self.hinstance,
            None,
        )
        if not self.hwnd:
            raise core.DoctorError("无法创建 Windows 窗口。")
        self._create_controls()

    def _create_child(self, kind: str, text: str, style: int, x: int, y: int, width: int, height: int, control_id: int = 0) -> int:
        hwnd = self.user32.CreateWindowExW(
            0,
            kind,
            text,
            style | 0x40000000 | 0x10000000,
            x,
            y,
            width,
            height,
            self.hwnd,
            control_id,
            self.hinstance,
            None,
        )
        font = ctypes.windll.gdi32.GetStockObject(17)  # DEFAULT_GUI_FONT
        self.user32.SendMessageW(hwnd, self.WM_SETFONT, font, True)
        return hwnd

    def _create_controls(self) -> None:
        self.controls["heading"] = self._create_child("STATIC", "双端对话记录修复器", 0, 28, 24, 620, 32)
        self.controls["status"] = self._create_child("STATIC", "正在检查", 0, 28, 72, 620, 42)
        self.controls["summary"] = self._create_child("STATIC", "正在只读检查本机状态。", 0, 28, 124, 620, 62)
        self.controls["primary"] = self._create_child(
            "BUTTON", "一次安全修复", self.BS_DEFPUSHBUTTON, 28, 204, 620, 48, self.ID_PRIMARY
        )
        self.controls["protect"] = self._create_child("BUTTON", "开启自动保护", 0, 28, 274, 145, 38, self.ID_PROTECT)
        self.controls["mobile"] = self._create_child("BUTTON", "复制手机救援提示词", 0, 185, 274, 185, 38, self.ID_MOBILE)
        self.controls["advanced"] = self._create_child("BUTTON", "高级设置", 0, 382, 274, 120, 38, self.ID_ADVANCED)
        self.controls["rescan"] = self._create_child("BUTTON", "重新检查", 0, 514, 274, 134, 38, self.ID_RESCAN)
        boundary = (
            "手机无需安装。Windows 修复器不能直接修改 Android 缓存或云端索引，"
            "因此不能保证原任务在手机重新显示。"
        )
        self.controls["boundary"] = self._create_child("STATIC", boundary, 0, 28, 342, 620, 62)
        self.user32.EnableWindow(self.controls["primary"], False)
        if core.watcher_is_installed():
            self._set_text("protect", "自动保护已开启")
            self.user32.EnableWindow(self.controls["protect"], False)

    def _window_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == self.WM_COMMAND:
            control_id = int(wparam) & 0xFFFF
            self._handle_command(control_id)
            return 0
        if message == self.WM_APP_RESULT:
            self._consume_pending()
            return 0
        if message in {self.WM_CLOSE, self.WM_DESTROY}:
            if message == self.WM_CLOSE:
                self.user32.DestroyWindow(hwnd)
            else:
                self.user32.PostQuitMessage(0)
            return 0
        return self.user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _set_text(self, name: str, text: str) -> None:
        self.user32.SetWindowTextW(self.controls[name], text)

    def _message(self, title: str, text: str, flags: int = MB_OK) -> int:
        return self.user32.MessageBoxW(self.hwnd, text, title, flags)

    def _post_result(self, kind: str, value: Any) -> None:
        with self.pending_lock:
            self.pending = (kind, value)
        self.user32.PostMessageW(self.hwnd, self.WM_APP_RESULT, 0, 0)

    def _consume_pending(self) -> None:
        with self.pending_lock:
            pending = self.pending
            self.pending = None
        if pending is None:
            return
        kind, value = pending
        if kind == "scan":
            self._show_scan(value)
        elif kind == "busy":
            self.phase = "scan"
            self._show_public_status("help", "Codex 仍在写入本地状态。请完全关闭 Codex 后重试。")
            self._set_text("primary", "生成反馈")
            self.user32.EnableWindow(self.controls["primary"], True)
        elif kind == "repair":
            results, verification = value
            self._show_repair(results, verification)

    def _show_public_status(self, status: str, summary: str) -> None:
        self._set_text("status", STATUS_LABELS[status])
        self._set_text("summary", summary)

    def begin_scan(self) -> None:
        self.phase = "scan"
        self._set_text("status", "正在检查")
        self._set_text("summary", "正在只读检查本机状态。")
        self.user32.EnableWindow(self.controls["primary"], False)
        threading.Thread(
            target=lambda: self._post_result("scan", collect_report(self.codex_home, self.data_home)),
            daemon=True,
        ).start()

    def _show_scan(self, report: dict[str, dict[str, Any]]) -> None:
        self.report = report
        status = combined_status(report)
        summaries = {
            "healthy": "本机记录与安全设置未发现需要处理的问题。",
            "repairable": "发现确定安全的修复项，可一次完成备份、修复和复检。",
            "help": "发现需要确认或无法自动处理的问题，请生成脱敏反馈。",
        }
        update_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
        if core.detect_local_update(update_dir):
            summaries[status] += " 存在新版本。"
        self._show_public_status(status, summaries[status])
        if status == "repairable":
            self._set_text("primary", "一次安全修复")
            self.user32.EnableWindow(self.controls["primary"], True)
        elif status == "help":
            self._set_text("primary", "生成反馈")
            self.user32.EnableWindow(self.controls["primary"], True)
        else:
            self._set_text("primary", "无需操作")
            self.user32.EnableWindow(self.controls["primary"], False)

    def _handle_command(self, control_id: int) -> None:
        if control_id == self.ID_PRIMARY:
            self._primary_action()
        elif control_id == self.ID_PROTECT:
            self._enable_protection()
        elif control_id == self.ID_MOBILE:
            self._copy_mobile_prompt()
        elif control_id == self.ID_ADVANCED:
            self._show_advanced()
        elif control_id == self.ID_RESCAN:
            self.begin_scan()

    def _primary_action(self) -> None:
        if self.phase == "restart":
            self._restart_and_verify()
            return
        status = combined_status(self.report)
        if status == "help":
            self._generate_feedback()
            return
        if status != "repairable":
            return
        accepted = self._message(
            "保存并关闭 Codex",
            "请先保存正在运行的 Codex 工作并完全关闭 Codex。\n\n修复器不会强制结束任何进程。确认已经完成后继续。",
            self.MB_YESNO | self.MB_ICONQUESTION,
        )
        if accepted != self.IDYES:
            return
        self.user32.EnableWindow(self.controls["primary"], False)
        self._set_text("summary", "正在确认 Codex 已停止写入，然后自动备份并修复。")

        def worker() -> None:
            if not codex_files_stable(self.codex_home):
                self._post_result("busy", None)
                return
            results = repair_detected(self.report, self.codex_home, self.data_home)
            self._post_result("repair", (results, collect_report(self.codex_home, self.data_home)))

        threading.Thread(target=worker, daemon=True).start()

    def _show_repair(self, results: list[dict[str, Any]], verification: dict[str, dict[str, Any]]) -> None:
        self.report = verification
        failures = [item for item in results if item.get("status") in {"failed", "unsupported"}]
        if failures:
            self._show_public_status("help", "修复未完成，已停止并尝试回滚。请生成反馈。")
            self._set_text("primary", "生成反馈")
            self.user32.EnableWindow(self.controls["primary"], True)
            return
        self.phase = "restart"
        self._show_public_status("repairable", "本地修复与复检已完成。下一步重新打开 Codex 并核对任务。")
        self._set_text("primary", "重新打开 Codex 并验证")
        self.user32.EnableWindow(self.controls["primary"], True)

    def _restart_and_verify(self) -> None:
        launched = launch_codex_desktop()
        prefix = "已尝试打开 Codex。" if launched else "请手动重新打开 Codex。"
        confirmed = self._message(
            "Codex 界面确认",
            prefix + "\n\n请在 Codex 中核对任务列表。需要的任务是否显示正常？",
            self.MB_YESNO | self.MB_ICONQUESTION,
        )
        if confirmed != self.IDYES:
            self.phase = "scan"
            self._show_public_status("help", "本地状态可能已修复，但 Codex 界面尚未确认。")
            self._set_text("primary", "生成反馈")
            return
        verification = collect_report(self.codex_home, self.data_home)
        self.report = verification
        if combined_status(verification) == "healthy":
            self.phase = "complete"
            self._show_public_status("healthy", "本地复检和 Codex 界面确认均已通过。")
            self._set_text("primary", "已完成")
            self.user32.EnableWindow(self.controls["primary"], False)
        else:
            self.phase = "scan"
            self._show_public_status("help", "Codex 界面已确认，但本地复检仍有问题。")
            self._set_text("primary", "生成反馈")

    def _enable_protection(self) -> None:
        self.user32.EnableWindow(self.controls["protect"], False)
        try:
            entry = Path(sys.executable if getattr(sys, "frozen", False) else __file__)
            core.install_auto_protection(entry, self.data_home)
        except Exception as exc:
            self._message("自动保护未开启", core.redact_text(exc), self.MB_ICONERROR)
            self.user32.EnableWindow(self.controls["protect"], True)
            return
        self._set_text("protect", "自动保护已开启")

    def _copy_mobile_prompt(self) -> None:
        try:
            copy_to_clipboard(self.hwnd, core.MOBILE_RESCUE_PROMPT)
        except Exception as exc:
            self._message("复制失败", core.redact_text(exc), self.MB_ICONERROR)
            return
        self._message("已复制", "手机救援提示词已复制。", self.MB_ICONINFORMATION)

    def _show_advanced(self) -> None:
        if not self.report:
            return
        details = "\n\n".join((friendly_line("threads", self.report["threads"]), friendly_line("uac", self.report["uac"])))
        details += "\n\nCLI、备份恢复、UAC、watcher、DPAPI 与实验性信息位于高级工具包。"
        self._message("高级设置", details, self.MB_ICONINFORMATION)

    def _generate_feedback(self) -> None:
        if not self.report:
            return
        payload = public_feedback_payload(self.report)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        preview = text[:900] + ("\n..." if len(text) > 900 else "")
        accepted = self._message(
            "反馈预览",
            "报告不含真实标题、路径、任务 ID、账号和正文：\n\n" + preview + "\n\n复制并打开 GitHub Issue 页面吗？",
            self.MB_YESNO | self.MB_ICONQUESTION,
        )
        if accepted != self.IDYES:
            return
        copy_to_clipboard(self.hwnd, text)
        query = urllib.parse.urlencode({
            "title": "[0.4.0] 脱敏诊断反馈",
            "body": "请粘贴剪贴板中的脱敏报告，并在提交前再次检查。",
        })
        webbrowser.open(ISSUE_URL + "?" + query)

    def run(self) -> int:
        self.user32.ShowWindow(self.hwnd, self.SW_SHOW)
        self.user32.UpdateWindow(self.hwnd)
        self.begin_scan()
        message = wintypes.MSG()
        while self.user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self.user32.TranslateMessage(ctypes.byref(message))
            self.user32.DispatchMessageW(ctypes.byref(message))
        return int(message.wParam)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--version", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args, _ = build_parser().parse_known_args(argv)
    if args.version:
        print(core.VERSION)
        return 0
    if args.watch:
        core.watch(core.default_codex_home(), core.default_data_home(), max(5.0, args.interval))
        return 0
    return NativeDoctorWindow().run()


if __name__ == "__main__":
    raise SystemExit(main())
