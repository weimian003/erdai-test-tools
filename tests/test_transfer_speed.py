import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import paramiko

from navdesk.ssh import (Cancelled, TRANSFER_PREFETCH_REQUESTS, TRANSFER_WINDOW_SIZE,
                         download, open_transfer_sftp, remote_manifest, upload)
from tests.test_core import FakeSFTP


class Channel(FakeSFTP):
    def __init__(self, store):
        self.store = store
        self.entries = store.entries
        self.closed = False
        self.busy = threading.Lock()

    def lstat(self, path):
        with self.store.lock:
            self.store.stats.append(path)
        return super().lstat(path)

    def listdir_attr(self, path):
        with self.store.lock:
            self.store.listings.append(path)
        prefix = path.rstrip("/") + "/"
        return [SimpleNamespace(filename=name[len(prefix):], st_mode=mode, st_size=len(content), st_mtime=0)
                for name, (mode, content) in list(self.entries.items())
                if name.startswith(prefix) and name[len(prefix):] and "/" not in name[len(prefix):]]

    def _transfer(self, callback, data, target, writing):
        if not self.busy.acquire(blocking=False):
            raise RuntimeError("An SFTP channel was shared by simultaneous transfers")
        try:
            with self.store.lock:
                self.store.active += 1
                self.store.peak = max(self.store.peak, self.store.active)
            time.sleep(.015)
            if str(target).endswith(self.store.failure) and self.store.failure:
                raise OSError("injected transfer failure")
            if self.store.on_transfer:
                self.store.on_transfer()
            if writing:
                self.entries[target] = (stat.S_IFREG | 0o644, data)
            else:
                Path(target).write_bytes(data)
            if callback:
                for current in range(1, len(data) + 1):
                    callback(current, len(data))
                if not data:
                    callback(0, 0)
        finally:
            with self.store.lock:
                self.store.active -= 1
            self.busy.release()

    def get(self, remote, local, callback=None, **kwargs):
        self.store.prefetch.append(kwargs.get("max_concurrent_prefetch_requests"))
        self._transfer(callback, self.entries[remote][1], local, False)

    def put(self, local, remote, callback=None, **kwargs):
        self._transfer(callback, Path(local).read_bytes(), remote, True)

    def close(self):
        self.closed = True


class Store:
    def __init__(self):
        self.entries = {"/": (stat.S_IFDIR | 0o755, b""), "/runs": (stat.S_IFDIR | 0o755, b"")}
        self.entries.update({f"/runs/{index:02d}.bin": (stat.S_IFREG | 0o644, bytes([index]) * 128) for index in range(12)})
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.channels = []
        self.stats, self.listings, self.prefetch = [], [], []
        self.failure = ""
        self.on_transfer = None

    def open(self):
        channel = Channel(self)
        self.channels.append(channel)
        return channel


class TransferSpeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store()
        self.sftp = self.store.open()
        self.cancel = threading.Event()
        self.progress = []

    def report(self, *values):
        self.progress.append(values)

    def test_manifest_reuses_directory_attributes(self):
        files, directories = remote_manifest(self.sftp, "/runs", self.cancel)
        self.assertEqual(len(files), 12)
        self.assertEqual(len(directories), 1)
        self.assertEqual(self.store.stats, ["/runs"])
        self.assertEqual(self.store.listings, ["/runs"])

    def test_parallel_download_uses_dedicated_channels_and_preserves_all_bytes(self):
        download(self.sftp, "/runs", self.root, self.cancel, self.report, self.store.open)
        self.assertGreater(self.store.peak, 1)
        self.assertLessEqual(self.store.peak, 4)
        self.assertEqual(len(self.store.channels), 4)
        self.assertTrue(all(channel.closed for channel in self.store.channels[1:]))
        self.assertFalse(self.sftp.closed)
        for index in range(12):
            self.assertEqual((self.root / f"runs/{index:02d}.bin").read_bytes(), bytes([index]) * 128)
        self.assertEqual(set(self.store.prefetch), {TRANSFER_PREFETCH_REQUESTS})
        self.assertEqual(self.progress[-1][:2], (12 * 128, 12 * 128))
        self.assertEqual([item[0] for item in self.progress], sorted(item[0] for item in self.progress))
        self.assertLess(len(self.progress), 30, "Progress callbacks must be coalesced")

    def test_parallel_upload_lists_existing_parent_once_and_caches_directories(self):
        folder = self.root / "upload"
        folder.mkdir()
        self.store.entries.update({"/uploads": (stat.S_IFDIR | 0o755, b""), "/uploads/upload": (stat.S_IFDIR | 0o755, b"")})
        for index in range(12):
            (folder / f"{index:02d}.bin").write_bytes(bytes([index]) * 128)
        upload(self.sftp, [folder], "/uploads", self.cancel, self.report, self.store.open)
        self.assertGreater(self.store.peak, 1)
        self.assertEqual(self.store.listings.count("/uploads/upload"), 1)
        self.assertEqual(self.store.stats.count("/uploads/upload"), 1)
        self.assertEqual(self.progress[-1][:2], (12 * 128, 12 * 128))
        self.assertTrue(all(channel.closed for channel in self.store.channels[1:]))
        for index in range(12):
            self.assertEqual(self.store.entries[f"/uploads/upload/{index:02d}.bin"][1], bytes([index]) * 128)
        self.assertFalse(any(name.endswith(".part") for name in self.store.entries))

    def test_parallel_cancel_cleans_partials_without_touching_other_jobs(self):
        self.store.on_transfer = self.cancel.set
        with self.assertRaises(Cancelled):
            download(self.sftp, "/runs", self.root, self.cancel, self.report, self.store.open)
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertTrue(all(channel.closed for channel in self.store.channels[1:]))
        self.assertFalse(self.sftp.closed)

    def test_parallel_failure_cleans_all_active_upload_partials(self):
        folder = self.root / "upload"
        folder.mkdir()
        for index in range(12):
            (folder / f"{index:02d}.bin").write_bytes(bytes([index]) * 128)
        self.store.on_transfer = Mock(side_effect=OSError("injected transfer failure"))
        with self.assertRaisesRegex(OSError, "injected"):
            upload(self.sftp, [folder], "/uploads", self.cancel, self.report, self.store.open)
        self.assertFalse(self.cancel.is_set(), "Internal failure must not cancel unrelated work")
        self.assertTrue(all(channel.closed for channel in self.store.channels[1:]))
        self.assertFalse(any(name.endswith(".part") for name in self.store.entries))

    def test_channel_limit_falls_back_to_serial_download(self):
        with patch.object(self.store, "open", side_effect=paramiko.SSHException("channel limit")):
            download(self.sftp, "/runs", self.root, self.cancel, self.report, self.store.open)
        self.assertEqual(self.store.peak, 1)
        self.assertEqual(len(list((self.root / "runs").glob("*.bin"))), 12)

    def test_preflight_failure_never_opens_workers_or_writes(self):
        (self.root / "runs").mkdir()
        with self.assertRaises(ValueError):
            download(self.sftp, "/runs", self.root, self.cancel, self.report, self.store.open)
        self.assertEqual(len(self.store.channels), 1)
        self.assertEqual(self.store.peak, 0)
        source = self.root / "exists.txt"
        source.write_bytes(b"original")
        self.store.entries["/runs/exists.txt"] = (stat.S_IFREG | 0o644, b"keep")
        with self.assertRaises(ValueError):
            upload(self.sftp, [source], "/runs", self.cancel, self.report, self.store.open)
        self.assertEqual(self.store.entries["/runs/exists.txt"][1], b"keep")

    def test_changed_download_size_is_not_published(self):
        self.store.entries["/runs/00.bin"] = (stat.S_IFREG | 0o644, b"first")
        self.store.on_transfer = lambda: self.store.entries.update({"/runs/00.bin": (stat.S_IFREG | 0o644, b"changed")})
        with patch.object(self.sftp, "get", side_effect=lambda remote, local, **kwargs: Path(local).write_bytes(b"changed")):
            with self.assertRaisesRegex(OSError, "大小"):
                download(self.sftp, "/runs/00.bin", self.root, self.cancel, self.report)
        self.assertFalse((self.root / "00.bin").exists())
        self.assertFalse(list(self.root.glob("*.part")))

    def test_real_client_uses_larger_window_without_new_authentication(self):
        client = Mock(spec=paramiko.SSHClient)
        with patch.object(paramiko.SFTPClient, "from_transport") as open_channel:
            channel = open_transfer_sftp(client)
        open_channel.assert_called_once_with(client.get_transport(), window_size=TRANSFER_WINDOW_SIZE)
        channel.get_channel().settimeout.assert_called_once_with(20)
        client.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
