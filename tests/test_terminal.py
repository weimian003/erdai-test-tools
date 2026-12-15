import collections
import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from navdesk import VERSION
from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS
from navdesk.terminal import MAX_BUFFER, MAX_INPUT, MAX_READ, TerminalSession, dimensions


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("Terminal did not reach expected state")
        time.sleep(.01)


class Channel:
    def __init__(self):
        self.data = collections.deque()
        self.closed = False
        self.finished = False
        self.sent = []
        self.get_pty = Mock()
        self.invoke_shell = Mock()
        self.resize_pty = Mock()
        self.settimeout = Mock()

    def recv_ready(self):
        return bool(self.data)

    def recv(self, count):
        return self.data.popleft()

    def exit_status_ready(self):
        return self.finished

    def recv_exit_status(self):
        return 7

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.channel = Channel()
        self.client = Mock()
        self.client.get_transport.return_value.open_session.return_value = self.channel
        self.session = TerminalSession(self.client, 100, 30)

    def tearDown(self):
        self.session.close()

    def test_real_pty_shell_and_resize(self):
        self.channel.get_pty.assert_called_once_with(term="xterm-256color", width=100, height=30)
        self.channel.invoke_shell.assert_called_once()
        self.session.resize(120, 40)
        self.channel.resize_pty.assert_called_once_with(width=120, height=40)
        self.client.exec_command.assert_not_called()

    def test_utf8_fragments_ansi_and_incremental_cursor(self):
        text = "\x1b[32m中文终端\x1b[0m\r\n"
        data = text.encode()
        self.channel.data.extend([data[:6], data[6:8], data[8:]])
        wait_for(lambda: self.session.read()["text"] == text)
        result = self.session.read()
        self.assertEqual(self.session.read(result["cursor"])["text"], "")
        self.assertEqual(result["status"], "open")

    def test_input_and_ctrl_c_are_raw_and_ordered(self):
        self.session.send("echo 中文\r")
        self.session.send("\x03")
        self.assertEqual(self.channel.sent, ["echo 中文\r".encode(), b"\x03"])

    def test_prelude_does_not_replace_interactive_shell(self):
        self.session.close()
        self.channel = Channel()
        self.client.get_transport.return_value.open_session.return_value = self.channel
        self.session = TerminalSession(self.client, prelude="source /opt/ros/setup.bash\nexport ROS_DOMAIN_ID=10")
        self.assertEqual(self.channel.sent, [b"source /opt/ros/setup.bash\rexport ROS_DOMAIN_ID=10\r"])

    def test_output_buffer_is_bounded_and_batches_are_limited(self):
        self.session._append("x" * (MAX_BUFFER + 100))
        result = self.session.read(0)
        self.assertTrue(result["reset"])
        self.assertEqual(len(result["text"]), MAX_READ)
        self.assertTrue(result["more"])
        self.assertEqual(len(self.session._buffer), MAX_BUFFER)
        self.assertFalse(self.session.read(result["cursor"])["reset"])

    def test_future_cursor_recovers(self):
        self.session._append("hello")
        result = self.session.read(10000)
        self.assertTrue(result["reset"])
        self.assertEqual(result["text"], "hello")

    def test_exit_drains_all_output(self):
        self.channel.data.extend([b"last", b" output"])
        self.channel.finished = True
        wait_for(lambda: self.session.read()["status"] == "exited")
        self.assertEqual(self.session.read()["text"], "last output")
        self.assertEqual(self.session.read()["exit_code"], 7)
        self.assertTrue(self.channel.closed)

    def test_close_joins_reader_and_rejects_input(self):
        self.session.close()
        self.session.close()
        self.assertFalse(self.session._thread.is_alive())
        self.assertEqual(self.session.read()["status"], "closed")
        with self.assertRaises(ValueError):
            self.session.send("echo nope\r")
        self.client.close.assert_not_called()

    def test_validation(self):
        for size in [(0, 10), (501, 40), (10, 201), (True, 40)]:
            with self.assertRaises(ValueError):
                dimensions(*size)
        with self.assertRaises(ValueError):
            self.session.send("中" * MAX_INPUT)
        with self.assertRaises(ValueError):
            self.session.send(None)

    def test_open_failure_closes_channel(self):
        self.session.close()
        self.channel = Channel()
        self.channel.invoke_shell.side_effect = OSError("shell denied")
        self.client.get_transport.return_value.open_session.return_value = self.channel
        with self.assertRaises(OSError):
            TerminalSession(self.client)
        self.assertTrue(self.channel.closed)


class TerminalApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.api = DesktopApi(self.directory.name)
        self.channel = Channel()
        self.client = Mock()
        self.client.get_transport.return_value.open_session.return_value = self.channel
        self.api._client = self.client
        self.api._connection["status"] = "connected"

    def tearDown(self):
        self.api._close_terminal()
        self.directory.cleanup()

    def test_duplicate_open_reuses_session_and_default_environment(self):
        result = self.api.open_terminal(DEFAULTS)
        self.assertTrue(result["ok"])
        session_id = result["data"]["id"]
        self.assertEqual(self.api.open_terminal(DEFAULTS)["data"]["id"], session_id)
        self.client.get_transport.return_value.open_session.assert_called_once()
        self.assertIn(b"export ROS_DOMAIN_ID=10", self.channel.sent[0])
        self.assertEqual(self.api.bootstrap()["data"]["about"]["version"], VERSION)

    def test_raw_input_is_not_logged(self):
        session_id = self.api.open_terminal(DEFAULTS, False)["data"]["id"]
        self.api.write_terminal(session_id, "private-test-secret\r")
        self.channel.data.append(b"private-output-secret\r\n")
        wait_for(lambda: bool(self.api.read_terminal(session_id)["data"]["text"]))
        log = self.api._log_path.read_text(encoding="utf8")
        self.assertNotIn("private-test-secret", log)
        self.assertNotIn("private-output-secret", log)

    def test_close_only_own_channel_and_stale_id_rejected(self):
        session_id = self.api.open_terminal(DEFAULTS, False)["data"]["id"]
        self.assertTrue(self.api.close_terminal(session_id)["ok"])
        self.client.close.assert_not_called()
        self.assertFalse(self.api.write_terminal("stale-id", "test")["ok"])
        self.assertTrue(self.api.disconnect()["ok"])
        self.client.close.assert_called_once()

    def test_disconnected_transport_closes_terminal(self):
        session_id = self.api.open_terminal(DEFAULTS, False)["data"]["id"]
        self.client.get_transport.return_value.is_active.return_value = False
        self.api.poll()
        self.assertEqual(self.api.read_terminal(session_id)["data"]["status"], "closed")

    def test_close_confirmation_can_keep_session(self):
        self.api.open_terminal(DEFAULTS, False)
        self.api._window = Mock()
        self.api._window.create_confirmation_dialog.return_value = False
        self.assertFalse(self.api._on_closing())
        self.assertTrue(self.api._terminal.active)
        self.assertFalse(self.api._closing)


if __name__ == "__main__":
    unittest.main()
