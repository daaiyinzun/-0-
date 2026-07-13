import importlib.util
import json
import shutil
import sqlite3
import sys
import unittest
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "codex_thread_doctor.py"
SPEC = importlib.util.spec_from_file_location("codex_thread_doctor", MODULE_PATH)
doctor = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = doctor
SPEC.loader.exec_module(doctor)


@contextmanager
def writable_tempdir():
    path = ROOT / f".test-{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def create_fixture(home: Path) -> None:
    (home / "sqlite").mkdir(parents=True)
    rollout_dir = home / "sessions"
    rollout_dir.mkdir()
    rollout_path = rollout_dir / "remote.jsonl"
    rollout_path.write_text("{}\n", encoding="utf-8")

    with closing(sqlite3.connect(home / "state_6.sqlite")) as state:
        state.execute("""
          CREATE TABLE threads (
            id TEXT PRIMARY KEY, title TEXT, first_user_message TEXT,
            created_at INTEGER, updated_at INTEGER, created_at_ms INTEGER,
            updated_at_ms INTEGER, cwd TEXT, source TEXT, model_provider TEXT,
            git_branch TEXT, archived INTEGER, thread_source TEXT, rollout_path TEXT
          )
        """)
        rows = [
          ("desktop", "Desktop task", "Desktop task", 100, 110, 100000, 110000,
           r"C:\Work\2026-07-12\one", "vscode", "custom", None, 0, "user", None),
          ("remote", "Remote task", "Remote task", 120, 140, 120000, 140000,
           r"C:\Work\2026-07-12\two", "vscode", "openai", None, 0, None, str(rollout_path)),
          ("guardian", "Guardian", "Guardian", 130, 150, 130000, 150000,
           r"C:\Work\g", '{"subagent":{}}', "custom", None, 0, "subagent", None),
          ("archived", "Old task", "Old task", 90, 95, 90000, 95000,
           r"C:\Work\old", "vscode", "custom", None, 1, "user", None),
        ]
        state.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        state.commit()

    with closing(sqlite3.connect(home / "sqlite" / "codex-dev.db")) as catalog:
        catalog.executescript("""
          CREATE TABLE local_thread_catalog (
            host_id TEXT NOT NULL, thread_id TEXT NOT NULL, display_title TEXT NOT NULL,
            source_created_at REAL NOT NULL, source_updated_at REAL NOT NULL,
            cwd TEXT NOT NULL, source_kind TEXT NOT NULL, source_detail TEXT,
            model_provider TEXT NOT NULL, git_branch TEXT, observation_sequence INTEGER NOT NULL,
            missing_candidate INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(host_id, thread_id)
          );
          CREATE TABLE local_thread_catalog_sync_state (
            host_id TEXT PRIMARY KEY, watermark_updated_at REAL,
            initial_build_complete INTEGER NOT NULL DEFAULT 0,
            observation_sequence INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE local_thread_catalog_metadata (
            id INTEGER PRIMARY KEY, catalog_revision INTEGER NOT NULL DEFAULT 0
          );
          INSERT INTO local_thread_catalog_sync_state VALUES ('local', NULL, 0, 3);
          INSERT INTO local_thread_catalog_metadata VALUES (1, 0);
          INSERT INTO local_thread_catalog VALUES
            ('local','remote','stale',120,120,'C:\\Work\\2026-07-12\\two','vscode',NULL,'openai',NULL,3,0);
          INSERT INTO local_thread_catalog VALUES
            ('local','archived','Old task',90,95,'C:\\Work\\old','vscode',NULL,'custom',NULL,2,0);
        """)
        catalog.commit()

    (home / "session_index.jsonl").write_text(
        json.dumps({"id": "desktop", "thread_name": "Desktop task", "updated_at": "x"}) + "\n",
        encoding="utf-8",
    )
    (home / ".codex-global-state.json").write_text(json.dumps({
        "projectless-thread-ids": ["desktop"],
        "thread-workspace-root-hints": {"desktop": r"C:\Work"},
        "thread-projectless-output-directories": {"desktop": r"C:\Work\2026-07-12\one\outputs"},
    }), encoding="utf-8")
    (home / "config.toml").write_text(
        'sandbox_mode = "workspace-write"\n\n'
        '[features]\nnetwork_proxy = true\n\n'
        '[sandbox_workspace_write]\nnetwork_access = true\n\n'
        '[windows]\nsandbox = "elevated"\n',
        encoding="utf-8",
    )


