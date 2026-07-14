import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import time
import unittest
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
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
    workspace = home.parent / "workspace"
    workspace.mkdir(exist_ok=True)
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
           r"C:\Users\Example", "vscode", "openai", None, 0, None, str(rollout_path)),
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
        "thread-workspace-root-hints": {"desktop": str(workspace)},
        "thread-projectless-output-directories": {"desktop": str(workspace / "2026-07-12" / "one" / "outputs")},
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
            global_state = json.loads((home / ".codex-global-state.json").read_text(encoding="utf-8"))
            self.assertIn("remote", global_state["projectless-thread-ids"])
            output = Path(global_state["thread-projectless-output-directories"]["remote"])
            self.assertTrue(doctor.path_is_under(str(output), str(base / "workspace")))
            self.assertRegex(output.parts[-3], r"\d{4}-\d{2}-\d{2}")
            with closing(sqlite3.connect(home / "state_6.sqlite")) as state:
                self.assertEqual(
                    state.execute("SELECT cwd FROM threads WHERE id='remote'").fetchone()[0],
                    r"C:\Users\Example",
                )

            second = doctor.repair_indexes(home, data)
            self.assertEqual(second["summary"], "没有需要修改的派生索引。")
            self.assertNotIn("backup_id", second)

            restored = doctor.restore_backup(home, data, repaired["backup_id"])
            self.assertEqual(restored["status"], "healthy")
            self.assertTrue((data / "backups" / restored["pre_restore_backup_id"]).exists())
            self.assertEqual(doctor.audit(home)["status"], "repairable")

    def test_catalog_timestamp_rounding_drift_is_tolerated_and_larger_drift_repairs(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            doctor.repair_indexes(home, data)

            catalog_path = home / "sqlite" / "codex-dev.db"
            with closing(sqlite3.connect(catalog_path)) as catalog:
                catalog.execute(
                    "UPDATE local_thread_catalog SET source_updated_at=source_updated_at+0.001 "
                    "WHERE thread_id='desktop'"
                )
                catalog.commit()
            self.assertEqual(doctor.audit(home)["status"], "healthy")

            with closing(sqlite3.connect(catalog_path)) as catalog:
                catalog.execute(
                    "UPDATE local_thread_catalog SET source_updated_at=source_updated_at+0.01 "
                    "WHERE thread_id='desktop'"
                )
                catalog.commit()
            self.assertEqual(doctor.audit(home)["status"], "repairable")
            self.assertEqual(doctor.repair_indexes(home, data)["status"], "healthy")
            self.assertEqual(doctor.audit(home)["status"], "healthy")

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

    def test_active_codex_is_rejected_before_backup_or_mutation(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            original = (home / ".codex-global-state.json").read_bytes()
            with patch.object(doctor, "codex_state_is_quiet", return_value=False):
                with self.assertRaisesRegex(doctor.DoctorError, "备份和修改前停止"):
                    doctor.repair_indexes(home, data)
            self.assertFalse(data.exists())
            self.assertEqual((home / ".codex-global-state.json").read_bytes(), original)

    def test_real_codex_home_is_not_quiet_while_desktop_process_exists(self) -> None:
        with writable_tempdir() as temp:
            home = Path(temp) / "codex"
            home.mkdir()
            with (
                patch.object(doctor, "default_codex_home", return_value=home),
                patch.object(doctor, "codex_desktop_running", return_value=True),
            ):
                self.assertFalse(doctor.codex_state_is_quiet(home, observation_seconds=0))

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
            ["rescue-check", "--hours", "24"],
            ["metadata-refresh", "--apply"],
        ]
        for argv in commands:
            with self.subTest(argv=argv):
                self.assertEqual(parser.parse_args(argv).command, argv[0])

    def test_public_tree_contains_no_private_runtime_artifacts(self) -> None:
        banned_suffixes = {".sqlite", ".db", ".jsonl", ".log"}
        offenders = [
            path for path in ROOT.rglob("*")
            if path.is_file() and path.suffix.lower() in banned_suffixes and "__pycache__" not in path.parts
        ]
        self.assertEqual(offenders, [])
        text = "\n".join(
            path.read_text(encoding="utf-8", errors="ignore")
            for path in ROOT.rglob("*")
            if path.is_file() and ".git" not in path.parts and "__pycache__" not in path.parts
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

    def test_audit_distinguishes_archived_remote_subagent_and_membership_mismatch(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home = base / "codex"
            home.mkdir()
            create_fixture(home)
            with closing(sqlite3.connect(home / "state_6.sqlite")) as state:
                state.execute("UPDATE threads SET archived=1 WHERE id='remote'")
                state.execute("UPDATE threads SET cwd=? WHERE id='desktop'", (str(base / "workspace" / "project"),))
                state.commit()
            global_path = home / ".codex-global-state.json"
            global_state = json.loads(global_path.read_text(encoding="utf-8"))
            global_state["electron-saved-workspace-roots"] = [str(base / "workspace")]
            global_path.write_text(json.dumps(global_state), encoding="utf-8")

            findings = doctor.audit(home)["findings"]
            self.assertEqual(findings["archived_remote_threads"], 1)
            self.assertEqual(findings["subagent_threads"], 1)
            self.assertEqual(findings["project_membership_mismatch"], 1)
            for category in doctor.AUDIT_CATEGORIES:
                self.assertIn(category, findings)

    def test_atomic_json_update_stops_after_bounded_live_overwrites(self) -> None:
        with writable_tempdir() as temp:
            path = Path(temp) / "state.json"
            path.write_text('{"preserved":1}', encoding="utf-8")
            original_replace = os.replace
            calls = 0

            def overwrite_after_replace(source, target):
                nonlocal calls
                calls += 1
                original_replace(source, target)
                Path(target).write_text(json.dumps({"preserved": 1, "external": calls}), encoding="utf-8")

            with patch.object(doctor.os, "replace", side_effect=overwrite_after_replace):
                with self.assertRaises(doctor.LiveStateConflict):
                    doctor.atomic_json_update(
                        path,
                        lambda value: value.update({"doctor": True}) or 1,
                        retries=3,
                        cooldown=0,
                    )
            self.assertEqual(calls, 3)
            self.assertIn("external", json.loads(path.read_text(encoding="utf-8")))

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_dpapi_metadata_and_confirmation_code_lifecycle(self) -> None:
        with writable_tempdir() as temp:
            data = Path(temp) / "doctor"
            encrypted = data / "state" / "roundtrip.dpapi"
            doctor.write_encrypted_json(encrypted, {"value": "secret"})
            self.assertNotIn(b"secret", encrypted.read_bytes())
            self.assertEqual(doctor.read_encrypted_json(encrypted), {"value": "secret"})

            code = doctor.issue_confirmation_code(data, "task", "restore", "backup", "state-a")
            self.assertFalse(doctor.consume_confirmation_code(data, code, "task", "restore", "backup", "state-b"))
            self.assertTrue(doctor.consume_confirmation_code(data, code, "task", "restore", "backup", "state-a"))
            self.assertFalse(doctor.consume_confirmation_code(data, code, "task", "restore", "backup", "state-a"))

    def test_attachment_preview_rejects_sensitive_outside_and_oversized_files(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            allowed = base / "allowed"
            allowed.mkdir()
            good = allowed / "notes.txt"
            good.write_text("safe", encoding="utf-8")
            sensitive = allowed / ".env"
            sensitive.write_text("TOKEN=value", encoding="utf-8")
            oversized = allowed / "large.bin"
            with oversized.open("wb") as handle:
                handle.truncate(doctor.MAX_ATTACHMENT_BYTES + 1)
            outside = base / "outside.txt"
            outside.write_text("outside", encoding="utf-8")

            preview = doctor.validate_recovery_attachments([good, sensitive, oversized, outside], allowed)
            self.assertEqual([item["name"] for item in preview["accepted"]], ["notes.txt"])
            self.assertEqual(len(preview["rejected"]), 3)
            self.assertEqual(preview["total_bytes"], 4)

    def test_mobile_report_is_recent_redacted_and_contains_no_body(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home = base / "codex"
            home.mkdir()
            create_fixture(home)
            now = int(time.time() * 1000)
            with closing(sqlite3.connect(home / "state_6.sqlite")) as state:
                state.execute("UPDATE threads SET updated_at_ms=? WHERE id='remote'", (now,))
                state.commit()
            report = doctor.mobile_rescue_check(home, 24)
            encoded = json.dumps(report, ensure_ascii=False)
            self.assertIn("active_unmapped_projectless", encoded)
            self.assertNotIn("Remote task", encoded)
            self.assertNotIn("remote.jsonl", encoded)
            self.assertFalse(report["body_included"])

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_encrypted_metadata_prunes_expired_snapshots(self) -> None:
        with writable_tempdir() as temp:
            base = Path(temp)
            home, data = base / "codex", base / "doctor"
            home.mkdir()
            create_fixture(home)
            old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat().replace("+00:00", "Z")
            doctor.write_encrypted_json(
                doctor.metadata_path(data),
                {"schema_version": 1, "snapshots": [{"recorded_at": old, "tasks": []}], "events": []},
            )
            details = doctor.update_metadata_snapshot(home, data)
            state = doctor.read_encrypted_json(doctor.metadata_path(data))
            self.assertEqual(details["snapshots"], 1)
            self.assertEqual(len(state["snapshots"]), 1)
            self.assertNotIn("first_user_message", json.dumps(state))

    def test_runtime_has_no_network_listener_or_upload_client(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("socket.listen", source)
        self.assertNotIn("requests.post", source)
        self.assertNotIn("urllib.request", source)

    def test_update_notice_is_local_and_does_not_auto_download(self) -> None:
        with writable_tempdir() as temp:
            root = Path(temp)
            (root / "latest-version.txt").write_text("0.4.1\n", encoding="utf-8")
            self.assertEqual(doctor.detect_local_update(root), "0.4.1")
            (root / "latest-version.txt").write_text("0.4.0\n", encoding="utf-8")
            self.assertIsNone(doctor.detect_local_update(root))

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_recovery_relation_is_deduplicated_and_confirmation_expires(self) -> None:
        with writable_tempdir() as temp:
            data = Path(temp) / "doctor"
            self.assertTrue(doctor.register_recovery_relation(data, "source-a", "recovery-1", "summary"))
            self.assertFalse(doctor.register_recovery_relation(data, "source-a", "recovery-2", "summary"))
            self.assertTrue(doctor.register_recovery_relation(data, "source-a", "recovery-3", "full"))

            code = doctor.issue_confirmation_code(data, "task", "copy", "backup", "state", ttl_seconds=1)
            confirmation = doctor.read_encrypted_json(doctor.confirmation_path(data))
            confirmation["records"][-1]["expires_at"] = "2000-01-01T00:00:00Z"
            doctor.write_encrypted_json(doctor.confirmation_path(data), confirmation)
            self.assertFalse(doctor.consume_confirmation_code(data, code, "task", "copy", "backup", "state"))

    def test_watcher_only_uses_safe_derived_repairs(self) -> None:
        report = {
            "status": "repairable",
            "findings": {
                "safe_projectless_mappings": 1,
                "archived_remote_threads": 3,
                "project_membership_mismatch": 2,
            },
        }
        self.assertTrue(doctor.watcher_safe_repair_available(report))
        report["findings"]["safe_projectless_mappings"] = 0
        self.assertFalse(doctor.watcher_safe_repair_available(report))

    @unittest.skipUnless(os.name == "nt", "file locking test is Windows-only")
    def test_process_lock_rejects_a_second_writer(self) -> None:
        with writable_tempdir() as temp:
            lock = Path(temp) / "repair.lock"
            with doctor.process_lock(lock):
                with self.assertRaises(doctor.DoctorError):
                    with doctor.process_lock(lock):
                        pass


if __name__ == "__main__":
    unittest.main()
