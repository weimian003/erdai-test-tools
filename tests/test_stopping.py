import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS


class CleanupChannel:
    def __init__(self):
        self.sent = []
        self.interrupted = threading.Event()
        self.finish = threading.Event()
        self.exported = False
        self.output = b"recording started\n"
        self.exit_code = 0

    def get_pty(self, **kwargs):
        pass

    def exec_command(self, command):
        pass

    def settimeout(self, timeout):
        pass

    def sendall(self, content):
        self.sent.append(content)
        self.interrupted.set()

    def recv_ready(self):
        if self.finish.is_set() and not self.exported:
            self.output += b"YAML export completed\n"
            self.exported = True
        return bool(self.output)

    def recv(self, count):
        output, self.output = self.output[:count], self.output[count:]
        return output

    def exit_status_ready(self):
        return self.finish.is_set() and self.exported

    def recv_exit_status(self):
        return self.exit_code

    def close(self):
        pass


class CleanupClient:
    def __init__(self, channel):
        self.channel = channel
        self.closed = False

    def get_transport(self):
        return self

    def is_active(self):
        return not self.closed

    def open_session(self, **kwargs):
        return self.channel

    def close(self):
        self.closed = True


class StopWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = DesktopApi(self.temp.name)
        self.channel = CleanupChannel()
        self.api._client = CleanupClient(self.channel)

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(condition())

    def start(self, owns_screen=False):
        snapshot = self.api._start_remote("record fixture", "recorder fixture", "recorder", DEFAULTS,
                                          environment=False, owns_screen=owns_screen)
        job = self.api._jobs[snapshot["id"]]
        def cleanup():
            self.channel.finish.set()
            job["thread"].join(3)
        self.addCleanup(cleanup)
        self.wait_for(lambda: job["status"] == "running")
        return job

    def stop(self, job):
        self.assertTrue(self.api.stop_job(job["id"])["ok"])
        self.assertTrue(self.channel.interrupted.wait(3))

    def finish(self, job):
        self.channel.finish.set()
        job["thread"].join(3)
        self.assertFalse(job["thread"].is_alive())

    def test_concurrent_stop_requests_send_only_one_ctrl_c(self):
        job = self.start()
        self.stop(job)
        requests = [threading.Thread(target=self.api.stop_job, args=(job["id"],)) for _ in range(12)]
        for request in requests:
            request.start()
        for request in requests:
            request.join(3)
            self.assertFalse(request.is_alive())
        self.assertEqual(self.channel.sent, [b"\x03"])
        self.assertEqual(job["status"], "stopping")
        self.assertIsNone(job["exit_code"])
        self.finish(job)
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["exit_code"], 0)
        self.assertIn("YAML export completed", "".join(event["text"] for event in self.api._events))

    def test_slow_cleanup_logs_waiting_without_failure_or_stopping_screen(self):
        with patch("navdesk.api.REMOTE_STOP_NOTICE_SECONDS", 0), patch.object(self.api._screen, "stop") as stop_screen:
            job = self.start(owns_screen=True)
            self.stop(job)
            self.wait_for(lambda: any("继续等待收尾" in event["text"] for event in self.api._events))
            self.assertEqual(job["status"], "stopping")
            self.assertEqual(job["error"], "")
            self.assertFalse(any(event["source"] == "error" for event in self.api._events))
            stop_screen.assert_not_called()
            self.api.stop_job(job["id"])
            self.finish(job)
            stop_screen.assert_called_once_with(wait=True)
        self.assertEqual(self.channel.sent, [b"\x03"])

    def test_exit_during_cleanup_does_not_send_another_interrupt(self):
        job = self.start()
        self.stop(job)
        destroyed = threading.Event()
        self.api._window = Mock()
        self.api._window.create_confirmation_dialog.return_value = True
        self.api._window.destroy.side_effect = destroyed.set
        with patch.object(self.api._screen, "stop") as stop_screen:
            self.assertFalse(self.api._on_closing())
            self.wait_for(lambda: stop_screen.called)
            self.assertEqual(self.channel.sent, [b"\x03"])
            self.assertFalse(destroyed.is_set())
            self.finish(job)
            self.assertTrue(destroyed.wait(3))
        self.assertEqual(job["status"], "stopped")
        self.assertTrue(self.api._allow_close)

    def test_remote_failure_is_still_reported_after_a_single_stop(self):
        self.channel.exit_code = 1
        job = self.start()
        self.stop(job)
        self.finish(job)
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["exit_code"], 1)
        self.assertIn("1", job["error"])

    def test_queued_and_transfer_cancellation_never_send_direct_interrupts(self):
        for kind in ("recorder", "transfer"):
            with self.subTest(kind=kind):
                job = self.api._new_job("queued fixture", kind)
                job["channel"] = Mock()
                for _ in range(3):
                    response = self.api.stop_job(job["id"])
                    self.assertTrue(response["ok"])
                    self.assertEqual(response["data"]["status"], "stopping")
                self.assertTrue(job["cancel"].is_set())
                job["channel"].sendall.assert_not_called()


if __name__ == "__main__":
    unittest.main()