class DoctorTests(unittest.TestCase):
    def test_index_audit_repair_idempotency_and_restore(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)

            first = doctor.audit(home)
            self.assertEqual(first["status"], "repairable")
            self.assertGreater(first["findings"]["catalog_missing_or_stale"], 0)
            serialized = json.dumps(first, ensure_ascii=False)
            self.assertNotIn("Remote task", serialized)
            self.assertNotIn(r"C:\Work", serialized)
            self.assertFalse(data.exists(), "read-only audit must not create the data directory")

            repaired = doctor.repair_indexes(home, data)
            self.assertEqual(repaired["status"], "healthy")
            self.assertTrue((data / "backups" / repaired["backup_id"] / "manifest.json").exists())
            self.assertEqual(doctor.audit(home)["status"], "healthy")

            second = doctor.repair_indexes(home, data)
            self.assertEqual(second["summary"], "没有需要修改的派生索引。")
            self.assertNotIn("backup_id", second)

            restored = doctor.restore_backup(home, data, repaired["backup_id"])
            self.assertEqual(restored["status"], "healthy")
            self.assertTrue((data / "backups" / restored["pre_restore_backup_id"]).exists())
            self.assertEqual(doctor.audit(home)["status"], "repairable")

    def test_uac_diagnosis_and_narrow_fix(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            logs = home / "logs"
            logs.mkdir()
            (logs / "sandbox.log").write_text(
                "codex-windows-sandbox-setup.exe setup refresh "
                "stored_ports=[12345] desired_ports=[23456] sandbox setup required\n",
                encoding="utf-8",
            )

            with patch.dict(doctor.os.environ, {"LOCALAPPDATA": str(base / "local")}, clear=False):
                diagnosis = doctor.diagnose_uac(home)
                self.assertEqual(diagnosis["status"], "repairable")
                self.assertTrue(diagnosis["findings"]["network_proxy_setup_conflict"])

                fixed = doctor.fix_uac(
                    home, data, set_unelevated=False, accept_weaker_isolation=False
                )
            self.assertEqual(fixed["status"], "healthy")
            self.assertTrue((data / "backups" / fixed["backup_id"] / "config.toml").exists())
            values = doctor.parse_simple_toml(home / "config.toml")
            self.assertIs(values[("features", "network_proxy")], False)
            self.assertIs(values[("sandbox_workspace_write", "network_access")], True)
            self.assertEqual(values[("", "sandbox_mode")], "workspace-write")
            self.assertEqual(values[("windows", "sandbox")], "elevated")

    def test_uac_fix_rolls_back_if_non_target_settings_change(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            logs = home / "logs"
            logs.mkdir()
            (logs / "sandbox.log").write_text(
                "sandbox setup required stored_ports=[12345] desired_ports=[23456]",
                encoding="utf-8",
            )
            config = home / "config.toml"
            original = config.read_text(encoding="utf-8")

            def unsafe_edit(text, section, key, value):
                return text.replace(
                    "network_proxy = true", "network_proxy = false"
                ).replace("network_access = true", "network_access = false")

            with patch.dict(doctor.os.environ, {"LOCALAPPDATA": str(base / "local")}, clear=False):
                with patch.object(doctor, "set_toml_value", side_effect=unsafe_edit):
                    with self.assertRaisesRegex(doctor.DoctorError, "已自动恢复原文件"):
                        doctor.fix_uac(
                            home,
                            data,
                            set_unelevated=False,
                            accept_weaker_isolation=False,
                        )
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_unelevated_requires_explicit_acknowledgment(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            with self.assertRaises(doctor.DoctorError):
                doctor.fix_uac(home, data, set_unelevated=True, accept_weaker_isolation=False)

            with patch.dict(doctor.os.environ, {"LOCALAPPDATA": str(base / "local")}, clear=False):
                fixed = doctor.fix_uac(home, data, set_unelevated=True, accept_weaker_isolation=True)
            self.assertIn("windows.sandbox -> unelevated", fixed["changes"])
            values = doctor.parse_simple_toml(home / "config.toml")
            self.assertEqual(values[("windows", "sandbox")], "unelevated")

    def test_unknown_thread_schema_fails_closed(self) -> None:
        with writable_tempdir() as temp:
            home = Path(temp)
            with closing(sqlite3.connect(home / "state_99.sqlite")) as state:
                state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
                state.commit()
            with self.assertRaises(doctor.UnsupportedSchema):
                doctor.audit(home)

    def test_newest_unknown_state_db_never_falls_back_to_older_data(self) -> None:
        with writable_tempdir() as temp:
            home = Path(temp)
            create_fixture(home)
            with closing(sqlite3.connect(home / "state_7.sqlite")) as state:
                state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
                state.commit()
            with self.assertRaisesRegex(doctor.UnsupportedSchema, "不会使用可能过期"):
                doctor.audit(home)

    def test_malformed_global_state_fails_closed(self) -> None:
        with writable_tempdir() as temp:
            home = Path(temp)
            create_fixture(home)
            (home / ".codex-global-state.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(doctor.UnsupportedSchema):
                doctor.audit(home)

    def test_malformed_session_index_is_preserved_and_repair_is_idempotent(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            index = home / "session_index.jsonl"
            index.write_text("not-json-without-newline", encoding="utf-8")

            repaired = doctor.repair_indexes(home, data)
            self.assertEqual(repaired["status"], "healthy")
            self.assertTrue(index.read_text(encoding="utf-8").startswith("not-json-without-newline\n"))
            self.assertEqual(doctor.repair_indexes(home, data)["status"], "healthy")
            self.assertEqual(doctor.audit(home)["status"], "healthy")

    def test_backup_manifest_records_hashes_and_rejects_tampering(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            repaired = doctor.repair_indexes(home, data)
            backup_dir = data / "backups" / repaired["backup_id"]
            manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 2)
            present = [item for item in manifest["files"] if item["present"]]
            self.assertTrue(all(len(item["sha256"]) == 64 for item in present))

            index_backup = backup_dir / "session_index.jsonl"
            index_backup.write_text("tampered", encoding="utf-8")
            with self.assertRaisesRegex(doctor.DoctorError, "完整性校验失败"):
                doctor.restore_backup(home, data, repaired["backup_id"])
            self.assertEqual(doctor.audit(home)["status"], "healthy")

    def test_repair_failure_rolls_back_and_removes_new_files(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            (home / "session_index.jsonl").unlink()

            with patch.object(
                doctor,
                "repair_projectless_state",
                side_effect=doctor.DoctorError("simulated failure"),
            ):
                with self.assertRaisesRegex(doctor.DoctorError, "已自动恢复原文件"):
                    doctor.repair_indexes(home, data)

            self.assertFalse((home / "session_index.jsonl").exists())
            self.assertEqual(doctor.audit(home)["status"], "repairable")

    def test_restore_failure_rolls_back_to_pre_restore_state(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            repaired = doctor.repair_indexes(home, data)
            original_atomic_restore = doctor.atomic_restore
            call_count = 0

            def fail_once(source, target):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise OSError("simulated restore interruption")
                return original_atomic_restore(source, target)

            with patch.object(doctor, "atomic_restore", side_effect=fail_once):
                with self.assertRaisesRegex(doctor.DoctorError, "已回到恢复前状态"):
                    doctor.restore_backup(home, data, repaired["backup_id"])
            self.assertEqual(doctor.audit(home)["status"], "healthy")

    def test_report_error_redaction_removes_paths_and_ids(self) -> None:
        value = doctor.redact_text(
            "failed at " + "D:\\Sandbox\\" + "Example\\private\\state_7.sqlite "
            "11111111" + "-2222-4333-8444-555555555555"
        )
        self.assertNotIn("Example", value)
        self.assertNotIn("12345678", value)
        self.assertIn("<local-path>", value)
        self.assertIn("<id>", value)

    def test_watcher_log_rotation_is_bounded(self) -> None:
        with writable_tempdir() as temp:
            log = Path(temp) / "watch.log"
            log.write_text("old-log-content", encoding="utf-8")
            doctor.append_watch_log(log, "new entry", max_bytes=5)
            self.assertEqual(log.read_text(encoding="utf-8"), "new entry\n")
            self.assertEqual(
                log.with_suffix(".log.1").read_text(encoding="utf-8"),
                "old-log-content",
            )

    def test_documented_cli_shapes_parse(self) -> None:
        parser = doctor.build_parser()
        commands = [
            ["audit"],
            ["audit", "--json", "--output", "report.json"],
            ["repair-index", "--apply"],
            ["diagnose-uac"],
            ["fix-uac", "--apply"],
            ["fix-uac", "--set-unelevated", "--accept-weaker-isolation", "--apply"],
            ["restore", "--backup", "20260713-184201-456", "--apply"],
            ["watch", "--apply", "--interval", "60"],
        ]
        for argv in commands:
            with self.subTest(argv=argv):
                self.assertEqual(parser.parse_args(argv).command, argv[0])

    def test_public_tree_contains_no_private_runtime_artifacts(self) -> None:
        banned_suffixes = {".sqlite", ".db", ".jsonl", ".log"}
        offenders = [
            path for path in ROOT.rglob("*")
            if path.is_file() and path.suffix.lower() in banned_suffixes
        ]
        self.assertEqual(offenders, [])
        text = "\n".join(
            path.read_text(encoding="utf-8", errors="ignore")
            for path in ROOT.rglob("*")
            if path.is_file() and ".git" not in path.parts
        )
        private_user_path = "D:\\Sandbox\\" + "Example"
        private_thread_id = "11111111" + "-2222-4333-8444-555555555555"
        self.assertNotIn(private_user_path, text)
        self.assertNotIn(private_thread_id, text)

    def test_public_docs_keep_required_disclosures_without_placeholders(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        guide = next((ROOT / "docs" / "zh-CN").glob("*.md")).read_text(encoding="utf-8")
        self.assertIn("非官方 Codex 辅助工具", readme)
        self.assertIn("实验性读取 Codex Desktop 的本地派生数据格式", readme)
        self.assertNotIn("截图占位", guide)
        self.assertLessEqual(len(guide.splitlines()), 140)


if __name__ == "__main__":
    unittest.main()
