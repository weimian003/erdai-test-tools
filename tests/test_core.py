import copy
import io
import json
import posixpath
import shlex
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import paramiko
from PIL import Image, ImageDraw

from navdesk import APP_NAME, VERSION
from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS, Settings, preset_command, recorder_command, remote_path, shell_command
from navdesk.screen import ScreenRecorder, output_dimensions
from navdesk.ssh import Cancelled, UntrustedHost, VerifyHost, connect_client, download, fingerprint, safe_local_name, upload


class FakeSFTP:
    def __init__(self):
        self.entries = {"/": (stat.S_IFDIR | 0o755, b"")}

    def lstat(self, path):
        if path not in self.entries:
            raise FileNotFoundError(2, "missing", path)
        mode, content = self.entries[path]
        return SimpleNamespace(st_mode=mode, st_size=len(content), st_mtime=0)

    def listdir_attr(self, path):
        prefix = path.rstrip("/") + "/"
        result = []
        for name in self.entries:
            relative = name[len(prefix):] if name.startswith(prefix) else ""
            if relative and "/" not in relative:
                value = self.lstat(name)
                value.filename = relative
                result.append(value)
        return result

    def mkdir(self, path):
        if path in self.entries:
            raise FileExistsError(path)
        self.entries[path] = (stat.S_IFDIR | 0o755, b"")

    def get(self, remote, local, callback=None, **kwargs):
        content = self.entries[remote][1]
        with Path(local).open("wb") as stream:
            stream.write(content)
        if callback:
            callback(len(content), len(content))

    def put(self, local, remote, callback=None, **kwargs):
        content = Path(local).read_bytes()
        self.entries[remote] = (stat.S_IFREG | 0o644, content)
        if callback:
            callback(len(content), len(content))

    def chmod(self, path, mode):
        previous, content = self.entries[path]
        self.entries[path] = ((previous & stat.S_IFMT(previous)) | mode, content)

    def rename(self, old, new):
        if new in self.entries:
            raise FileExistsError(new)
        self.entries[new] = self.entries.pop(old)

    def remove(self, path):
        del self.entries[path]


def remote_payload(command):
    args = shlex.split(command)
    return shlex.split(args[-1])[-1] if args[:3] == ["exec", "bash", "-lic"] else args[-1]


