"""Exercise the SSH command wrapper with a real Linux controlling terminal."""
import errno
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from navdesk.config import DEFAULTS, shell_command


class ScriptPtyTests(unittest.TestCase):
    def run_script(self, use_environment, code=0, protected=False):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "monitor.sh"
            script.write_text("exec python3 -u - <<'PY'\n"
                              "import os, signal, time\n"
                              "stop = False\n"
                              "def interrupt(*_):\n"
                              "    global stop\n"
                              "    stop = True\n"
                              "signal.signal(signal.SIGINT, interrupt)\n"
                              "print('READY', flush=True)\n"
                              "while not stop: time.sleep(.01)\n"
                              "time.sleep(.1)\n"
                              "print('PNG_EXPORT_FINISHED', flush=True)\n" +
                              ("signal.signal(signal.SIGINT, signal.SIG_DFL)\nos.kill(os.getpid(), signal.SIGINT)\n" if code < 0 else f"raise SystemExit({code})\n") + "PY\n", encoding="utf-8")
            settings = dict(DEFAULTS, environment="", domain_id="")
            options = {"protect_interrupt": True} if protected else {}
            if protected:
                options["exit_status_path"] = str(Path(directory) / ".navdesk_exit_status")
            command = shell_command("bash " + shlex.quote(str(script)), settings, use_environment, **options)
            pid, terminal = pty.fork()
            if pid == 0:
                os.execl("/bin/bash", "bash", "-c", command)
            output, interrupted, reaped = b"", False, False
            deadline = time.monotonic() + 15
            try:
                while time.monotonic() < deadline:
                    if select.select([terminal], [], [], .05)[0]:
                        try:
                            chunk = os.read(terminal, 32768)
                        except OSError as error:
                            if error.errno != errno.EIO:
                                raise
                            chunk = b""
                        output += chunk
                    if b"READY" in output and not interrupted:
                        os.write(terminal, b"\x03")
                        interrupted = True
                    ended, status = os.waitpid(pid, os.WNOHANG)
                    if ended:
                        reaped = True
                        code = os.waitstatus_to_exitcode(status)
                        if protected:
                            self.assertEqual(Path(options["exit_status_path"]).read_text().strip(), str(code))
                            self.assertFalse(Path(options["exit_status_path"] + ".tmp").exists())
                        return code, output.decode("utf-8", "replace")
                self.fail("Script did not finish after Ctrl+C: " + repr(output))
            finally:
                os.close(terminal)
                if not reaped:
                    try:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                    except ProcessLookupError:
                        pass

    def test_reproduces_old_wrapper_losing_exit_code_after_export(self):
        code, output = self.run_script(True, -1)
        self.assertIn("PNG_EXPORT_FINISHED", output)
        self.assertEqual(code, -signal.SIGINT, output)

    def test_protected_wrapper_waits_for_export_and_preserves_real_exit_codes(self):
        for environment in (True, False):
            for expected in (0, 3, -1):
                with self.subTest(environment=environment, expected=expected):
                    code, output = self.run_script(environment, expected, protected=True)
                    self.assertIn("PNG_EXPORT_FINISHED", output)
                    self.assertEqual(code, 130 if expected < 0 else expected, output)


if __name__ == "__main__":
    unittest.main()
