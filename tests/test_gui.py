import importlib.util
import sys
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
    def test_combined_status_exposes_a_repair_when_one_is_available(self) -> None:
        report = {
            "threads": {"status": "repairable"},
            "uac": {"status": "warning"},
        }
        self.assertEqual(gui.combined_status(report), "repairable")

    def test_failed_check_blocks_guided_repair(self) -> None:
        report = {
            "threads": {"status": "repairable"},
            "uac": {"status": "failed"},
        }
        self.assertEqual(gui.combined_status(report), "failed")

    def test_all_five_statuses_have_plain_chinese_labels(self) -> None:
        self.assertEqual(
            set(gui.STATUS_LABELS),
            {"healthy", "warning", "repairable", "unsupported", "failed"},
        )
        for label in gui.STATUS_LABELS.values():
            self.assertTrue(label)

    def test_friendly_output_does_not_expose_internal_database_names(self) -> None:
        line = gui.friendly_line("threads", {"status": "repairable", "summary": "internal"})
        self.assertIn("已经保存", line)
        self.assertNotIn("sqlite", line.lower())
        self.assertNotIn("catalog", line.lower())

    def test_executable_manifest_never_requests_elevation(self) -> None:
        manifest = ROOT / "windows" / "codex-thread-doctor.manifest"
        tree = ET.parse(manifest)
        levels = [element.attrib.get("level") for element in tree.iter() if element.tag.endswith("requestedExecutionLevel")]
        self.assertEqual(levels, ["asInvoker"])


if __name__ == "__main__":
    unittest.main()