class ConfigTests(unittest.TestCase):
    def test_command_prelude_defaults_and_legacy_upgrade(self):
        expected = DEFAULTS["environment"]
        legacy = "source /opt/ros/jazzy/setup.bash\nsource /opt/topo_graph_ws/install/setup.bash"
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(directory)
            self.assertEqual(config.value["environment"], expected)
            config.save({"environment": legacy, "label": "saved_label", "fps": 60})
            original = config.path.read_bytes()
            upgraded = Settings(directory)
            self.assertEqual(upgraded.value["environment"], expected)
            self.assertEqual(upgraded.value["label"], "saved_label")
            self.assertEqual(upgraded.value["fps"], 60)
            self.assertEqual(config.path.read_bytes(), original)
            self.assertEqual(remote_payload(shell_command("ros2 topic list", upgraded.value)),
                             "set -e\n" + expected + "\nexport ROS_DOMAIN_ID=10\nros2 topic list")
            upgraded.save({"label": "next_label"})
            self.assertEqual(Settings(directory).value["environment"], expected)

    def test_default_domain_is_ten_and_saved_domain_choices_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(directory)
            self.assertEqual(config.value["domain_id"], "10")
            command = remote_payload(shell_command("ros2 topic list", config.value))
            self.assertIn("\nexport ROS_DOMAIN_ID=10\n", command)
            self.assertNotIn("ROS_DOMAIN_ID", shlex.split(shell_command("df -h", config.value, False))[2])
            for domain in ("", "0", "7", "10"):
                with self.subTest(domain=domain):
                    config.save({"domain_id": domain})
                    self.assertEqual(Settings(directory).value["domain_id"], domain)

    def test_custom_preludes_are_not_replaced(self):
        for environment in ("", "source /custom/install/setup.bash",
                            "source /opt/ros/jazzy/setup.bash\nsource /opt/topo_graph_ws/install/setup.bash\nexport CUSTOM=1"):
            with self.subTest(environment=environment), tempfile.TemporaryDirectory() as directory:
                config = Settings(directory)
                config.save({"environment": environment})
                self.assertEqual(Settings(directory).value["environment"], environment)

    def test_screen_defaults_match_recommended_profile(self):
        expected = {"screen_resolution": "1080p", "fps": 30, "screen_encoder": "auto", "screen_quality": "balanced"}
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(directory)
            self.assertEqual({key: config.value[key] for key in expected}, expected)
            config.save({"host": "test"})
            saved = Settings(directory)
            self.assertEqual({key: saved.value[key] for key in expected}, expected)

    def test_credentials_never_persist(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(directory)
            config.save({"host": "test", "password": "SECRET", "passphrase": "SECRET"})
            raw = config.path.read_text(encoding="utf-8")
            self.assertNotIn("SECRET", raw)
            self.assertEqual(Settings(directory).value["host"], "test")

    def test_invalid_settings_and_corrupt_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(directory)
            for value in ({"port": 0}, {"fps": 61}, {"screen_resolution": "bad"}, {"screen_encoder": "bad"}, {"screen_quality": "bad"}, {"screen_audio": "true"}, {"domain_id": "233"}, {"domain_id": "a"}, {"obfuscated": "true"}, {"presets": [{}]}):
                with self.subTest(value=value), self.assertRaises((ValueError, TypeError)):
                    config.save(value)
            config.path.write_text("{broken", encoding="utf-8")
            other = Settings(directory)
            self.assertTrue(other.warning)
            self.assertEqual(config.path.read_text(encoding="utf-8"), "{broken")

    def test_recorder_matches_requested_command(self):
        command = shlex.split(recorder_command(DEFAULTS))
        self.assertEqual(command, ["ros2", "run", "nav2_test_recorder", "record_nav2_test.sh", "--label", "a2_nav", "--output-dir", "/home/langyi/nmpcc_test_runs", "--obfuscated-topics", "--record-cloud", "true"])
        settings = dict(DEFAULTS, obfuscated=False, record_cloud=False, remote_output="/tmp/robot's data")
        args = shlex.split(recorder_command(settings))
        self.assertNotIn("--obfuscated-topics", args)
        self.assertEqual(args[-1], "false")
        self.assertIn("/tmp/robot's data", args)

    def test_shell_quoting_and_environment(self):
        settings = dict(DEFAULTS, domain_id="7")
        command = "printf '%s' \"it's quoted\""
        argv = shlex.split(shell_command(command, settings))
        self.assertEqual(argv[:3], ["exec", "bash", "-lic"])
        self.assertTrue(argv[3].startswith("set +m\nexec bash -c "))
        self.assertIn("export ROS_DOMAIN_ID=7", remote_payload(shell_command(command, settings)))
        self.assertTrue(remote_payload(shell_command(command, settings)).endswith(command))
        plain = shlex.split(shell_command(command, settings, False))[2]
        self.assertNotIn("source /", plain)
        self.assertNotIn("ROS_DOMAIN_ID", plain)

    def test_no_injected_path_or_label(self):
        for path in ("relative", "/tmp\nrm -rf /", "/tmp\x00", "/tmp\r"):
            with self.assertRaises(ValueError):
                remote_path(path)
        with self.assertRaises(ValueError):
            recorder_command(dict(DEFAULTS, label="a; touch /tmp/side_effect"))
        settings = dict(DEFAULTS, remote_scripts="/tmp/foo; touch bar")
        command = preset_command(DEFAULTS["presets"][3], settings)
        args = shlex.split(command)
        self.assertEqual(args[2], "/tmp/foo; touch bar/navigation/goal_accuracy_test.py")


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.sftp = FakeSFTP()
        self.sftp.entries.update({"/runs": (stat.S_IFDIR | 0o755, b""), "/runs/result.json": (stat.S_IFREG | 0o644, b'{"ok":true}'), "/runs/empty": (stat.S_IFDIR | 0o755, b"")})
        self.cancel = threading.Event()
        self.progress = []

    def callback(self, done, total, path):
        self.progress.append((done, total, path))

    def test_recursive_download_preserves_bytes_and_empty_dirs(self):
        download(self.sftp, "/runs", self.root, self.cancel, self.callback)
        self.assertEqual((self.root / "runs/result.json").read_bytes(), b'{"ok":true}')
        self.assertTrue((self.root / "runs/empty").is_dir())
        self.assertEqual(self.progress[-1][:2], (11, 11))

    def test_download_refuses_overwrite_before_writing(self):
        (self.root / "runs").mkdir()
        (self.root / "runs/result.json").write_bytes(b"original")
        with self.assertRaises(ValueError):
            download(self.sftp, "/runs", self.root, self.cancel, self.callback)
        self.assertEqual((self.root / "runs/result.json").read_bytes(), b"original")

    def test_untrusted_names_and_symlinks(self):
        for name in ("..", "../escape", "C:escape", "bad\\path", "CON.json", "LPT1", "a.", "a ", "a\n"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                safe_local_name(name)
        self.sftp.entries["/runs/link"] = (stat.S_IFLNK | 0o777, b"/etc/passwd")
        with self.assertRaises(ValueError):
            download(self.sftp, "/runs", self.root, self.cancel, self.callback)
        self.assertFalse((self.root / "runs").exists())

    def test_case_collision(self):
        self.sftp.entries["/runs/RESULT.json"] = (stat.S_IFREG | 0o644, b"duplicate")
        with self.assertRaisesRegex(ValueError, "大小写"):
            download(self.sftp, "/runs", self.root, self.cancel, self.callback)

    def test_cancel_cleans_partial_download(self):
        def cancel_callback(*args):
            self.cancel.set()
        with self.assertRaises(Cancelled):
            download(self.sftp, "/runs", self.root, self.cancel, cancel_callback)
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertFalse((self.root / "runs/result.json").exists())

    def test_upload_roundtrip_and_no_overwrite(self):
        directory = self.root / "upload"
        directory.mkdir()
        (directory / "test.sh").write_bytes(b"#!/bin/bash\necho ok\n")
        (directory / "empty").mkdir()
        upload(self.sftp, [directory], "/deployment", self.cancel, self.callback)
        self.assertEqual(self.sftp.entries["/deployment/upload/test.sh"][1], b"#!/bin/bash\necho ok\n")
        self.assertTrue(self.sftp.lstat("/deployment/upload/test.sh").st_mode & 0o111)
        with self.assertRaisesRegex(ValueError, "已存在"):
            upload(self.sftp, [directory], "/deployment", self.cancel, self.callback)

    def test_cancel_cleans_partial_upload(self):
        source = self.root / "data.txt"
        source.write_bytes(b"test")
        def cancelling(*args):
            self.cancel.set()
        with self.assertRaises(Cancelled):
            upload(self.sftp, [source], "/deployment", self.cancel, cancelling)
        self.assertFalse(any(".part" in name for name in self.sftp.entries))


class LoopbackServer(paramiko.ServerInterface):
    def __init__(self):
        self.command = None
        self.command_ready = threading.Event()
        self.pty = False

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("test", "test-only") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, channel_id):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *args):
        self.pty = True
        return True

    def check_channel_exec_request(self, channel, command):
        self.command = command.decode()
        self.command_ready.set()
        return True


class SSHTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = paramiko.RSAKey.generate(2048)

    def start_server(self, interruptible=False):
        server = LoopbackServer()
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        port = listener.getsockname()[1]
        self.addCleanup(listener.close)
        transport_holder = []
        def serve():
            transport = None
            try:
                connection, _ = listener.accept()
                transport = paramiko.Transport(connection)
                transport_holder.append(transport)
                transport.add_server_key(self.key)
                transport.start_server(server=server)
                channel = transport.accept(10)
                if not channel:
                    return
                server.command_ready.wait(10)
                channel.sendall("导航录制已启动\n".encode())
                if interruptible:
                    channel.settimeout(10)
                    while b"\x03" not in channel.recv(64):
                        pass
                    channel.sendall("数据已保存\n".encode())
                    channel.send_exit_status(130)
                else:
                    channel.send_exit_status(0)
                channel.close()
                time.sleep(.3)
            except (EOFError, OSError, paramiko.SSHException):
                pass
            finally:
                if transport:
                    transport.close()
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        def cleanup():
            for transport in transport_holder:
                transport.close()
            thread.join(2)
        self.addCleanup(cleanup)
        return port, server

    def settings(self, port):
        return dict(DEFAULTS, host="127.0.0.1", port=port, username="test", auth="password", environment="", sync_screen=False)

    def test_missing_host_requires_explicit_trust(self):
        with tempfile.TemporaryDirectory() as directory:
            port, _ = self.start_server()
            with self.assertRaises(UntrustedHost):
                connect_client(self.settings(port), "test-only", Path(directory) / "known_hosts")
            self.assertFalse((Path(directory) / "known_hosts").exists())

    def test_approved_fingerprint_is_persisted_after_auth(self):
        with tempfile.TemporaryDirectory() as directory:
            port, _ = self.start_server()
            known = Path(directory) / "known_hosts"
            client = connect_client(self.settings(port), "test-only", known, fingerprint(self.key))
            self.addCleanup(client.close)
            self.assertIn(f"[127.0.0.1]:{port}", known.read_text())

    def test_changed_fingerprint_refused(self):
        policy = VerifyHost("SHA256:wrong")
        with self.assertRaisesRegex(paramiko.SSHException, "发生变化"):
            policy.missing_host_key(paramiko.SSHClient(), "test", self.key)

    def test_bad_auth_does_not_save_host(self):
        with tempfile.TemporaryDirectory() as directory:
            port, _ = self.start_server()
            known = Path(directory) / "known_hosts"
            with self.assertRaises(paramiko.AuthenticationException):
                connect_client(self.settings(port), "wrong", known, fingerprint(self.key))
            self.assertFalse(known.exists())

    def test_actual_ssh_pty_command_and_ctrl_c(self):
        with tempfile.TemporaryDirectory() as directory:
            port, server = self.start_server(interruptible=True)
            api = DesktopApi(directory)
            settings = self.settings(port)
            api._client = connect_client(settings, "test-only", Path(directory) / "known_hosts", fingerprint(self.key))
            self.addCleanup(api._client.close)
            response = api.run_command("echo test", False, settings)
            self.assertTrue(response["ok"], response)
            job_id = response["data"]["id"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and api._jobs[job_id]["status"] == "queued":
                time.sleep(.05)
            self.assertTrue(server.pty)
            self.assertEqual(shlex.split(server.command)[2], "set -e\necho test")
            api.stop_job(job_id)
            api._jobs[job_id]["thread"].join(5)
            self.assertEqual(api._jobs[job_id]["status"], "stopped")
            self.assertEqual(api._jobs[job_id]["exit_code"], 130)
            self.assertIn("数据已保存", "".join(event["text"] for event in api._events))


class ScreenTests(unittest.TestCase):
    def test_resolution_limits_preserve_aspect_ratio_and_never_upscale(self):
        self.assertEqual(output_dimensions((3840, 2160), "original"), (3840, 2160))
        self.assertEqual(output_dimensions((3840, 2160), "1080p"), (1920, 1080))
        self.assertEqual(output_dimensions((3840, 2160), "720p"), (1280, 720))
        self.assertEqual(output_dimensions((3840, 1080), "1080p"), (1920, 540))
        self.assertEqual(output_dimensions((1280, 720), "1080p"), (1280, 720))
        with self.assertRaises(ValueError):
            output_dimensions((3840, 2160), "bad")


class ApiTests(unittest.TestCase):
    def test_renamed_app_reuses_saved_settings_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            first = DesktopApi(directory)
            self.assertTrue(first.save_settings({"host": "192.0.2.10", "label": "existing_run"})["ok"])
            first._reports.create({"id": "existing-report", "name": "Existing report", "local_dir": directory,
                                   "status": "completed", "images": []})
            reopened = DesktopApi(directory)
            response = reopened.bootstrap()
            self.assertTrue(response["ok"])
            self.assertEqual(response["data"]["about"]["name"], "ROS测试工具")
            self.assertEqual(response["data"]["about"]["version"], VERSION)
            self.assertEqual(response["data"]["config_dir"], str(Path(directory)))
            self.assertEqual(response["data"]["settings"]["label"], "existing_run")
            self.assertEqual(response["data"]["settings"]["host"], "192.0.2.10")
            self.assertEqual(reopened._reports.get("existing-report")["name"], "Existing report")
            self.assertEqual(reopened._events[0]["text"], APP_NAME + "已就绪")

    def test_script_commands_respect_explicit_domain_and_environment_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            with patch.object(api, "_require_client"), patch.object(api, "_start_remote", return_value={}) as start:
                for script_id in ("navigation", "cruise_goal", "cruise_path"):
                    for domain, use_environment in (("10", True), ("0", True), ("", True), ("10", False)):
                        with self.subTest(script_id=script_id, domain=domain, use_environment=use_environment):
                            settings = dict(DEFAULTS, domain_id=domain, local_results=directory)
                            api._run_script(script_id, settings, use_environment)
                            arguments = shlex.split(start.call_args.args[0])
                            if script_id != "navigation" and domain and use_environment:
                                self.assertEqual(arguments[arguments.index("--domain-id") + 1], domain)
                            else:
                                self.assertNotIn("--domain-id", arguments)
                            self.assertEqual(start.call_args.args[4], use_environment)

    def test_minimize_does_not_stop_recording_or_remote_tasks(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            api._window = Mock()
            job = api._new_job("recorder", "recorder")
            job["status"] = "running"
            with patch.object(api._screen, "stop") as stop:
                self.assertTrue(api.minimize_window()["ok"])
            api._window.minimize.assert_called_once()
            self.assertEqual(job["status"], "running")
            stop.assert_not_called()

    def test_download_blocks_live_recorder_data(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            job = api._new_job("live recorder", "recorder")
            job.update(status="running", remote_output=DEFAULTS["remote_output"])
            for source in (DEFAULTS["remote_output"], DEFAULTS["remote_output"] + "/active", "/home/langyi", "/",
                           "/home/./langyi/nmpcc_test_runs", "/tmp/../home/langyi/nmpcc_test_runs",
                           "//home/langyi/nmpcc_test_runs"):
                response = api.download_path(source, directory)
                self.assertFalse(response["ok"])
                self.assertIn("先停止", response["error"])

    def test_download_uses_recording_output_snapshot_after_settings_change(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            settings = dict(DEFAULTS, recording_mode="custom", recording_command="echo fixture",
                            remote_output="/recordings/live", sync_screen=False)
            with patch.object(api, "_require_client", return_value=object()), patch("navdesk.api.threading.Thread"):
                result = api.start_recording(settings)
            self.assertTrue(result["ok"], result)
            job = api._jobs[result["data"]["id"]]
            self.assertEqual(job["remote_output"], settings["remote_output"])
            self.assertTrue(api.save_settings({"remote_output": "/recordings/next"})["ok"])
            with patch.object(api, "_start_transfer", return_value={}) as start:
                for status in ("queued", "running", "stopping"):
                    job["status"] = status
                    for source in ("/recordings/live", "/recordings/live/bag", "/recordings"):
                        with self.subTest(status=status, source=source):
                            response = api.download_path(source, directory)
                            self.assertFalse(response["ok"], response)
                            self.assertIn("先停止", response["error"])
                start.assert_not_called()
                for source in ("/recordings/next", "/recordings/live-old"):
                    self.assertTrue(api.download_path(source, directory)["ok"])
                job["status"] = "stopped"
                self.assertTrue(api.download_path("/recordings/live", directory)["ok"])
                self.assertEqual(start.call_count, 3)

    def test_download_blocks_all_paths_when_recording_output_is_root(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            job = api._new_job("live recorder", "recorder")
            job.update(status="running", remote_output="/")
            with patch.object(api, "_start_transfer", return_value={}) as start:
                for source in ("/", "/tmp", "/home/langyi"):
                    with self.subTest(source=source):
                        response = api.download_path(source, directory)
                        self.assertFalse(response["ok"], response)
                        self.assertIn("先停止", response["error"])
                start.assert_not_called()

    def test_refuse_operations_when_disconnected(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            self.assertFalse(api.run_command("echo hello", False, DEFAULTS)["ok"])
            self.assertFalse(api.start_recording(DEFAULTS)["ok"])
            self.assertFalse(api.list_remote("/tmp")["ok"])
            self.assertFalse(api.connect(DEFAULTS, "", "SHA256:unconfirmed")["ok"])

    def test_sync_rolls_back_screen_on_remote_start_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            with patch.object(api, "_require_client", return_value=object()), patch.object(api._screen, "start") as start, patch.object(api._screen, "stop") as stop, patch.object(api, "_start_remote", side_effect=RuntimeError("remote failed")):
                response = api.start_recording(DEFAULTS)
            self.assertFalse(response["ok"])
            start.assert_called_once()
            stop.assert_called_once_with(wait=True)

    def test_local_log_is_text_and_ansi_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory)
            api._log("test", "\x1b[31merror\x1b[0m\r")
            self.assertEqual(api._events[-1]["text"], "error")
            response = api.poll(1)
            self.assertTrue(response["ok"])
            self.assertEqual(response["data"]["events"][-1]["text"], "error")
            self.assertIn("error", api._log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
