import copy
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS, Settings, checked_recorder_command, recording_requirements, shell_command
from test_core import FakeSFTP, remote_payload

SOURCE = Path(__file__).resolve().parents[1] / "scripts/resources/navdesk_recording_check.py"
SPEC = importlib.util.spec_from_file_location("recording_check", SOURCE)
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


def find_gnu_bash():
    candidates = [shutil.which("bash")]
    git = shutil.which("git")
    if git and os.name == "nt":
        root = Path(git).parent.parent
        candidates.extend([str(root / "bin/bash.exe"), str(root / "usr/bin/bash.exe")])
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            try:
                version = subprocess.run([candidate, "--version"], capture_output=True, text=True, timeout=5)
                if version.returncode == 0 and "GNU bash" in version.stdout:
                    return candidate
            except (OSError, subprocess.TimeoutExpired):
                pass
    return None


GNU_BASH = find_gnu_bash()


class RecordingCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.requirements = recording_requirements(DEFAULTS)
        logger = patch.object(check, "log")
        logger.start()
        self.addCleanup(logger.stop)

    def state(self):
        output = self.root / "runs"
        output.mkdir(exist_ok=True)
        state = self.root / "state.json"
        state.write_text(json.dumps({"root": str(output), "label": "a2_nav", "baseline": [],
                                     "topics": self.requirements["recording_topics"]}), encoding="utf-8")
        return state, output

    def bag(self, output, counts, name="a2_nav_20261204_140000"):
        bag = output / name / "bag"
        bag.mkdir(parents=True)
        (bag / "data.db3").write_bytes(b"Test-only fixture; not a real rosbag database")
        information = {"message_count": sum(counts.values()), "relative_file_paths": ["data.db3"],
                       "topics_with_message_count": [{"topic_metadata": {"name": topic}, "message_count": count} for topic, count in counts.items()]}
        (bag / "metadata.yaml").write_text(yaml.safe_dump({"rosbag2_bagfile_information": information}), encoding="utf-8")
        return bag

    def test_dss_default_upgrade_preserves_custom_environments_and_queries(self):
        for workspace in ("topo_graph_ws", "nerva_nav"):
            config = Settings(self.root / workspace)
            config.save({"environment": "source /opt/ros/jazzy/setup.bash\nsource /opt/" + workspace + "/install/setup.bash",
                         "presets": [{"id": "nodes", "name": "Custom name", "command": "ros2 node list", "environment": True},
                                     {"id": "topics", "name": "Custom query", "command": "ros2 topic list -t", "environment": True}]})
            original = config.path.read_bytes()
            loaded = Settings(config.directory)
            self.assertEqual(loaded.value["environment"], DEFAULTS["environment"])
            self.assertEqual(loaded.value["presets"][0]["command"], "ros2 node list")
            self.assertEqual(loaded.value["presets"][0]["name"], "Custom name")
            self.assertEqual(loaded.value["presets"][1]["command"], "ros2 topic list -t")
            self.assertEqual(config.path.read_bytes(), original)

    def test_old_forced_dds_template_is_removed_without_replacing_custom_settings(self):
        old = DEFAULTS["environment"] + "\nexport RMW_IMPLEMENTATION=rmw_cyclonedds_cpp\nexport CYCLONEDDS_URI=file:///opt/driver/common/cyclonedds_remote.xml\nexport ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST"
        for environment, expected in ((old, DEFAULTS["environment"]), (old + "\nexport CUSTOM=1", old + "\nexport CUSTOM=1"),
                                      (old.replace("LOCALHOST", "SUBNET"), old.replace("LOCALHOST", "SUBNET"))):
            with self.subTest(environment=environment), tempfile.TemporaryDirectory() as directory:
                settings = Settings(directory)
                settings.save({"environment": environment, "domain_id": "7"})
                original = settings.path.read_bytes()
                loaded = Settings(directory)
                self.assertEqual(loaded.value["environment"], expected)
                self.assertEqual(loaded.value["domain_id"], "7")
                self.assertEqual(loaded.path.read_bytes(), original)

    def test_requirement_validation_and_deduplication(self):
        with self.assertRaises(ValueError):
            recording_requirements(dict(DEFAULTS, recording_topics="relative"))
        for key in ("recording_nodes", "recording_topics"):
            for value in ("bad name", "/topic; touch /tmp/pwned"):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    recording_requirements(dict(DEFAULTS, **{key: value}))
        with self.assertRaises(ValueError):
            recording_requirements(dict(DEFAULTS, recording_topics=""))
        self.assertEqual(recording_requirements(DEFAULTS)["recording_nodes"], [])
        self.assertEqual(recording_requirements(dict(DEFAULTS, recording_nodes=" controller_server \ncontroller_server\n/bt_navigator"))["recording_nodes"],
                         ["controller_server", "/bt_navigator"])

    def test_legacy_node_requirements_migrate_but_custom_requirements_are_preserved(self):
        for nodes, expected in (("controller_server\nbt_navigator", ""), ("robot_backend", "robot_backend"),
                                ("/controller_server\n/bt_navigator", "/controller_server\n/bt_navigator")):
            with self.subTest(nodes=nodes):
                settings = Settings(self.root)
                settings.save({"recording_nodes": nodes})
                original = settings.path.read_bytes()
                self.assertEqual(Settings(self.root).value["recording_nodes"], expected)
                self.assertEqual(settings.path.read_bytes(), original)

    def test_privacy_aliases_use_installed_mapping_cli_and_keep_original_names(self):
        helper = self.root / "privacy_topics.py"
        helper.touch()
        topic = self.requirements["recording_topics"][0]
        result = SimpleNamespace(returncode=0, stdout="/_tdca7289c01514137\n", stderr="")
        with patch.object(check.subprocess, "run", return_value=result) as run:
            aliases = check.resolve_topic_aliases([topic], helper)
        self.assertEqual(aliases, {topic: [topic, "/_tdca7289c01514137"]})
        run.assert_called_once_with([check.sys.executable, str(helper), topic], capture_output=True, text=True, timeout=30)

    def test_missing_mapping_helper_keeps_plain_topics(self):
        with patch.object(check.subprocess, "run") as run:
            self.assertEqual(check.resolve_topic_aliases(self.requirements["recording_topics"], self.root / "missing.py"),
                             {topic: [topic] for topic in self.requirements["recording_topics"]})
        run.assert_not_called()

    def test_broken_privacy_mapping_is_not_guessed(self):
        helper = self.root / "privacy_topics.py"
        helper.touch()
        for code, output in ((1, "/_t1234567890abcdef"), (0, "/valid\n/unexpected"), (0, "/bad; command"), (0, "")):
            with self.subTest(code=code, output=output), patch.object(check.subprocess, "run", return_value=
                    SimpleNamespace(returncode=code, stdout=output, stderr="fixture failure")):
                with self.assertRaisesRegex(RuntimeError, "Cannot resolve"):
                    check.resolve_topic_aliases(self.requirements["recording_topics"], helper)

    def test_private_publishers_pass_without_standard_navigation_node_names(self):
        node = Mock()
        node.get_node_names_and_namespaces.return_value = [("robot_backend", "/"), ("route3d_a2_adapter", "/")]
        topics = self.requirements["recording_topics"]
        aliases = dict(zip(topics, [[topics[0], "/_tdca7289c01514137"], [topics[1], "/_t776bb884ff192f1f"]]))
        node.count_publishers.side_effect = lambda topic: 1 if topic.startswith("/_t") else 0
        _, publishers, missing_nodes, missing_topics = check.graph_snapshot(node, [], topics, aliases)
        self.assertEqual(publishers, dict.fromkeys(topics, 1))
        self.assertEqual(missing_nodes, [])
        self.assertEqual(missing_topics, [])
        check.wait_for_graph(Mock(), node, [], topics, timeout=0, topic_aliases=aliases)
        with self.assertRaisesRegex(RuntimeError, "controller_server"):
            check.wait_for_graph(Mock(), node, ["controller_server"], topics, timeout=0, topic_aliases=aliases)

    def test_pending_topics_allow_recording_before_the_first_navigation_goal(self):
        node = Mock()
        node.get_node_names_and_namespaces.return_value = [("robot_backend", "/")]
        node.count_publishers.return_value = 0
        check.wait_for_graph(Mock(), node, [], self.requirements["recording_topics"], timeout=0, allow_pending_topics=True)
        self.assertTrue(any("WARNING" in call.args[0] and "later publishers" in call.args[0] for call in check.log.call_args_list))

    def test_pending_topics_do_not_override_explicit_missing_node_requirements(self):
        node = Mock()
        node.get_node_names_and_namespaces.return_value = [("robot_backend", "/")]
        node.count_publishers.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "controller_server"):
            check.wait_for_graph(Mock(), node, ["controller_server"], self.requirements["recording_topics"], timeout=0, allow_pending_topics=True)

    def test_missing_or_bad_cyclone_xml_blocks_preflight(self):
        environment = {"ROS_DOMAIN_ID": "10", "RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp", "CYCLONEDDS_URI": (self.root / "missing.xml").as_uri()}
        with self.assertRaises(FileNotFoundError):
            check.check_environment(environment)
        environment["CYCLONEDDS_URI"] = "<not-valid"
        with self.assertRaises(check.ET.ParseError):
            check.check_environment(environment)
        with self.assertRaises(ValueError):
            check.check_environment({"ROS_DOMAIN_ID": "233"})

    def test_direct_graph_checks_publishers_not_just_topic_names(self):
        node = Mock()
        node.get_node_names_and_namespaces.return_value = [("controller_server", "/"), ("bt_navigator", "/robot")]
        node.count_publishers.side_effect = [1, 0]
        _, _, missing_nodes, missing_topics = check.graph_snapshot(node, self.requirements["recording_nodes"], self.requirements["recording_topics"])
        self.assertEqual(missing_nodes, [])
        self.assertEqual(missing_topics, [self.requirements["recording_topics"][1]])
        node.count_publishers.side_effect = None
        node.count_publishers.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "NOT started"):
            check.wait_for_graph(Mock(), node, self.requirements["recording_nodes"], self.requirements["recording_topics"], timeout=0)

    def test_direct_graph_can_wait_for_discovery(self):
        node, rclpy = Mock(), Mock()
        node.get_node_names_and_namespaces.return_value = [("controller_server", "/"), ("bt_navigator", "/")]
        node.count_publishers.side_effect = [0, 0, 1, 1]
        check.wait_for_graph(rclpy, node, self.requirements["recording_nodes"], self.requirements["recording_topics"])
        rclpy.spin_once.assert_called_once()

    def test_successful_preflight_uses_actual_rmw_and_cleans_up(self):
        state, output = self.state()
        state.unlink()
        rclpy = Mock()
        node = rclpy.create_node.return_value
        node.get_node_names_and_namespaces.return_value = [("controller_server", "/"), ("bt_navigator", "/")]
        node.count_publishers.return_value = 1
        utilities = SimpleNamespace(get_rmw_implementation_identifier=lambda: "rmw_cyclonedds_cpp")
        args = SimpleNamespace(state=str(state), output_dir=str(output), label="a2_nav", node=self.requirements["recording_nodes"], topic=self.requirements["recording_topics"])
        aliases = {topic: [topic, "/_t" + str(index)] for index, topic in enumerate(args.topic)}
        with patch.dict("sys.modules", {"rclpy": rclpy, "rclpy.utilities": utilities}), patch.dict(check.os.environ, {"RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp", "CYCLONEDDS_URI": "", "ROS_DOMAIN_ID": "10"}), patch.object(check, "resolve_topic_aliases", return_value=aliases):
            check.preflight(args)
        self.assertEqual(json.loads(state.read_text())["topics"], self.requirements["recording_topics"])
        self.assertEqual(json.loads(state.read_text())["topic_aliases"], aliases)
        rclpy.init.assert_called_once_with(args=[])
        node.destroy_node.assert_called_once()
        rclpy.try_shutdown.assert_called_once()

    def test_actual_rmw_mismatch_never_initializes_ros(self):
        rclpy = Mock()
        utilities = SimpleNamespace(get_rmw_implementation_identifier=lambda: "rmw_fastrtps_cpp")
        with patch.dict("sys.modules", {"rclpy": rclpy, "rclpy.utilities": utilities}), patch.dict(check.os.environ, {"RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp", "CYCLONEDDS_URI": "", "ROS_DOMAIN_ID": "10"}):
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                check.preflight(SimpleNamespace())
        rclpy.init.assert_not_called()

    def test_eleven_recorder_messages_are_not_valid_navigation_data(self):
        state, output = self.state()
        bag = self.bag(output, {"/rosout": 10, "/cmd_vel": 1})
        original = (bag / "data.db3").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "INCOMPLETE"):
            check.verify(state)
        self.assertEqual((bag / "data.db3").read_bytes(), original)
        self.assertTrue(state.exists())

    def test_zero_count_required_topic_fails_even_when_bag_has_many_messages(self):
        state, output = self.state()
        counts = dict.fromkeys(self.requirements["recording_topics"], 20)
        counts[self.requirements["recording_topics"][0]] = 0
        counts["/large_cloud"] = 10000
        self.bag(output, counts)
        with self.assertRaisesRegex(RuntimeError, "INCOMPLETE"):
            check.verify(state)

    def test_complete_required_topics_pass_and_preserve_bag(self):
        state, output = self.state()
        bag = self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 20))
        check.verify(state)
        self.assertFalse(state.exists())
        self.assertTrue((bag / "metadata.yaml").exists())
        self.assertTrue((bag / "data.db3").exists())

    def test_obfuscated_bag_counts_pass_even_when_plain_topic_counts_are_zero(self):
        state, output = self.state()
        topics = self.requirements["recording_topics"]
        aliases = dict(zip(topics, [[topics[0], "/_tdca7289c01514137"], [topics[1], "/_t776bb884ff192f1f"]]))
        value = json.loads(state.read_text())
        value["topic_aliases"] = aliases
        state.write_text(json.dumps(value))
        counts = {topics[0]: 0, topics[1]: 0, "/_tdca7289c01514137": 1169, "/_t776bb884ff192f1f": 1801, "/rosout": 10}
        bag = self.bag(output, counts)
        check.verify(state)
        self.assertFalse(state.exists())
        self.assertTrue((bag / "data.db3").exists())

    def test_aliases_do_not_allow_one_diagnostic_topic_to_replace_another(self):
        state, output = self.state()
        topics = self.requirements["recording_topics"]
        value = json.loads(state.read_text())
        value["topic_aliases"] = dict(zip(topics, [[topics[0], "/_tdca7289c01514137"], [topics[1], "/_t776bb884ff192f1f"]]))
        state.write_text(json.dumps(value))
        self.bag(output, {"/_t776bb884ff192f1f": 1801, "/unrelated_diagnostics": 100000})
        with self.assertRaisesRegex(RuntimeError, "refiner_timing"):
            check.verify(state)
        self.assertTrue(state.exists())

    def test_aliased_requirements_still_accept_plain_bags_and_deduplicate_names(self):
        topics = self.requirements["recording_topics"]
        _, output = self.state()
        bag = self.bag(output, dict.fromkeys(topics, 20))
        aliases = {topic: [topic, topic, "/_t" + str(index)] for index, topic in enumerate(topics)}
        check.verify_bag(bag, topics, aliases)
        check.log.assert_any_call("Recorded messages " + topics[0] + "=20; actual names: " + topics[0] + ", /_t0")

    def test_ambiguous_or_missing_sessions_are_not_guessed(self):
        state, output = self.state()
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            check.verify(state)
        self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 1), "a2_nav_1")
        self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 1), "a2_nav_2")
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            check.verify(state)

    def test_old_runs_are_ignored_and_missing_data_is_rejected(self):
        state, output = self.state()
        self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 1), "a2_nav_old")
        value = json.loads(state.read_text())
        value["baseline"] = ["a2_nav_old"]
        state.write_text(json.dumps(value))
        bag = self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 1), "a2_nav_new")
        (bag / "data.db3").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            check.verify(state)

    def test_malformed_counts_are_rejected(self):
        metadata = {"rosbag2_bagfile_information": {"message_count": True, "topics_with_message_count": [], "relative_file_paths": []}}
        with self.assertRaises(ValueError):
            check.bag_counts(metadata)

    def test_metadata_cannot_read_a_data_file_outside_its_bag(self):
        state, output = self.state()
        bag = self.bag(output, dict.fromkeys(self.requirements["recording_topics"], 1))
        value = yaml.safe_load((bag / "metadata.yaml").read_text())
        value["rosbag2_bagfile_information"]["relative_file_paths"] = ["../outside.db3"]
        (bag.parent / "outside.db3").write_bytes(b"outside")
        (bag / "metadata.yaml").write_text(yaml.safe_dump(value))
        with self.assertRaisesRegex(ValueError, "outside"):
            check.verify(state)

    def test_failed_graph_check_cleans_up_without_writing_state(self):
        state, output = self.state()
        state.unlink()
        rclpy = Mock()
        utilities = SimpleNamespace(get_rmw_implementation_identifier=lambda: "rmw_cyclonedds_cpp")
        args = SimpleNamespace(state=str(state), output_dir=str(output), label="a2_nav", node=self.requirements["recording_nodes"], topic=self.requirements["recording_topics"])
        with patch.dict("sys.modules", {"rclpy": rclpy, "rclpy.utilities": utilities}), patch.dict(check.os.environ, {"RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp", "CYCLONEDDS_URI": "", "ROS_DOMAIN_ID": "10"}), patch.object(check, "resolve_topic_aliases", return_value={}), patch.object(check, "wait_for_graph", side_effect=RuntimeError("no graph")):
            with self.assertRaises(RuntimeError):
                check.preflight(args)
        self.assertFalse(state.exists())
        rclpy.create_node.return_value.destroy_node.assert_called_once()
        rclpy.try_shutdown.assert_called_once()

    def test_preflight_and_verification_failures_have_distinct_exit_codes(self):
        with patch.object(check, "preflight", side_effect=RuntimeError("no graph")):
            self.assertEqual(check.main(["preflight", "--state", "state", "--output-dir", "/runs", "--label", "a2_nav", "--node", "controller_server", "--topic", "/diagnostics"]), 74)
        self.assertEqual(check.main(["verify", "--state", str(self.root / "missing")]), 75)

    def test_preflight_cli_accepts_optional_nodes_but_still_requires_topics(self):
        with patch.object(check, "preflight") as preflight:
            self.assertEqual(check.main(["preflight", "--state", "state", "--output-dir", "/runs", "--label", "a2_nav", "--topic", "/diagnostics"]), 0)
        self.assertEqual(preflight.call_args.args[0].node, [])

    def test_interrupted_verification_is_not_a_successful_recording_stop(self):
        with patch.object(check, "verify", side_effect=KeyboardInterrupt):
            self.assertEqual(check.main(["verify", "--state", "state"]), 75)

    def test_same_login_shell_inherits_dds_and_applies_user_prelude_before_recording(self):
        command = checked_recorder_command(DEFAULTS, "/deployment/check.py", "/deployment/state.json")
        argv = shlex.split(shell_command(command, DEFAULTS))
        self.assertEqual(argv[:3], ["exec", "bash", "-lic"])
        self.assertTrue(argv[3].startswith("set +m\nexec bash -c "))
        payload = remote_payload(shell_command(command, DEFAULTS))
        for name in ("RMW_IMPLEMENTATION", "CYCLONEDDS_URI", "ROS_AUTOMATIC_DISCOVERY_RANGE"):
            self.assertNotIn("export " + name + "=", payload)
        self.assertLess(payload.index("source /opt/nerva_nav/install/setup.bash"), payload.index("python3 -u"))
        self.assertLess(payload.index("export ROS_DOMAIN_ID=10"), payload.index("python3 -u"))
        self.assertLess(payload.index("preflight"), payload.index("ros2 run nav2_test_recorder"))
        self.assertLess(payload.index("ros2 run nav2_test_recorder"), payload.index(" verify "))

    @unittest.skipUnless(GNU_BASH, "GNU Bash is needed for real shell exit-code checks")
    def test_login_logout_script_cannot_overwrite_task_exit_codes(self):
        (self.root / ".bash_logout").write_text("exit 99\n", encoding="utf-8")
        environment = dict(os.environ, HOME=self.root.as_posix())
        bash = GNU_BASH
        control = subprocess.run([bash, "--noprofile", "--norc", "-lic", "exit 75"],
                                 env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(control.returncode, 99, control.stderr)
        for code in (0, 74, 75, 130):
            settings = dict(DEFAULTS, environment="export NAVDESK_TEST_ENV=retained", domain_id="")
            command = 'printf "%s\\n" "$NAVDESK_TEST_ENV"\nexit ' + str(code)
            bootstrap = shlex.split(shell_command(command, settings))[-1]
            result = subprocess.run([bash, "--noprofile", "--norc", "-lic", bootstrap],
                                    env=environment, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertEqual(result.stdout.strip(), "retained")

    @unittest.skipUnless(GNU_BASH, "GNU Bash is needed for real shell exit-code checks")
    def test_bash_gates_recorder_and_never_hides_failed_verification_after_ctrl_c(self):
        command = checked_recorder_command(DEFAULTS, "/deployment/check.py", "/deployment/state.json")
        for before, record, after, expected in ((74, 0, 0, 74), (0, 130, 75, 75), (0, 130, 0, 130), (0, 1, 0, 1), (0, 0, 0, 0)):
            functions = 'python3() { if [ "$3" = preflight ]; then echo preflight; return ' + str(before) + '; else echo verify; return ' + str(after) + '; fi; }\n'
            functions += 'ros2() { echo recorder; return ' + str(record) + '; }\n'
            result = subprocess.run([GNU_BASH, "-c", "set -e\n" + functions + command], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual("recorder" in result.stdout, before == 0)
            self.assertEqual("verify" in result.stdout, before == 0)


class RecordingSFTP(FakeSFTP):
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def get_channel(self): return SimpleNamespace(settimeout=lambda value: None)


class RecordingChannel:
    def __init__(self, code, wait=False):
        self.code, self.wait = code, wait
        self.command, self.signals = "", []
        self.output = b"[recording-check] simulated fixture output\n"
    def get_pty(self, **kwargs): pass
    def settimeout(self, timeout): pass
    def exec_command(self, command): self.command = command
    def recv_ready(self): return bool(self.output)
    def recv(self, count):
        content, self.output = self.output[:count], self.output[count:]
        return content
    def exit_status_ready(self): return not self.wait
    def recv_exit_status(self): return self.code
    def sendall(self, content):
        self.signals.append(content)
        self.wait = False
    def close(self): pass


class RecordingApiTests(unittest.TestCase):
    def test_actual_recording_action_uploads_helper_and_reports_failed_validation_after_one_ctrl_c(self):
        for code, wait in ((74, False), (75, True), (130, True)):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                api = DesktopApi(directory)
                channel, sftp = RecordingChannel(code, wait), RecordingSFTP()
                transport = SimpleNamespace(is_active=lambda: True, open_session=lambda **kwargs: channel)
                api._client = SimpleNamespace(get_transport=lambda: transport, open_sftp=lambda: sftp)
                settings = copy.deepcopy(DEFAULTS) | {"local_output": directory, "local_results": directory, "sync_screen": True}
                with patch.object(api._screen, "start") as start, patch.object(api._screen, "stop") as stop:
                    result = api.start_recording(settings)
                    self.assertTrue(result["ok"], result)
                    job = api._jobs[result["data"]["id"]]
                    deadline = time.monotonic() + 3
                    while not channel.command and time.monotonic() < deadline:
                        time.sleep(.02)
                    if wait:
                        for _ in range(3): api.stop_job(job["id"])
                    job["thread"].join(5)
                    self.assertFalse(job["thread"].is_alive())
                    start.assert_called_once()
                    stop.assert_called_once_with(wait=True)
                self.assertTrue(any(name.endswith("/navdesk_recording_check.py") for name in sftp.entries))
                self.assertTrue(channel.command.startswith("exec bash -lic "))
                self.assertNotIn("export RMW_IMPLEMENTATION=", channel.command)
                self.assertNotIn("export CYCLONEDDS_URI=", channel.command)
                self.assertIn("export ROS_DOMAIN_ID=10", channel.command)
                self.assertEqual(channel.signals, [b"\x03"] if wait else [])
                self.assertEqual(job["status"], "stopped" if code == 130 else "failed")
                if code == 75: self.assertIn("有效数据", job["error"])
                if code == 74: self.assertIn("录制前检查", job["error"])


if __name__ == "__main__":
    unittest.main()
