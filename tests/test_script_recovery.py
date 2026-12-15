import io
import json
from pathlib import Path
import posixpath
import stat
import tempfile
import time
import unittest

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS, shell_command
from navdesk.reports import UNCONFIRMED_EXIT_ERROR, recoverable_report
from navdesk.ssh import mkdir_remote
from test_core import remote_payload
from test_reports import ContextSFTP, ScriptChannel, ScriptClient, png_bytes


class RecoverySFTP(ContextSFTP):
    def open(self, path, mode="rb"):
        self.lstat(path)
        return io.BytesIO(self.entries[path][1])


class RecoveryChannel(ScriptChannel):
    def export(self):
        client = self.client
        folder = "goal_accuracy" if client.kind == "goal" else "path_deviation"
        directory = self.remote_dir + "/" + folder + "/2026-12-14/session"
        mkdir_remote(client.sftp, directory)
        images = ["details_001.png", "details_002.png"]
        for name in images:
            client.sftp.entries[directory + "/" + name] = (stat.S_IFREG | 0o644, png_bytes())
        result = {"schema": 1, "kind": client.kind, "valid_count": 2, "results": [{}, {}],
                  "end_time": "2026-12-14T10:48:31+08:00", "images": images}
        result.update(client.manifest_changes)
        client.sftp.entries[directory + "/results.json"] = (stat.S_IFREG | 0o644, json.dumps(result).encode())
        if client.marker is not None:
            content = client.marker if isinstance(client.marker, bytes) else (str(client.marker) + "\n").encode()
            client.sftp.entries[posixpath.dirname(self.remote_dir) + "/.navdesk_exit_status"] = (stat.S_IFREG | 0o644, content)
        self.output += b"PNG/JSON saved\n"
        self.finished = True

    def recv_exit_status(self):
        return self.client.exit_code


class RecoveryClient(ScriptClient):
    def __init__(self):
        super().__init__(interruptible=True, exit_code=-1)
        self.sftp = RecoverySFTP()
        self.kind = "goal"
        self.marker = 0
        self.manifest_changes = {}
        self.channels = []

    def open_session(self, **kwargs):
        channel = RecoveryChannel(self)
        self.channels.append(channel)
        return channel


class ScriptRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        bundle = self.root / "bundle"
        for name in ("goal_accuracy.sh", "path_deviation.sh"):
            source = bundle / "scripts/cruise" / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("# test fixture\n", encoding="utf-8")
        self.api = DesktopApi(self.root / "config", bundle=bundle)
        self.client = RecoveryClient()
        self.api._client = self.client
        self.api._connection = {"status": "connected", "host": "test", "port": 22, "username": "test"}
        self.settings = dict(DEFAULTS, host="test", username="test", environment="", local_results=str(self.root / "results"))

    def run_and_stop(self, script="cruise_goal"):
        self.client.kind = "path" if script == "cruise_path" else "goal"
        response = self.api.run_script(script, self.settings)
        self.assertTrue(response["ok"], response)
        job = self.api._jobs[response["data"]["id"]]
        deadline = time.monotonic() + 3
        while job["status"] == "queued" and time.monotonic() < deadline:
            time.sleep(.01)
        self.api.stop_job(job["id"])
        job["thread"].join(5)
        self.assertFalse(job["thread"].is_alive())
        return job, self.api._reports.get(job["report_id"])

    def retry(self, report):
        response = self.api.retry_report(report["id"])
        self.assertTrue(response["ok"], response)
        job = self.api._jobs[response["data"]["id"]]
        job["thread"].join(5)
        self.assertFalse(job["thread"].is_alive())
        return job, self.api._reports.get(report["id"])

    def test_both_cruise_scripts_stop_and_download_when_ssh_omits_exit_status(self):
        for script in ("cruise_goal", "cruise_path"):
            with self.subTest(script=script):
                job, report = self.run_and_stop(script)
                self.assertEqual((job["status"], job["exit_code"]), ("stopped", 0))
                self.assertEqual(report["status"], "completed")
                self.assertEqual(len(report["images"]), 2)
                self.assertIn("trap ':' INT", remote_payload(self.client.commands[-1]))
                self.assertIn(".navdesk_exit_status", remote_payload(self.client.commands[-1]))

    def test_nonzero_marker_does_not_hide_export_or_execution_errors(self):
        self.client.marker = 7
        job, report = self.run_and_stop()
        self.assertEqual((job["status"], job["exit_code"]), ("failed", 7))
        self.assertEqual((report["status"], len(report["images"])), ("partial", 2))

    def test_known_ssh_failure_is_not_overridden_by_a_success_marker(self):
        self.client.exit_code = 3
        job, report = self.run_and_stop()
        self.assertEqual(job["exit_code"], 3)
        self.assertEqual(report["status"], "partial")

    def test_missing_marker_keeps_unknown_execution_until_verified_retry(self):
        self.client.marker = None
        job, report = self.run_and_stop()
        self.assertEqual((job["status"], job["exit_code"]), ("failed", -1))
        self.assertIsNone(report["execution_status"])
        self.assertFalse(report["images"])
        self.assertTrue(recoverable_report(report))
        commands = list(self.client.commands)
        job, report = self.retry(report)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(len(report["images"]), 2)
        self.assertIn("退出状态未确认", report["error"])
        self.assertEqual(self.client.commands, commands)

    def test_old_cruise_records_without_a_marker_can_recover_completed_images(self):
        self.client.marker = None
        _, report = self.run_and_stop("cruise_path")
        self.api._reports.update(report["id"], exit_status_path=None, exit_code=None)
        self.assertTrue(self.api._reports.snapshot()[0]["recoverable"])
        _, recovered = self.retry(report)
        self.assertEqual((recovered["status"], len(recovered["images"])), ("partial", 2))

    def test_unfinished_or_invalid_image_manifests_are_not_downloaded(self):
        self.client.marker = None
        for changes in ({"images": []}, {"images": ["../outside.png"]}, {"images": ["missing.png"]},
                        {"image_error": "render failed"}, {"kind": "path"}, {"valid_count": 0}, {"results": []}):
            with self.subTest(changes=changes):
                self.client.manifest_changes = changes
                _, report = self.run_and_stop()
                _, report = self.retry(report)
                self.assertEqual(report["status"], "failed")
                self.assertIsNone(report["execution_status"])
                self.assertFalse(report["images"])

    def test_status_marker_requires_a_small_regular_file_and_valid_exit_code(self):
        path = "/status"
        for value in (b"", b"-1\n", b"256\n", b"999\n", b"0", b"0\n0", b" 0\n", b"00\n", b"x\n"):
            with self.subTest(value=value):
                self.client.sftp.entries[path] = (stat.S_IFREG | 0o644, value)
                self.assertIsNone(self.api._read_remote_exit_status(self.client, path))
        for value in (0, 1, 130, 143, 255):
            self.client.sftp.entries[path] = (stat.S_IFREG | 0o644, (str(value) + "\n").encode())
            self.assertEqual(self.api._read_remote_exit_status(self.client, path), value)
        self.client.sftp.entries[path] = (stat.S_IFLNK | 0o777, b"0\n")
        self.assertIsNone(self.api._read_remote_exit_status(self.client, path))

    def test_recovery_requires_same_host_and_no_active_task(self):
        self.client.marker = None
        _, report = self.run_and_stop()
        self.api._connection["host"] = "other"
        self.assertFalse(self.api.retry_report(report["id"])["ok"])
        self.api._connection["host"] = "test"
        self.api._new_job("busy", "script").update(report_id=report["id"])
        self.assertFalse(self.api.retry_report(report["id"])["ok"])

    def test_only_failed_cruise_exports_or_owned_completion_records_are_recoverable(self):
        record = dict(status="failed", script_id="cruise_goal", error=UNCONFIRMED_EXIT_ERROR)
        self.assertTrue(recoverable_report(record))
        for changes in ({"script_id": "navigation"}, {"status": "running"}, {"error": "connection lost"}, {"execution_status": "failed"}):
            self.assertFalse(recoverable_report(dict(record, **changes)))

    def test_ordinary_commands_keep_the_existing_shell_contract(self):
        command = remote_payload(shell_command("ros2 topic list", DEFAULTS))
        self.assertNotIn("trap", command)
        self.assertTrue(command.endswith("ros2 topic list"))


if __name__ == "__main__":
    unittest.main()
