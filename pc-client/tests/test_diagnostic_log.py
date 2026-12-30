"""Run with: python -m unittest discover -s pc-client/tests -p test_diagnostic_log.py"""

import importlib.util
import json
import logging
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid
import zipfile


SOURCE = Path(__file__).resolve().parents[1] / "diagnostic_log.py"


class DiagnosticLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.environment = mock.patch.dict(os.environ, {
            "FAKEREMOTE_DIAGNOSTICS": "1",
            "FAKEREMOTE_LOG_DIR": str(self.root / "logs"),
        })
        self.environment.start()
        os.environ.pop("FAKEREMOTE_DIAGNOSTIC_BUILD", None)
        self.original_hooks = (sys.excepthook, threading.excepthook, sys.unraisablehook)
        self.module_name = "diagnostic_log_test_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(self.module_name, SOURCE)
        self.module = importlib.util.module_from_spec(spec)
        sys.modules[self.module_name] = self.module
        spec.loader.exec_module(self.module)

    def tearDown(self):
        self.module.shutdown_diagnostics()
        sys.excepthook, threading.excepthook, sys.unraisablehook = self.original_hooks
        sys.modules.pop(self.module_name, None)
        self.environment.stop()
        self.temp.cleanup()

    def records(self):
        self.assertTrue(self.module.flush_diagnostics())
        records = []
        for path in Path(self.module.get_log_dir()).glob("fakeRemote-*.jsonl*"):
            records.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
        return records

    def test_json_lines_include_context_and_redact_payloads(self):
        path = self.module.init_diagnostics()
        self.assertEqual(path, self.module.init_diagnostics())
        udid = "0123456789abcdef0123456789abcdef01234567"
        self.module.diag("test.record", session="h264-123", count=2, udid=udid,
                         clipboard_text="private clipboard", keysym=1234,
                         nested={"payload": b"private bytes"}, not_a_number=float("nan"))
        record = next(item for item in self.records() if item["event"] == "test.record")
        self.assertTrue(record["timestamp"].endswith("Z"))
        self.assertIsInstance(record["elapsed_ms"], (int, float))
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["thread"], threading.current_thread().name)
        self.assertEqual(record["fields"]["session"], "h264-123")
        self.assertEqual(record["fields"]["udid"], self.module.device_tag(udid))
        raw = Path(path).read_text(encoding="utf-8")
        self.assertNotIn(udid, raw)
        self.assertNotIn("private clipboard", raw)
        self.assertNotIn("private bytes", raw)

    def test_exception_has_safe_stack_and_os_error_fields(self):
        try:
            raise OSError(10054, "connection reset https://host.example/upload/private.mp4?token=secret URL url: /api/private?text=hidden")
        except OSError as exc:
            self.module.diag_exception("test.failure", exc)
        record = next(item for item in self.records() if item["event"] == "test.failure")
        raw = json.dumps(record)
        self.assertEqual(record["level"], "ERROR")
        self.assertEqual(record["fields"]["errno"], 10054)
        self.assertIn("test_exception_has_safe_stack_and_os_error_fields", record["traceback"])
        self.assertIn("test_diagnostic_log.py", record["traceback"])
        self.assertNotIn("raise OSError", record["traceback"])
        self.assertNotIn("private.mp4", raw)
        self.assertNotIn("token=secret", raw)
        self.assertNotIn("text=hidden", raw)

    def test_queue_full_does_not_block_and_reports_drops(self):
        bounded = queue.Queue(maxsize=1)
        producer = self.module._BoundedQueueHandler(bounded)
        sample = logging.LogRecord("test", logging.INFO, __file__, 0, "sample", (), None)
        producer.handle(sample)
        for _ in range(8):
            producer.handle(sample)
        self.assertEqual(bounded.qsize(), 1)
        self.assertEqual(producer.take_dropped(), 8)
        self.assertEqual(producer.take_dropped(), 0)
        self.module.init_diagnostics()
        state = self.module._STATE
        with state.producer._drop_lock:
            state.producer._dropped = 17
        self.module.diag("test.after_overflow")
        dropped = next(item for item in self.records() if item["event"] == "diagnostic.records_dropped")
        self.assertEqual(dropped["fields"]["count"], 17)

    def test_rotation_and_export_keep_valid_json(self):
        self.module._MAX_FILE_BYTES = 1000
        self.module._BACKUP_COUNT = 2
        self.module.init_diagnostics()
        for count in range(30):
            self.module.diag("test.rotate", count=count, metadata="x" * 150)
        self.assertTrue(self.module.flush_diagnostics())
        files = list(Path(self.module.get_log_dir()).glob("fakeRemote-*.jsonl*"))
        self.assertGreater(len(files), 1)
        self.assertLessEqual(len(files), 3)
        target = self.module.export_diagnostics(str(self.root / "diagnostics"))
        self.assertTrue(target.endswith(".zip"))
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(len(archive.namelist()), len(files) + 1)
            manifest = json.loads(archive.read("diagnostic-manifest.json"))
            self.assertTrue(manifest["flush_completed"])
            self.assertFalse(manifest["known_record_loss"])
            for name in archive.namelist():
                self.assertNotIn("/", name)
                if name == "diagnostic-manifest.json":
                    continue
                for line in archive.read(name).decode("utf-8").splitlines():
                    self.assertIn("event", json.loads(line))

    def test_hooks_forward_then_restore_originals(self):
        old_sys, old_thread, old_unraisable = mock.Mock(), mock.Mock(), mock.Mock()
        sys.excepthook, threading.excepthook, sys.unraisablehook = old_sys, old_thread, old_unraisable
        self.module.init_diagnostics()
        error = RuntimeError("test hook failure")
        sys.excepthook(RuntimeError, error, None)
        thread_args = SimpleNamespace(exc_value=error, thread=threading.current_thread())
        threading.excepthook(thread_args)
        unraisable_args = SimpleNamespace(exc_value=error, err_msg="finalizer", object=object())
        sys.unraisablehook(unraisable_args)
        old_sys.assert_called_once_with(RuntimeError, error, None)
        old_thread.assert_called_once_with(thread_args)
        old_unraisable.assert_called_once_with(unraisable_args)
        events = {item["event"] for item in self.records()}
        self.assertTrue({"crash.unhandled", "crash.thread", "crash.unraisable"} <= events)
        self.module.shutdown_diagnostics()
        self.assertIs(sys.excepthook, old_sys)
        self.assertIs(threading.excepthook, old_thread)
        self.assertIs(sys.unraisablehook, old_unraisable)

    def test_newer_exception_hook_is_not_overwritten_at_shutdown(self):
        self.module.init_diagnostics()
        replacement = mock.Mock()
        sys.excepthook = replacement
        self.module.shutdown_diagnostics()
        self.assertIs(sys.excepthook, replacement)

    def test_release_defaults_to_no_files_or_exception_hooks(self):
        os.environ.pop("FAKEREMOTE_DIAGNOSTICS", None)
        self.assertEqual(self.module.init_diagnostics(), "")
        self.module.diag("test.normal")
        self.module.diag_exception("test.failure", ConnectionError("USB disconnected"))
        self.assertFalse((self.root / "logs").exists())
        self.assertEqual((sys.excepthook, threading.excepthook, sys.unraisablehook), self.original_hooks)

    def test_disabled_does_not_install_hooks_or_create_files(self):
        os.environ["FAKEREMOTE_DIAGNOSTICS"] = "0"
        self.assertEqual(self.module.init_diagnostics(), "")
        self.module.diag("test.disabled")
        self.assertFalse((self.root / "logs").exists())
        self.assertIs(sys.excepthook, self.original_hooks[0])

    def test_unwritable_primary_falls_back_without_app_error(self):
        blocked = self.root / "not-a-directory"
        blocked.write_text("blocked", encoding="utf-8")
        os.environ["FAKEREMOTE_LOG_DIR"] = str(blocked)
        with mock.patch.object(self.module.tempfile, "gettempdir", return_value=str(self.root / "fallback")):
            path = self.module.init_diagnostics()
        self.assertTrue(Path(path).is_file())
        self.assertIn("fallback", path)
        started = next(item for item in self.records() if item["event"] == "diagnostic.started")
        self.assertTrue(started["fields"]["using_fallback"])
        self.assertEqual(len(started["fields"]["initialization_failures"]), 1)

    def test_disk_write_failure_does_not_stop_listener(self):
        self.module.init_diagnostics()
        self.assertTrue(self.module.flush_diagnostics())
        state = self.module._STATE
        with mock.patch.object(state.sink, "shouldRollover", side_effect=OSError("disk unavailable")):
            self.module.diag("test.write_failure")
            self.assertTrue(self.module.flush_diagnostics())
        self.assertIn("disk unavailable", state.sink.last_write_error)
        self.module.diag("test.after_write_failure")
        self.assertTrue(any(item["event"] == "test.after_write_failure" for item in self.records()))
        exported = self.module.export_diagnostics(str(self.root / "after-write-error.zip"))
        with zipfile.ZipFile(exported) as archive:
            manifest = json.loads(archive.read("diagnostic-manifest.json"))
        self.assertTrue(manifest["known_record_loss"])
        self.assertIn("disk unavailable", manifest["last_write_error"])

    def test_retention_prunes_old_log_files(self):
        directory = self.root / "logs"
        directory.mkdir()
        for index in range(8):
            (directory / f"fakeRemote-old-{index}.jsonl").write_text("old\n", encoding="utf-8")
        self.module._MAX_RETAINED_FILES = 3
        active = Path(self.module.init_diagnostics())
        self.assertTrue(active.is_file())
        self.assertLessEqual(len(list(directory.glob("fakeRemote-*.jsonl*"))), 3)


if __name__ == "__main__":
    unittest.main()
