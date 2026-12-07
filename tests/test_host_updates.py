import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

from navdesk.config import DEFAULTS, Settings
from navdesk.ssh import UntrustedHost, _save_host_key, connect_client, fingerprint


class AuthenticationServer(paramiko.ServerInterface):
    def __init__(self, attempts):
        self.attempts = attempts

    def check_auth_password(self, username, password):
        self.attempts.append((username, password))
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("test", "test-only") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"


class HostUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old, cls.new, cls.third = (paramiko.RSAKey.generate(2048) for _ in range(3))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.known = self.root / "known_hosts"

    def server(self, keys):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.settimeout(.2)
        transports, workers, attempts = [], [], []
        stopped = threading.Event()
        def serve(connection, key):
            transport = paramiko.Transport(connection)
            transports.append(transport)
            try:
                transport.add_server_key(key)
                transport.start_server(server=AuthenticationServer(attempts))
                stopped.wait(15)
            except (OSError, EOFError, paramiko.SSHException):
                pass
            finally:
                transport.close()
        def accept():
            for key in keys:
                while not stopped.is_set():
                    try:
                        connection, _ = listener.accept()
                        thread = threading.Thread(target=serve, args=(connection, key), daemon=True)
                        workers.append(thread)
                        thread.start()
                        break
                    except socket.timeout:
                        pass
                    except OSError:
                        return
        accepting = threading.Thread(target=accept, daemon=True)
        accepting.start()
        def cleanup():
            stopped.set()
            listener.close()
            for transport in transports:
                transport.close()
            accepting.join(2)
            for worker in workers:
                worker.join(2)
        self.addCleanup(cleanup)
        port = listener.getsockname()[1]
        return {**DEFAULTS, "host": "127.0.0.1", "port": port, "username": "test", "auth": "password"}, f"[127.0.0.1]:{port}", attempts

    def seed(self, host, key):
        keys = paramiko.HostKeys()
        keys.add(host, key.get_name(), key)
        keys.add("other-device", self.third.get_name(), self.third)
        keys.save(str(self.known))

    def test_changed_saved_key_is_updated_after_authenticated_retry(self):
        settings, identity, attempts = self.server([self.new, self.new])
        self.seed(identity, self.old)
        change = Mock()
        client = connect_client(settings, "test-only", self.known, on_host_key_change=change)
        self.addCleanup(client.close)
        self.assertTrue(paramiko.HostKeys(str(self.known)).check(identity, self.new))
        self.assertTrue(paramiko.HostKeys(str(self.known)).check("other-device", self.third))
        self.assertEqual(attempts, [("test", "test-only")])
        change.assert_called_once_with(identity, fingerprint(self.old), fingerprint(self.new))

    def test_strict_option_does_not_modify_keys_or_attempt_authentication(self):
        settings, identity, attempts = self.server([self.new])
        self.seed(identity, self.old)
        before = self.known.read_bytes()
        with self.assertRaises(paramiko.BadHostKeyException):
            connect_client({**settings, "auto_update_host_key": False}, "test-only", self.known)
        self.assertEqual(self.known.read_bytes(), before)
        self.assertEqual(attempts, [])

    def test_failed_authentication_does_not_persist_new_key(self):
        settings, identity, _ = self.server([self.new, self.new])
        self.seed(identity, self.old)
        before = self.known.read_bytes()
        change = Mock()
        with self.assertRaises(paramiko.AuthenticationException):
            connect_client(settings, "incorrect", self.known, on_host_key_change=change)
        self.assertEqual(self.known.read_bytes(), before)
        change.assert_not_called()

    def test_second_change_is_rejected_without_loop_or_persistence(self):
        settings, identity, attempts = self.server([self.new, self.third])
        self.seed(identity, self.old)
        before = self.known.read_bytes()
        with self.assertRaisesRegex(paramiko.SSHException, "再次变化"):
            connect_client(settings, "test-only", self.known)
        self.assertEqual(self.known.read_bytes(), before)
        self.assertEqual(attempts, [])

    def test_first_connection_still_requires_trust(self):
        settings, _, attempts = self.server([self.new])
        with self.assertRaises(UntrustedHost):
            connect_client(settings, "test-only", self.known)
        self.assertFalse(self.known.exists())
        self.assertEqual(attempts, [])

    def test_application_override_takes_precedence_without_editing_system_keys(self):
        settings, identity, _ = self.server([self.new, self.new, self.new])
        home = self.root / "home"
        system = home / ".ssh" / "known_hosts"
        system.parent.mkdir(parents=True)
        keys = paramiko.HostKeys()
        keys.add(identity, self.old.get_name(), self.old)
        keys.save(str(system))
        before = system.read_bytes()
        change = Mock()
        with patch("navdesk.ssh.Path.home", return_value=home):
            client = connect_client(settings, "test-only", self.known, on_host_key_change=change)
            client.close()
            client = connect_client(settings, "test-only", self.known, on_host_key_change=change)
            self.addCleanup(client.close)
        self.assertEqual(system.read_bytes(), before)
        self.assertTrue(paramiko.HostKeys(str(self.known)).check(identity, self.new))
        self.assertEqual(change.call_count, 1)

    def test_save_preserves_aliases_comments_hashes_and_other_ports(self):
        identity = "[device]:2222"
        hashed = paramiko.HostKeys.hash_host(identity)
        other_port = "[device]:22"
        self.known.write_text("# retained comment\n" + paramiko.hostkeys.HostKeyEntry([identity, "alias-device"], self.old).to_line()
                              + paramiko.hostkeys.HostKeyEntry([hashed], self.old).to_line()
                              + paramiko.hostkeys.HostKeyEntry([other_port], self.third).to_line(), encoding="utf-8")
        _save_host_key(self.known, identity, self.new)
        keys = paramiko.HostKeys(str(self.known))
        self.assertTrue(keys.check(identity, self.new))
        self.assertTrue(keys.check("alias-device", self.old))
        self.assertTrue(keys.check(other_port, self.third))
        self.assertIn("# retained comment", self.known.read_text(encoding="utf-8"))
        self.assertNotIn(hashed, self.known.read_text(encoding="utf-8"))
        self.assertFalse(list(self.root.glob(".known-hosts-*.tmp")))

    def test_legacy_settings_enable_update_without_overwriting_existing_config(self):
        path = self.root / "settings.json"
        path.write_text('{"label":"original"}', encoding="utf-8")
        settings = Settings(self.root)
        self.assertTrue(settings.value["auto_update_host_key"])
        self.assertEqual(path.read_text(encoding="utf-8"), '{"label":"original"}')
        with self.assertRaises(ValueError):
            settings.validated({"auto_update_host_key": "yes"})


if __name__ == "__main__":
    unittest.main()
