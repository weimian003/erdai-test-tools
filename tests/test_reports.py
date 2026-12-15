import base64
import io
import json
import shlex
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS
from navdesk.reports import ReportStore
from navdesk.ssh import mkdir_remote
from test_core import FakeSFTP, remote_payload


def png_bytes():
    image = Image.new("RGB", (640, 320), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 20, 620, 60), fill="#16805c")
    draw.text((30, 90), "Test report: sample data", fill="#25322f")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


class ContextSFTP(FakeSFTP):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def get_channel(self):
        return SimpleNamespace(settimeout=lambda value: None)


class ScriptChannel:
    def __init__(self, client):
        self.client = client
        self.output = b""
        self.finished = False
        self.interrupted = False
        self.remote_dir = None

    def get_pty(self, **kwargs):
        pass

    def settimeout(self, timeout):
        pass

    def exec_command(self, command):
        self.client.commands.append(command)
        payload = remote_payload(command)
        args = shlex.split(payload.splitlines()[-1])
        self.remote_dir = args[args.index("--output-dir") + 1]
        self.output = "脚本监控已启动\n".encode()
        if not self.client.interruptible:
            self.export()

    def export(self):
        directory = self.remote_dir + "/goal_accuracy/2026-12-03/session"
        mkdir_remote(self.client.sftp, directory)
        for name in ("details_001.png", "details_002.png"):
            self.client.sftp.entries[directory + "/" + name] = (0o100644, png_bytes())
        self.client.sftp.entries[directory + "/results.json"] = (0o100644, b'{"valid_count":2}')
        self.output += "PNG/JSON 已保存\n".encode()
        self.finished = True

    def sendall(self, content):
        if content == b"\x03":
            self.interrupted = True
            self.export()

    def recv_ready(self):
        return bool(self.output)

    def recv(self, count):
        output = self.output[:count]
        self.output = self.output[count:]
        return output

    def exit_status_ready(self):
        return self.finished

    def recv_exit_status(self):
        return 130 if self.interrupted else self.client.exit_code

    def close(self):
        pass


class ScriptClient:
    def __init__(self, interruptible=False, exit_code=0):
        self.sftp = ContextSFTP()
        self.commands = []
        self.interruptible = interruptible
        self.exit_code = exit_code

    def get_transport(self):
        return self

    def is_active(self):
        return True

    def open_session(self, **kwargs):
        return ScriptChannel(self)

    def open_sftp(self):
        return self.sftp


class ReportWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        bundle = self.root / "bundle"
        source = bundle / "scripts/navigation/goal_accuracy_test.py"
        source.parent.mkdir(parents=True)
        source.write_text("# Test-only script fixture\n", encoding="utf-8")
        self.api = DesktopApi(self.root / "config", bundle=bundle)
        self.client = ScriptClient()
        self.api._client = self.client
        self.api._connection = {"status": "connected", "host": "test", "port": 22, "username": "test"}
        self.settings = dict(DEFAULTS, host="test", username="test", environment="", local_results=str(self.root / "results"))

    def run_script(self):
        response = self.api.run_script("navigation", self.settings)
        self.assertTrue(response["ok"], response)
        job = self.api._jobs[response["data"]["id"]]
        return job

    def finish(self, job):
        job["thread"].join(5)
        self.assertFalse(job["thread"].is_alive())
        return self.api._reports.get(job["report_id"])

    def test_upload_run_collect_and_local_image_preview(self):
        job = self.run_script()
        report = self.finish(job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(len(report["images"]), 2)
        self.assertEqual(len(self.client.commands), 1)
        self.assertTrue(any(name.endswith("goal_accuracy_test.py") for name in self.client.sftp.entries))
        self.assertTrue(Path(report["local_dir"]).is_dir())
        self.assertTrue(list(Path(report["local_dir"]).rglob("results.json")))
        image = self.api.report_image(report["id"], 0)
        self.assertTrue(image["ok"], image)
        image_data = base64.b64decode(image["data"]["data"].split(",", 1)[1])
        with Image.open(io.BytesIO(image_data)) as bitmap:
            self.assertEqual(bitmap.size, (640, 320))
        self.assertEqual(len(ReportStore(self.root / "config").snapshot()[0]["images"]), 2)

    def test_stop_exports_then_downloads_instead_of_cancelling_download(self):
        self.client.interruptible = True
        job = self.run_script()
        deadline = time.monotonic() + 3
        while job["status"] == "queued" and time.monotonic() < deadline:
            time.sleep(.02)
        self.api.stop_job(job["id"])
        report = self.finish(job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(len(report["images"]), 2)

    def test_nonzero_exit_preserves_generated_partial_results(self):
        self.client.exit_code = 2
        report = self.finish(self.run_script())
        self.assertEqual(report["status"], "partial")
        self.assertEqual(len(report["images"]), 2)
        self.assertIn("退出码 2", report["error"])

    def test_cancel_result_collection_does_not_interrupt_remote_execution(self):
        collecting = threading.Event()
        release = threading.Event()
        original = self.api._collect_report
        def delayed_collect(*args, **kwargs):
            collecting.set()
            release.wait(5)
            return original(*args, **kwargs)
        with patch.object(self.api, "_collect_report", side_effect=delayed_collect):
            job = self.run_script()
            try:
                self.assertTrue(collecting.wait(3))
                self.assertEqual(job["status"], "collecting")
                self.assertIsNone(job["channel"])
                for _ in range(3):
                    self.assertTrue(self.api.stop_job(job["id"])["ok"])
                self.assertTrue(job["cancel"].is_set())
            finally:
                release.set()
                report = self.finish(job)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(report["status"], "cancelled")
        self.assertEqual(report["execution_status"], "completed")
        self.assertEqual(len(self.client.commands), 1)

    def test_download_failure_retry_never_reruns_script(self):
        original = self.client.sftp.get
        self.client.sftp.get = lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("download lost connection"))
        report = self.finish(self.run_script())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["execution_status"], "completed")
        self.client.sftp.get = original
        result = self.api.retry_report(report["id"])
        self.assertTrue(result["ok"], result)
        retry_job = self.api._jobs[result["data"]["id"]]
        downloaded = self.finish(retry_job)
        self.assertEqual(downloaded["status"], "completed")
        self.assertEqual(len(downloaded["images"]), 2)
        self.assertIn("retries", downloaded["local_dir"])
        self.assertEqual(len(self.client.commands), 1)

    def test_upload_failure_does_not_execute_or_download(self):
        self.client.sftp.put = lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError("upload denied"))
        report = self.finish(self.run_script())
        self.assertEqual(report["status"], "failed")
        self.assertFalse(self.client.commands)
        self.assertFalse(self.api.retry_report(report["id"])["ok"])

    def test_per_run_result_dirs_do_not_mix_old_results(self):
        first = self.finish(self.run_script())
        second = self.finish(self.run_script())
        self.assertNotEqual(first["remote_dir"], second["remote_dir"])
        self.assertNotEqual(first["local_dir"], second["local_dir"])
        self.assertEqual(len(second["images"]), 2)

    def test_script_upload_and_results_share_script_root_not_navigation_root(self):
        self.settings.update(remote_scripts="/home/langyi/nav_test_tools", remote_output="/different/navigation/bags")
        report = self.finish(self.run_script())
        deployment = f"/home/langyi/nav_test_tools/navdesk_runs/{report['id']}"
        self.assertIn(deployment + "/goal_accuracy_test.py", self.client.sftp.entries)
        self.assertEqual(report["remote_dir"], deployment + "/results")
        self.assertEqual(Path(report["local_dir"]), Path(self.settings["local_results"]) / report["id"] / "results")
        self.assertFalse(any(name.startswith("/different/navigation/bags") for name in self.client.sftp.entries))
        self.assertEqual(self.api._settings.value["remote_output"], "/different/navigation/bags")

    def test_custom_script_root_with_spaces_is_quoted_and_results_are_collected(self):
        self.settings["remote_scripts"] = "/tmp/test scripts"
        report = self.finish(self.run_script())
        self.assertTrue(report["remote_dir"].startswith("/tmp/test scripts/navdesk_runs/"))
        self.assertEqual(report["status"], "completed")
        self.assertEqual(len(report["images"]), 2)

    def test_retry_uses_recorded_result_path_after_script_root_changes(self):
        report = self.finish(self.run_script())
        original_dir = report["remote_dir"]
        self.api._settings.save(dict(self.settings, remote_scripts="/new/script/root"))
        result = self.api.retry_report(report["id"])
        self.assertTrue(result["ok"], result)
        retried = self.finish(self.api._jobs[result["data"]["id"]])
        self.assertEqual(retried["remote_dir"], original_dir)
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(len(self.client.commands), 1)

    def test_cancel_preparation_while_transfer_slot_is_busy(self):
        self.api._transfer_lock.acquire()
        try:
            job = self.run_script()
            self.api.stop_job(job["id"])
            report = self.finish(job)
            self.assertEqual(report["status"], "cancelled")
            self.assertFalse(self.client.commands)
        finally:
            self.api._transfer_lock.release()

    def test_retry_requires_original_machine(self):
        report = self.finish(self.run_script())
        self.api._connection["host"] = "other-robot"
        result = self.api.retry_report(report["id"])
        self.assertFalse(result["ok"])
        self.assertIn("同一主机", result["error"])

    def test_report_identity_uses_connection_not_edited_settings(self):
        self.settings.update(host="edited-robot", port=2222, username="edited-user")
        report = self.finish(self.run_script())
        self.assertEqual((report["host"], report["port"], report["username"]), ("test", 22, "test"))
        response = self.api.retry_report(report["id"])
        self.assertTrue(response["ok"], response)
        self.finish(self.api._jobs[response["data"]["id"]])

    def test_retry_rejects_other_connected_port_even_when_settings_match(self):
        report = self.finish(self.run_script())
        self.api._connection["port"] = 2222
        response = self.api.retry_report(report["id"])
        self.assertFalse(response["ok"])
        self.assertIn("同一主机", response["error"])


class ReportSafetyTests(unittest.TestCase):
    def test_image_paths_cannot_escape_report_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_dir = root / "run"
            report_dir.mkdir()
            (root / "outside.png").write_bytes(png_bytes())
            store = ReportStore(root / "config")
            store.create({"id": "test", "name": "Test", "local_dir": str(report_dir), "images": ["../outside.png"]})
            with self.assertRaises(ValueError):
                store.image_path("test", 0)
            with self.assertRaises(ValueError):
                store.image_path("test", -1)

    def test_corrupt_history_is_not_overwritten_on_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reports.json"
            path.write_text("{broken", encoding="utf-8")
            store = ReportStore(directory)
            self.assertTrue(store.warning)
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken")


if __name__ == "__main__":
    unittest.main()
