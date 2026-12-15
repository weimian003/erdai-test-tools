import copy
import json
import posixpath
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import paramiko

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS, Settings
from navdesk.ssh import Cancelled, delete_remote_plan, remote_delete_plan
from test_reports import ContextSFTP, ScriptClient


class DeleteSFTP(ContextSFTP):
    def __init__(self):
        super().__init__()
        self.aliases = {}
        self.removed = []
        self.entries.update({"/data": (stat.S_IFDIR | 0o755, b""), "/data/run": (stat.S_IFDIR | 0o755, b""),
                             "/data/run/a.txt": (stat.S_IFREG | 0o644, b"first"),
                             "/data/run/b.txt": (stat.S_IFREG | 0o644, b"second"),
                             "/data/run/empty": (stat.S_IFDIR | 0o755, b"")})

    def normalize(self, path):
        return "/home/test" if path == "." else self.aliases.get(path, posixpath.normpath(path))

    def remove(self, path):
        if stat.S_ISDIR(self.lstat(path).st_mode):
            raise IsADirectoryError(path)
        super().remove(path)
        self.removed.append(path)

    def rmdir(self, path):
        if self.listdir_attr(path):
            raise OSError("directory not empty")
        del self.entries[path]
        self.removed.append(path)


class RemoteDeleteTests(unittest.TestCase):
    def setUp(self):
        self.sftp = DeleteSFTP()
        self.cancel = threading.Event()
        self.progress = []

    def delete(self, path="/data/run", progress=None):
        plan = remote_delete_plan(self.sftp, path, self.cancel)
        return delete_remote_plan(self.sftp, plan, self.cancel, progress or (lambda *args: self.progress.append(args)))

    def test_file_deletion_preserves_siblings(self):
        self.delete("/data/run/a.txt")
        self.assertNotIn("/data/run/a.txt", self.sftp.entries)
        self.assertIn("/data/run/b.txt", self.sftp.entries)
        self.assertEqual(self.progress[-1][:2], (1, 1))

    def test_recursive_deletion_preserves_unrelated_paths_and_empty_dirs_work(self):
        plan = remote_delete_plan(self.sftp, "/data/run", self.cancel)
        self.assertEqual((plan["files"], plan["directories"]), (2, 2))
        self.delete()
        self.assertEqual(self.sftp.removed[-1], "/data/run")
        self.assertIn("/data", self.sftp.entries)
        self.assertEqual(self.progress[-1][:2], (4, 4))

    def test_links_are_unlinked_not_followed(self):
        self.sftp.entries["/outside"] = (stat.S_IFREG | 0o644, b"keep")
        self.sftp.entries["/data/run/link"] = (stat.S_IFLNK | 0o777, b"/outside")
        self.delete()
        self.assertEqual(self.sftp.entries["/outside"][1], b"keep")
        self.assertNotIn("/data/run/link", self.sftp.entries)

    def test_refuse_root_relative_control_and_ambiguous_paths(self):
        for path in ("/", "relative", "//data", "/data/../data/run", "/data/run\n", "/data/run\x00"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                remote_delete_plan(self.sftp, path, self.cancel)
        self.assertFalse(self.sftp.removed)

    def test_ancestor_link_is_rejected(self):
        self.sftp.aliases["/data"] = "/outside"
        with self.assertRaisesRegex(ValueError, "符号链接"):
            self.delete()
        self.assertFalse(self.sftp.removed)

    def test_bad_child_or_special_file_aborts_before_any_deletion(self):
        for name, mode in (("..", stat.S_IFREG), ("socket", stat.S_IFSOCK)):
            with self.subTest(name=name):
                self.sftp.entries["/data/run/" + name] = (mode | 0o644, b"")
                with self.assertRaises(ValueError):
                    self.delete()
                del self.sftp.entries["/data/run/" + name]
                self.assertFalse(self.sftp.removed)

    def test_changed_file_or_new_child_requires_new_confirmation(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                plan = remote_delete_plan(self.sftp, "/data/run", self.cancel)
                self.sftp.entries["/data/run/a.txt" if changed else "/data/run/new.txt"] = (stat.S_IFREG | 0o644, b"changed content")
                with self.assertRaisesRegex(ValueError, "确认后发生变化"):
                    delete_remote_plan(self.sftp, plan, self.cancel, lambda *args: None)
                self.assertFalse(self.sftp.removed)

    def test_cancel_before_mutation_preserves_all_files(self):
        self.cancel.set()
        with self.assertRaises(Cancelled):
            self.delete()
        self.assertFalse(self.sftp.removed)

    def test_cancel_midway_does_not_delete_remaining_items(self):
        def stop(*args):
            self.cancel.set()
        with self.assertRaises(Cancelled):
            self.delete(progress=stop)
        self.assertEqual(self.sftp.removed, ["/data/run/a.txt"])
        self.assertIn("/data/run/b.txt", self.sftp.entries)

    def test_new_unconfirmed_file_is_not_deleted_during_execution(self):
        def add(*args):
            self.sftp.entries["/data/run/new.txt"] = (stat.S_IFREG | 0o644, b"keep")
        with self.assertRaisesRegex(OSError, "not empty"):
            self.delete(progress=add)
        self.assertIn("/data/run/new.txt", self.sftp.entries)

    def test_limits_abort_before_mutation(self):
        self.sftp.entries.update({f"/data/run/file_{index}": (stat.S_IFREG | 0o644, b"") for index in range(10000)})
        with self.assertRaisesRegex(ValueError, "10000"):
            self.delete()
        self.assertFalse(self.sftp.removed)


class DeleteApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = DesktopApi(self.temp.name)
        self.client = ScriptClient()
        self.client.sftp = DeleteSFTP()
        self.api._client = self.client

    def prepare(self, path="/data/run"):
        result = self.api.prepare_remote_delete(path)
        self.assertTrue(result["ok"], result)
        return result["data"]

    def finish(self, token):
        response = self.api.delete_remote(token)
        self.assertTrue(response["ok"], response)
        job = self.api._jobs[response["data"]["id"]]
        job["thread"].join(5)
        self.assertFalse(job["thread"].is_alive())
        return job

    def test_preview_is_read_only_and_commit_has_files_page_progress(self):
        plan = self.prepare()
        self.assertFalse(self.client.sftp.removed)
        job = self.finish(plan["token"])
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["operation"], "delete")
        self.assertEqual(job["progress_unit"], "items")
        self.assertEqual((job["done"], job["total"]), (4, 4))
        self.assertEqual(self.api._events[-1]["view"], "files")

    def test_commit_requires_unexpired_single_use_confirmation(self):
        for token in ("", [], None, "/data/run"):
            self.assertFalse(self.api.delete_remote(token)["ok"])
        plan = self.prepare()
        self.api._pending_delete["expires"] = 0
        self.assertFalse(self.api.delete_remote(plan["token"])["ok"])
        plan = self.prepare()
        self.finish(plan["token"])
        self.assertFalse(self.api.delete_remote(plan["token"])["ok"])

    def test_reconnection_invalidates_confirmation(self):
        plan = self.prepare()
        self.api._client = ScriptClient()
        self.assertFalse(self.api.delete_remote(plan["token"])["ok"])
        self.assertFalse(self.client.sftp.removed)

    def test_critical_roots_and_user_home_are_protected(self):
        for path in ("/boot", "/media", "/mnt", "/srv"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "系统目录"):
                self.api._check_delete_allowed(path)
        for path in ("/", "/etc", "/home", "/home/test", DEFAULTS["remote_scripts"], DEFAULTS["remote_output"], "/tmp/.."):
            with self.subTest(path=path):
                self.assertFalse(self.api.prepare_remote_delete(path)["ok"])
        self.assertFalse(self.client.sftp.removed)

    def test_task_paths_and_ancestors_are_protected_after_settings_change(self):
        job = self.api._new_job("recorder", "recorder")
        job.update(remote_output="/data/run", remote_paths=["/data/helper"], status="stopping")
        self.api._settings.save({"remote_output": "/new/recording/root"})
        for path in ("/data/run", "/data/run/a.txt", "/data", "/data/helper/script.py"):
            self.assertFalse(self.api.prepare_remote_delete(path)["ok"])
        job.update(status="stopped")
        job = self.api._new_job("script", "script")
        job.update(remote_paths=["/data/run"], status="collecting")
        self.assertFalse(self.api.prepare_remote_delete("/data/run/a.txt")["ok"])

    def test_task_started_after_confirmation_blocks_commit(self):
        plan = self.prepare()
        self.api._new_job("script", "script").update(remote_paths=["/data/run"], status="running")
        self.assertFalse(self.api.delete_remote(plan["token"])["ok"])
        self.assertFalse(self.client.sftp.removed)

    def test_real_task_paths_behind_aliases_are_protected(self):
        self.api._new_job("recorder", "recorder").update(remote_output="/alias/live", status="running")
        self.client.sftp.aliases["/alias/live"] = "/data/run"
        result = self.api.prepare_remote_delete("/data/run/a.txt")
        self.assertFalse(result["ok"])
        self.assertIn("相关任务", result["error"])

    def test_active_transfer_blocks_preview(self):
        self.api._new_job("upload", "transfer")
        self.assertFalse(self.api.prepare_remote_delete("/data/run")["ok"])

    def test_active_delete_blocks_new_scripts_recorders_and_commands(self):
        self.api._new_job("delete", "transfer").update(operation="delete")
        with patch.object(self.api._screen, "start") as screen:
            self.assertFalse(self.api.start_recording(DEFAULTS)["ok"])
            self.assertFalse(self.api.run_script("navigation", DEFAULTS)["ok"])
            self.assertFalse(self.api.run_command("echo test", False, DEFAULTS)["ok"])
        screen.assert_not_called()
        self.assertFalse(self.api._reports.snapshot())

    def test_changed_target_fails_without_partial_deletion(self):
        plan = self.prepare()
        self.client.sftp.entries["/data/run/new.txt"] = (stat.S_IFREG | 0o644, b"new")
        job = self.finish(plan["token"])
        self.assertEqual(job["status"], "failed")
        self.assertFalse(self.client.sftp.removed)

    def test_partial_failure_reports_irreversible_deleted_items(self):
        plan = self.prepare()
        remove = self.client.sftp.remove
        def fail_second(path):
            if path.endswith("b.txt"):
                raise PermissionError("denied")
            remove(path)
        self.client.sftp.remove = fail_second
        job = self.finish(plan["token"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["done"], 1)
        self.assertIn("部分内容可能已删除", self.api._events[-1]["text"])
        self.assertIn("/data/run/b.txt", self.client.sftp.entries)

    def test_cancellation_log_does_not_claim_deleted_files_are_preserved(self):
        plan = self.prepare()
        remove = self.client.sftp.remove
        def cancel_after_first(path):
            remove(path)
            self.api.stop_job(next(job["id"] for job in self.api._active_jobs() if job.get("operation") == "delete"))
        self.client.sftp.remove = cancel_after_first
        job = self.finish(plan["token"])
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("无法恢复", self.api._events[-1]["text"])
        self.assertNotIn("临时文件已清理", self.api._events[-1]["text"])


class PresetMigrationTests(unittest.TestCase):
    def test_only_old_bundled_query_commands_are_simplified(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(directory)
            presets = copy.deepcopy(DEFAULTS["presets"])
            presets[0]["command"] = "ros2 topic list --no-daemon --spin-time 5"
            presets[1]["command"] = "ros2 node list --no-daemon --spin-time 5"
            presets.append({"id": "custom", "name": "Custom", "command": "ros2 topic list --no-daemon --spin-time 8", "environment": True})
            settings.save({"presets": presets})
            original = Path(settings.path).read_bytes()
            loaded = Settings(directory)
            self.assertEqual([item["command"] for item in loaded.value["presets"][:2]], ["ros2 topic list", "ros2 node list"])
            self.assertEqual(loaded.value["presets"][-1]["command"], presets[-1]["command"])
            self.assertEqual(Path(settings.path).read_bytes(), original)
            presets[0]["command"] = "ros2 topic list -t"
            settings.save({"presets": presets})
            self.assertEqual(Settings(directory).value["presets"][0]["command"], "ros2 topic list -t")


class LoopbackSFTPDeleteTests(unittest.TestCase):
    def test_actual_sftp_preview_file_and_recursive_directory_deletion(self):
        fixture = subprocess.Popen([sys.executable, "-B", str(Path(__file__).with_name("terminal_ssh_fixture.py"))],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def close_fixture():
            fixture.terminate()
            fixture.wait(timeout=5)
            fixture.stdout.close()
            fixture.stderr.close()
        self.addCleanup(close_fixture)
        endpoint = []
        ready = threading.Event()
        def read_endpoint():
            endpoint.append(fixture.stdout.readline())
            ready.set()
        threading.Thread(target=read_endpoint, daemon=True).start()
        self.assertTrue(ready.wait(10), "Loopback SFTP fixture started")
        port = json.loads(endpoint[0])["port"]
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect("127.0.0.1", port=port, username="test", password="test-only", look_for_keys=False, allow_agent=False)
        self.addCleanup(client.close)
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            api._client = client
            for path in ("/data/navdesk_delete_fixture/result.txt", "/data/navdesk_delete_fixture"):
                preview = api.prepare_remote_delete(path)
                self.assertTrue(preview["ok"], preview)
                started = api.delete_remote(preview["data"]["token"])
                self.assertTrue(started["ok"], started)
                job = api._jobs[started["data"]["id"]]
                job["thread"].join(10)
                self.assertFalse(job["thread"].is_alive())
                self.assertEqual(job["status"], "completed", job)
                with client.open_sftp() as sftp:
                    with self.assertRaises(FileNotFoundError):
                        sftp.lstat(path)
                    self.assertTrue(stat.S_ISDIR(sftp.lstat("/data").st_mode))
