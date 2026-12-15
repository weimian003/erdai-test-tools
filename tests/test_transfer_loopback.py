import hashlib
from pathlib import Path
import tempfile
import threading
import unittest

import paramiko

from navdesk.ssh import Cancelled, download, open_transfer_sftp, upload
from tests.transfer_ssh_fixture import LoopbackSFTP


class TransferLoopbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote"
        self.remote.mkdir()
        self.fixture = LoopbackSFTP(self.remote).__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        self.client = paramiko.SSHClient()
        self.client.get_host_keys().add(f"[127.0.0.1]:{self.fixture.port}", self.fixture.key.get_name(), self.fixture.key)
        self.client.connect("127.0.0.1", port=self.fixture.port, username="test", password="test-only",
                            allow_agent=False, look_for_keys=False)
        self.addCleanup(self.client.close)
        self.cancel = threading.Event()

    def factory(self):
        return open_transfer_sftp(self.client)

    def test_real_parallel_roundtrip_large_file_many_small_files_and_empty_directory(self):
        source = self.root / "source"
        source.mkdir()
        (source / "empty").mkdir()
        for index in range(20):
            (source / f"{index:02d}.bin").write_bytes(bytes([index]) * 4096)
        (source / "large.bag").write_bytes(bytes(range(256)) * (4 * 1024 * 1024 // 256))
        progress = []
        with self.factory() as sftp:
            upload(sftp, [source], "/uploads", self.cancel, lambda *args: progress.append(args), self.factory)
        with self.factory() as sftp:
            downloaded = Path(download(sftp, "/uploads/source", self.root / "local", self.cancel,
                                       lambda *args: progress.append(args), self.factory))
        self.assertTrue((downloaded / "empty").is_dir())
        for file in source.iterdir():
            if file.is_file():
                self.assertEqual(hashlib.sha256(file.read_bytes()).digest(), hashlib.sha256((downloaded / file.name).read_bytes()).digest())
        self.assertFalse(list(self.remote.rglob("*.part")))
        self.assertFalse(list(downloaded.rglob("*.part")))
        with self.factory() as sftp:
            with self.assertRaises(ValueError):
                upload(sftp, [source], "/uploads", self.cancel, lambda *args: None, self.factory)
        self.assertEqual(progress[-1][0], progress[-1][1])
        self.assertTrue(self.client.get_transport().is_active())

    def test_real_cancel_stops_download_and_preserves_connection(self):
        directory = self.remote / "runs"
        directory.mkdir()
        previous_threads = {thread.ident for thread in threading.enumerate() if "_prefetch_thread" in thread.name}
        for index in range(8):
            (directory / f"{index}.bin").write_bytes(b"x" * (4 * 1024 * 1024))
        def stop(*args):
            self.cancel.set()
        with self.factory() as sftp:
            with self.assertRaises(Cancelled):
                download(sftp, "/runs", self.root / "local", self.cancel, stop, self.factory)
        self.assertFalse(list((self.root / "local").rglob("*.part")))
        self.assertTrue(self.client.get_transport().is_active())
        self.assertFalse([thread for thread in threading.enumerate()
                          if "_prefetch_thread" in thread.name and thread.ident not in previous_threads])


if __name__ == "__main__":
    unittest.main()
