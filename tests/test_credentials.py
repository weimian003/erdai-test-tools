import copy
import json
import sys
import tempfile
import unittest
import uuid
from unittest.mock import Mock, patch

import paramiko

from navdesk.api import DesktopApi
from navdesk.config import DEFAULTS, Settings
from navdesk.credentials import CredentialStore, target


class PasswordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.api = DesktopApi(self.directory.name)
        self.store = Mock()
        self.store.get.return_value = "saved-secret"
        self.api._credentials = self.store
        self.settings = dict(DEFAULTS, host="fixture.local", username="test", remember_password=True)
        self.client = Mock()
        self.client.get_transport.return_value.get_remote_server_key.return_value = paramiko.RSAKey.generate(1024)

    def tearDown(self):
        self.directory.cleanup()

    def test_reuses_saved_password_when_field_is_empty(self):
        with patch("navdesk.api.connect_client", return_value=self.client) as connect:
            self.assertTrue(self.api.connect(self.settings)["ok"])
            self.assertEqual(connect.call_args.args[1], "saved-secret")
        self.store.set.assert_called_once_with(self.settings, "saved-secret")
        self.assertNotIn("saved-secret", self.api._log_path.read_text(encoding="utf8"))
        self.assertNotIn("saved-secret", self.api._settings.path.read_text(encoding="utf8"))
        self.assertNotIn("saved-secret", json.dumps(self.api.bootstrap(), ensure_ascii=False))
        self.assertEqual(self.api.password_status(self.settings)["data"], {"saved": True})

    def test_new_password_replaces_saved_only_after_success(self):
        with patch("navdesk.api.connect_client", return_value=self.client):
            self.api.connect(self.settings, "new-secret")
        self.store.get.assert_not_called()
        self.store.set.assert_called_once_with(self.settings, "new-secret")

    def test_authentication_failure_does_not_save_password(self):
        with patch("navdesk.api.connect_client", side_effect=paramiko.AuthenticationException()):
            self.assertFalse(self.api.connect(self.settings, "bad-secret")["ok"])
        self.store.set.assert_not_called()
        self.assertNotIn("bad-secret", self.api._log_path.read_text(encoding="utf8"))

    def test_unchecking_and_saving_deletes_current_credential(self):
        settings = dict(self.settings, remember_password=False)
        self.assertTrue(self.api.save_settings(settings)["ok"])
        self.store.delete.assert_called_once_with(settings)
        self.assertEqual(self.api.password_status(settings)["data"], {"saved": False})
        self.store.get.assert_not_called()

    def test_default_and_validation_do_not_allow_plaintext_config(self):
        self.assertFalse(DEFAULTS["remember_password"])
        saved = self.api._settings.save({"password": "must-not-save"})
        self.assertNotIn("password", saved)
        with self.assertRaises(ValueError):
            self.api._settings.validated({"remember_password": "yes"})

    def test_store_failure_does_not_undo_successful_connection(self):
        self.store.set.side_effect = OSError("vault unavailable")
        with patch("navdesk.api.connect_client", return_value=self.client):
            result = self.api.connect(self.settings, "new-secret")
        self.assertTrue(result["ok"])
        self.assertIn("密码保存设置未完成", result["data"]["warning"])
        self.assertEqual(self.api._connection["status"], "connected")

    def test_key_passphrase_is_not_saved(self):
        settings = dict(self.settings, auth="key")
        with patch("navdesk.api.connect_client", return_value=self.client):
            self.api.connect(settings, "key-secret")
        self.store.set.assert_not_called()
        self.store.get.assert_not_called()
        self.assertIsNone(self.api._ssh_password)

    def test_monitor_password_is_session_only_and_cleared_on_disconnect(self):
        settings = dict(self.settings, remember_password=False)
        with patch("navdesk.api.connect_client", return_value=self.client):
            self.assertTrue(self.api.connect(settings, "session-secret")["ok"])
        self.assertEqual(self.api._ssh_password, "session-secret")
        self.assertNotIn("session-secret", json.dumps(self.api.poll()))
        self.assertTrue(self.api.disconnect()["ok"])
        self.assertIsNone(self.api._ssh_password)

    def test_monitor_password_is_cleared_on_failed_reconnect_and_connection_loss(self):
        self.api._ssh_password = "old-secret"
        with patch("navdesk.api.connect_client", side_effect=paramiko.AuthenticationException()):
            self.assertFalse(self.api.connect(self.settings, "bad-secret")["ok"])
        self.assertIsNone(self.api._ssh_password)
        self.api._client = self.client
        self.api._ssh_password = "session-secret"
        self.client.get_transport.return_value.is_active.return_value = False
        self.api.poll()
        self.assertIsNone(self.api._ssh_password)

    def test_identity_is_normalized_and_separated(self):
        self.assertEqual(target(self.settings), target(dict(self.settings, host=" FIXTURE.LOCAL ")))
        for changed in [dict(self.settings, port=2222), dict(self.settings, username="other"), dict(self.settings, host="other")]:
            self.assertNotEqual(target(self.settings), target(changed))
        self.assertNotEqual(target(dict(self.settings, host="a:22", port=3, username="x")),
                            target(dict(self.settings, host="a", port=22, username="3:x")))

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager integration")
    def test_real_windows_credential_roundtrip(self):
        store = CredentialStore()
        identity = dict(self.settings, host="qa-" + uuid.uuid4().hex + ".invalid")
        try:
            self.assertIsNone(store.get(identity))
            store.set(identity, "test-only-中文")
            self.assertEqual(store.get(identity), "test-only-中文")
            store.set(identity, "replacement")
            self.assertEqual(store.get(identity), "replacement")
        finally:
            store.delete(identity)
        self.assertIsNone(store.get(identity))


if __name__ == "__main__":
    unittest.main()
