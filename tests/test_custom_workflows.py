import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from navdesk.api import DesktopApi, log_scope
from navdesk.config import DEFAULTS, Settings, checked_recorder_command, expand_command, recorder_command
from navdesk.scripts import ScriptStore
import test_reports as fixtures


class ScriptStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.bundle = self.root / "bundle"
        self.builtin = self.bundle / "scripts/navigation/goal_accuracy_test.py"
        self.builtin.parent.mkdir(parents=True)
        self.builtin.write_bytes(b"# original built-in\n")
        self.source = self.root / "custom plot.py"
        self.source.write_bytes(b"# user script\n")
        self.store = ScriptStore(self.root / "config", self.bundle)
        self.definition = {"name": "Custom plot", "command": "python3 -u {script} --output-dir {output}", "environment": False}

    def test_default_library_is_unchanged(self):
        scripts = self.store.snapshot()
        self.assertEqual([item["id"] for item in scripts], ["navigation", "cruise_goal", "cruise_path"])
        self.assertTrue(scripts[0]["available"])
        self.assertFalse(scripts[0]["modified"])
        self.assertIn("{domain_option}", scripts[1]["command"])

    def test_import_keeps_owned_copy_and_survives_restart(self):
        script_id = self.store.save(self.definition, self.source)
        saved = self.store.get(script_id)["source"]
        self.source.unlink()
        loaded = ScriptStore(self.root / "config", self.bundle)
        self.assertEqual(loaded.get(script_id)["source"].read_bytes(), b"# user script\n")
        self.assertTrue(saved.resolve().is_relative_to(self.store.root.resolve()))
        self.assertNotIn("source", loaded.snapshot()[-1])

    def test_replace_and_restore_builtin_without_touching_bundle(self):
        definition = dict(self.definition, id="navigation")
        self.store.save(definition, self.source)
        replaced = self.store.get("navigation")["source"]
        self.assertTrue(self.store.get("navigation")["modified"])
        self.assertEqual(self.builtin.read_bytes(), b"# original built-in\n")
        self.store.remove("navigation")
        self.assertFalse(replaced.exists())
        self.assertEqual(self.store.get("navigation")["source"], self.builtin)

    def test_command_only_override_uses_original_file(self):
        self.store.save(dict(self.definition, id="navigation"))
        self.assertEqual(self.store.get("navigation")["source"], self.builtin)
        self.assertFalse(self.store.get("navigation")["environment"])

    def test_delete_only_owned_copy(self):
        script_id = self.store.save(self.definition, self.source)
        copied = self.store.get(script_id)["source"]
        self.store.remove(script_id)
        self.assertFalse(copied.exists())
        self.assertTrue(self.source.exists())
        with self.assertRaises(ValueError):
            self.store.get(script_id)

    def test_invalid_commands_and_paths_are_rejected(self):
        for command in ["", "python3 ${script}", "echo nothing", "python3 {script}\x00"]:
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.store.save(dict(self.definition, command=command), self.source)
        for relative in ["../outside.py", "C:/outside.py", "x/script.py", "a" * 32 + "/../outside.py"]:
            with self.subTest(path=relative), self.assertRaises(ValueError):
                self.store._owned_file(relative)

    def test_failed_metadata_write_preserves_previous_copy(self):
        script_id = self.store.save(self.definition, self.source)
        old = self.store.get(script_id)["source"]
        before = self.store.path.read_bytes()
        with patch("navdesk.scripts.atomic_json", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.save(dict(self.definition, id=script_id), self.source)
        self.assertEqual(before, self.store.path.read_bytes())
        self.assertTrue(old.is_file())
        self.assertEqual(list(self.store.root.glob("*/*.py")), [old])

    def test_missing_import_is_unavailable_not_startup_exception(self):
        script_id = self.store.save(self.definition, self.source)
        self.store.get(script_id)["source"].unlink()
        loaded = ScriptStore(self.root / "config", self.bundle)
        self.assertFalse(loaded.snapshot()[-1]["available"])
        self.assertEqual(loaded.warning, "")

    def test_invalid_index_keeps_original_file(self):
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        self.store.path.write_bytes(b'{"invalid": true}')
        loaded = ScriptStore(self.root / "config", self.bundle)
        self.assertTrue(loaded.warning)
        self.assertEqual(self.store.path.read_bytes(), b'{"invalid": true}')


class CustomWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.api = DesktopApi(self.root / "config")
        self.client = fixtures.ScriptClient()
        self.api._client = self.client
        self.api._connection = {"status": "connected", "host": "fixture", "port": 22, "username": "test"}
        self.settings = dict(DEFAULTS, host="fixture", username="test", environment="", local_results=str(self.root / "results"), sync_screen=False)
        self.source = self.root / "custom_plot.py"
        self.source.write_text("# fixture\n", encoding="utf8")
        self.definition = {"name": "Custom test", "command": "python3 -u {script} --output-dir {output}", "environment": False}

    def save(self, definition=None):
        result = self.api.save_test_script(definition or self.definition, str(self.source))
        self.assertTrue(result["ok"], result)
        return result["data"]["selected"]

    def finish(self, result):
        self.assertTrue(result["ok"], result)
        job = self.api._jobs[result["data"]["id"]]
        job["thread"].join(5)
        self.assertFalse(job["thread"].is_alive())
        return job

    def test_custom_upload_execution_and_images_use_existing_collection(self):
        script_id = self.save()
        job = self.finish(self.api.run_script(script_id, self.settings))
        report = self.api._reports.get(job["report_id"])
        self.assertEqual(report["status"], "completed")
        self.assertEqual(len(report["images"]), 2)
        self.assertTrue(any(name.endswith("custom_plot.py") for name in self.client.sftp.entries))
        deployment = f"{self.settings['remote_scripts']}/navdesk_runs/{report['id']}"
        self.assertIn(deployment + "/custom_plot.py", self.client.sftp.entries)
        self.assertEqual(report["remote_dir"], deployment + "/results")
        self.assertIn("mkdir -p", self.client.commands[0])
        self.assertNotIn("source /opt/ros", self.client.commands[0])
        self.assertTrue(self.api.report_image(report["id"], 0)["ok"])

    def test_replace_builtin_works_through_existing_quick_preset(self):
        self.save(dict(self.definition, id="navigation"))
        job = self.finish(self.api.run_preset("navigation", self.settings))
        self.assertEqual(job["kind"], "script")
        self.assertTrue(any(name.endswith("custom_plot.py") for name in self.client.sftp.entries))

    def test_custom_duration_without_cli_argument_sends_one_stop_and_collects(self):
        script_id = self.save()
        self.client.interruptible = True
        job = self.finish(self.api.run_script(script_id, dict(self.settings, script_duration=.05)))
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["exit_code"], 130)
        self.assertEqual(len(self.api._reports.get(job["report_id"])["images"]), 2)
        self.assertEqual(sum("测试时长已到" in event["text"] for event in self.api._events), 1)

    def test_custom_duration_detection_matches_placeholder_expansion(self):
        cases = (("", 300, ""), ("echo ${duration}; ", 300, "echo ${duration}; "),
                 ("echo {duration}; ", 0, "echo 300; "),
                 ("echo ${duration} {duration}; ", 0, "echo ${duration} 300; "))
        for prefix, watchdog, expanded in cases:
            with self.subTest(prefix=prefix):
                script_id = self.save(dict(self.definition, command=prefix + self.definition["command"]))
                with patch.object(self.api, "_start_remote", return_value={}) as start:
                    self.assertTrue(self.api.run_script(script_id, dict(self.settings, script_duration=300))["ok"])
                self.assertEqual(start.call_args.kwargs["duration"], watchdog)
                self.assertIn(expanded + "python3 -u ", start.call_args.args[0])

    def test_shell_duration_variable_keeps_timed_stop_and_result_collection(self):
        script_id = self.save(dict(self.definition, command="echo ${duration}; " + self.definition["command"]))
        self.client.interruptible = True
        job = self.finish(self.api.run_script(script_id, dict(self.settings, script_duration=.05)))
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["exit_code"], 130)
        self.assertIn("${duration}", self.client.commands[0])
        self.assertEqual(len(self.api._reports.get(job["report_id"])["images"]), 2)
        self.assertEqual(sum("测试时长已到" in event["text"] for event in self.api._events), 1)

    def test_adding_new_script_while_other_job_runs_is_allowed(self):
        self.api._new_job("monitor", "monitor")
        self.save()

    def test_edit_and_delete_are_blocked_for_active_script(self):
        script_id = self.save()
        job = self.api._new_job("custom", "script")
        job["script_id"] = script_id
        self.assertFalse(self.api.save_test_script(dict(self.definition, id=script_id))["ok"])
        self.assertFalse(self.api.remove_test_script(script_id)["ok"])

    def test_script_worker_upload_result_and_failure_events_have_same_view(self):
        script_id = self.save()
        self.finish(self.api.run_script(script_id, self.settings))
        events = [event for event in self.api._events if event["source"] != "system"]
        self.assertTrue(any(event["source"] == "sftp" for event in events))
        self.assertTrue(any(event["source"] == "results" for event in events))
        self.assertTrue(all(event["view"] == "scripts" for event in events))
        self.client.sftp.put = Mock(side_effect=OSError("upload denied"))
        self.finish(self.api.run_script(script_id, self.settings))
        self.assertEqual(self.api._events[-1]["view"], "scripts")

    def test_transfer_worker_is_not_mistaken_for_script_upload(self):
        job = self.finish(self.api.upload_paths([str(self.source)], "/uploads"))
        self.assertEqual(job["status"], "completed")
        self.assertEqual(self.api._events[-1]["view"], "files")

    def test_worker_contexts_are_isolated_during_concurrent_logging(self):
        barrier = threading.Barrier(2)
        def worker():
            barrier.wait(2)
            self.api._log("error", threading.current_thread().name)
        threads = [threading.Thread(target=self.api._logged_worker(worker, view), name=view) for view in ("scripts", "commands")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
        for event in self.api._events[-2:]:
            self.assertEqual(event["view"], event["text"])

    def test_monitor_and_screen_callback_provenance(self):
        with log_scope("scripts"):
            self.api._screen.log("screen", "screen check")
        self.assertEqual(self.api._events[-1]["view"], "overview")

    def test_invalid_job_ids_remain_wrapped_api_errors(self):
        for value in ([], {}):
            with self.subTest(value=value):
                self.assertFalse(self.api.stop_job(value)["ok"])


class CustomRecorderTests(unittest.TestCase):
    def test_placeholders_are_quoted_but_shell_braces_are_preserved(self):
        settings = dict(DEFAULTS, recording_mode="custom", recording_command="bash {scripts}/record.sh --label {label} --output {output} --domain {domain} --cloud {cloud} {obfuscated}\necho ${domain} {a,b}", remote_output="/tmp/a b", remote_scripts="/tmp/test tools")
        command = recorder_command(settings)
        self.assertIn("'/tmp/a b'", command)
        self.assertIn("'/tmp/test tools'/record.sh", command)
        self.assertIn("${domain} {a,b}", command)
        self.assertIn("--domain 10 --cloud true --obfuscated-topics", command)

    def test_custom_unverified_recorder_needs_no_helper_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            api = DesktopApi(directory, bundle=Path(directory) / "missing-bundle")
            api._client = Mock()
            settings = dict(DEFAULTS, recording_mode="custom", recording_command="bash /opt/custom_record.sh", sync_screen=False)
            with patch.object(api, "_start_remote", return_value={"id": "fixture"}) as start:
                self.assertTrue(api.start_recording(settings)["ok"])
            self.assertEqual(start.call_args.args[0], "bash /opt/custom_record.sh")
            self.assertIsNone(start.call_args.kwargs["prepare"])
            self.assertIn("未启用默认 bag 核验", api._events[-1]["text"])

    def test_checked_custom_multiline_command_is_scoped(self):
        settings = dict(DEFAULTS, recording_mode="custom", recording_command="echo starting\nexit 2", recording_verify=True)
        command = checked_recorder_command(settings, "/check.py", "/state.json")
        self.assertIn("(\necho starting\nexit 2\n) || record_status=$?", command)
        self.assertIn(" verify ", command)

    def test_default_configuration_migration_and_invalid_custom_command(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(directory)
            self.assertEqual(settings.value["recording_mode"], "builtin")
            settings.save(dict(DEFAULTS, recording_mode="custom", recording_command="ros2 bag record -a"))
            self.assertEqual(Settings(directory).value["recording_command"], "ros2 bag record -a")
            for value in ("", "bad\x00", "x" * 20001):
                with self.assertRaises(ValueError):
                    settings.validated({"recording_command": value})


if __name__ == "__main__":
    unittest.main()
