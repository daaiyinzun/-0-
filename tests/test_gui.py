import ctypes
import importlib.util
import json
import os
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GUI_PATH = ROOT / "doctor_gui.py"
SPEC = importlib.util.spec_from_file_location("doctor_gui", GUI_PATH)
gui = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gui
SPEC.loader.exec_module(gui)


class GuiTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Win32 message types are Windows-only")
    def test_win32_message_types_preserve_pointer_sized_values(self) -> None:
        pointer_bits = ctypes.sizeof(ctypes.c_void_p) * 8
        self.assertEqual(ctypes.sizeof(gui.WPARAM), ctypes.sizeof(ctypes.c_void_p))
        self.assertEqual(ctypes.sizeof(gui.LPARAM), ctypes.sizeof(ctypes.c_void_p))

        captured = []

        def window_proc(_hwnd, _message, wparam, lparam):
            captured.append((wparam, lparam))
            return lparam

        callback = gui.WNDPROC(window_proc)
        max_wparam = (1 << pointer_bits) - 1
        self.assertEqual(callback(None, 0, max_wparam, -1), -1)
        self.assertEqual(captured, [(max_wparam, -1)])

    @unittest.skipUnless(os.name == "nt", "Win32 message APIs are Windows-only")
    def test_win32_message_api_uses_pointer_sized_signatures(self) -> None:
        class StubFunction:
            argtypes = None
            restype = None

        user32 = types.SimpleNamespace(
            SendMessageW=StubFunction(),
            PostMessageW=StubFunction(),
            DefWindowProcW=StubFunction(),
        )
        gui._configure_message_api(user32)

        expected = [gui.wintypes.HWND, gui.wintypes.UINT, gui.WPARAM, gui.LPARAM]
        self.assertEqual(user32.SendMessageW.argtypes, expected)
        self.assertEqual(user32.PostMessageW.argtypes, expected)
        self.assertEqual(user32.DefWindowProcW.argtypes, expected)
        self.assertIs(user32.SendMessageW.restype, gui.LRESULT)
        self.assertIs(user32.DefWindowProcW.restype, gui.LRESULT)

    def test_warning_uses_help_instead_of_exposing_technical_status(self) -> None:
        report = {
            "threads": {"status": "repairable"},
            "uac": {"status": "warning"},
        }
        self.assertEqual(gui.combined_status(report), "help")

    def test_repairable_status_is_exposed_when_all_other_checks_are_healthy(self) -> None:
        report = {
            "threads": {"status": "repairable"},
            "uac": {"status": "healthy"},
        }
        self.assertEqual(gui.combined_status(report), "repairable")

    def test_failed_check_blocks_guided_repair(self) -> None:
        report = {
            "threads": {"status": "repairable"},
            "uac": {"status": "failed"},
        }
        self.assertEqual(gui.combined_status(report), "help")

    def test_homepage_has_exactly_three_plain_chinese_statuses(self) -> None:
        self.assertEqual(
            set(gui.STATUS_LABELS),
            {"healthy", "repairable", "help"},
        )
        self.assertEqual(set(gui.STATUS_LABELS.values()), {"正常", "可以修复", "需要帮助"})

    def test_friendly_output_does_not_expose_internal_database_names(self) -> None:
        line = gui.friendly_line("threads", {"status": "repairable", "summary": "internal"})
        self.assertIn("安全补回", line)
        self.assertNotIn("sqlite", line.lower())
        self.assertNotIn("catalog", line.lower())

    def test_feedback_hides_titles_paths_ids_and_bodies(self) -> None:
        private_id = "11111111" + "-2222-4333-8444-555555555555"
        report = {
            "threads": {
                "status": "failed",
                "summary": r"failed C:\Users\Example " + private_id,
                "findings": {"active_unmapped_projectless": 1, "title": "private"},
            },
            "uac": {"status": "healthy", "summary": "ok", "findings": {}},
        }
        encoded = json.dumps(gui.public_feedback_payload(report), ensure_ascii=False)
        self.assertNotIn("Example", encoded)
        self.assertNotIn("11111111", encoded)
        self.assertNotIn("private", encoded)
        self.assertNotIn(private_id, encoded)
        self.assertNotIn("body", gui.public_feedback_payload(report)["checks"]["threads"])

    def test_executable_manifest_never_requests_elevation(self) -> None:
        manifest = ROOT / "windows" / "codex-thread-doctor.manifest"
        tree = ET.parse(manifest)
        levels = [element.attrib.get("level") for element in tree.iter() if element.tag.endswith("requestedExecutionLevel")]
        self.assertEqual(levels, ["asInvoker"])


if __name__ == "__main__":
    unittest.main()
