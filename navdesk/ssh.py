import base64
import hashlib
import hmac
import os
import posixpath
import stat
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import paramiko


TRANSFER_WINDOW_SIZE = 8 * 1024 * 1024
TRANSFER_PREFETCH_REQUESTS = 64
TRANSFER_WORKERS = 4
TRANSFER_PROGRESS_INTERVAL = 0.1


def open_transfer_sftp(client):
    if isinstance(client, paramiko.SSHClient):
        sftp = paramiko.SFTPClient.from_transport(client.get_transport(), window_size=TRANSFER_WINDOW_SIZE)
    else:
        sftp = client.open_sftp()
    sftp.get_channel().settimeout(20)
    return sftp


def fingerprint(key):
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


class UntrustedHost(paramiko.SSHException):
    def __init__(self, hostname, key):
        self.hostname = hostname
        self.key = key
        super().__init__(f"尚未信任主机 {hostname}")


class VerifyHost(paramiko.MissingHostKeyPolicy):
    def __init__(self, expected=None):
        self.expected = expected

    def missing_host_key(self, client, hostname, key):
        if not self.expected:
            raise UntrustedHost(hostname, key)
        if fingerprint(key) != self.expected:
            raise paramiko.SSHException("主机指纹在确认后发生变化，已拒绝连接")
        client.get_host_keys().add(hostname, key.get_name(), key)


def _host_matches(name, hostname):
    if name == hostname:
        return True
    if name.startswith("|1|"):
        return hmac.compare_digest(paramiko.HostKeys.hash_host(hostname, name), name)
    return False


def _save_host_key(path, hostname, key):
    path = Path(path)
    lines = []
    if path.exists():
        with path.open(encoding="utf-8", newline="") as source:
            for number, line in enumerate(source, 1):
                entry = None if not line.strip() or line.lstrip().startswith("#") else paramiko.hostkeys.HostKeyEntry.from_line(line, number)
                if entry and any(_host_matches(name, hostname) for name in entry.hostnames):
                    entry.hostnames = [name for name in entry.hostnames if not _host_matches(name, hostname)]
                    if entry.hostnames:
                        lines.append(entry.to_line())
                else:
                    lines.append(line)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"
    lines.append(paramiko.hostkeys.HostKeyEntry([hostname], key).to_line())
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".known-hosts-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.writelines(lines)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def connect_client(settings, password, known_hosts, approved=None, on_host_key_change=None):
    if not settings["host"].strip() or not settings["username"].strip():
        raise ValueError("请填写主机地址和用户名")
    if settings["auth"] == "key" and not Path(settings["private_key"]).is_file():
        raise ValueError("请选择有效的 SSH 私钥文件")
    system_hosts = Path.home() / ".ssh" / "known_hosts"
    system = paramiko.HostKeys(str(system_hosts)) if system_hosts.is_file() else paramiko.HostKeys()
    saved = paramiko.HostKeys(str(known_hosts)) if Path(known_hosts).exists() else paramiko.HostKeys()
    hostname = settings["host"].strip()
    identity = hostname if settings["port"] == 22 else f"[{hostname}]:{settings['port']}"
    trusted = saved.lookup(identity) or system.lookup(identity)

    def new_client(keys):
        result = paramiko.SSHClient()
        result.set_missing_host_key_policy(VerifyHost(approved))
        if keys:
            for name, key in keys.items():
                result.get_host_keys().add(identity, name, key)
        return result

    options = dict(
        hostname=hostname, port=settings["port"], username=settings["username"].strip(),
        password=password if settings["auth"] == "password" else None,
        key_filename=settings["private_key"] if settings["auth"] == "key" else None,
        passphrase=password if settings["auth"] == "key" else None,
        allow_agent=settings["auth"] == "agent", look_for_keys=settings["auth"] == "agent",
        timeout=10, auth_timeout=15, banner_timeout=10, channel_timeout=15,
    )
    client = new_client(trusted)
    changed = None
    try:
        try:
            client.connect(**options)
        except paramiko.BadHostKeyException as error:
            if approved or not settings.get("auto_update_host_key", True):
                raise
            client.close()
            changed = (fingerprint(error.expected_key), fingerprint(error.key))
            # Retry once, pinned to the newly observed key; a second change is rejected.
            client = new_client({error.key.get_name(): error.key})
            try:
                client.connect(**options)
            except paramiko.BadHostKeyException as repeated:
                raise paramiko.SSHException("重连期间 SSH 主机指纹再次变化，已拒绝连接，请核实主机") from repeated
        if approved or changed:
            _save_host_key(known_hosts, identity, client.get_transport().get_remote_server_key())
        client.get_transport().set_keepalive(15)
        if changed and on_host_key_change:
            on_host_key_change(identity, *changed)
        return client
    except Exception:
        client.close()
        raise


def safe_local_name(name):
    # SFTP names are untrusted and Windows has stricter filename rules than Linux.
    if not name or name in (".", "..") or any(c in name for c in '<>:"/\\|?*\x00') or any(ord(c) < 32 for c in name) or name.endswith((".", " ")):
        raise ValueError(f"无法安全保存远端文件名：{name!r}")
    stem = name.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}:
        raise ValueError(f"Windows 保留文件名：{name}")
    return name


class Cancelled(Exception):
    pass


def check_cancel(cancel):
    if cancel.is_set():
        raise Cancelled("传输已取消")


class _BatchCancel:
    def __init__(self, cancel):
        self.cancel = cancel
        self.failed = threading.Event()

    def is_set(self):
        return self.failed.is_set() or self.cancel.is_set()


class _TransferProgress:
    def __init__(self, files, callback):
        self.total = sum(item[2] for item in files)
        self.callback = callback
        self.lock = threading.Lock()
        self.offsets = {}
        self.done = 0
        self.next_update = 0

    def update(self, index, current, path, force=False):
        with self.lock:
            previous = self.offsets.get(index, 0)
            current = max(previous, current)
            self.done += current - previous
            self.offsets[index] = current
            now = time.monotonic()
            if force or now >= self.next_update:
                self.callback(self.done, self.total, path)
                self.next_update = now + TRANSFER_PROGRESS_INTERVAL


def _transfer_batch(sftp, files, cancel, transfer_file, sftp_factory):
    if not sftp_factory or len(files) < 2:
        for index, item in enumerate(files):
            check_cancel(cancel)
            transfer_file(sftp, index, item, cancel)
        return
    channels = [sftp]
    batch_cancel = _BatchCancel(cancel)
    items = iter(enumerate(files))
    item_lock = threading.Lock()

    def worker(channel):
        try:
            while True:
                check_cancel(batch_cancel)
                with item_lock:
                    item = next(items, None)
                if item is None:
                    return
                transfer_file(channel, *item, batch_cancel)
        except Exception:
            batch_cancel.failed.set()
            raise

    try:
        for _ in range(min(TRANSFER_WORKERS, len(files)) - 1):
            check_cancel(cancel)
            try:
                channel = sftp_factory()
                if any(channel is existing for existing in channels):
                    break
                channels.append(channel)
            except (OSError, EOFError, paramiko.SSHException):
                # Devices with a low SSH channel limit can still use opened channels.
                break
        if len(channels) == 1:
            for index, item in enumerate(files):
                check_cancel(cancel)
                transfer_file(sftp, index, item, cancel)
            return
        errors = []
        with ThreadPoolExecutor(max_workers=len(channels), thread_name_prefix="sftp-file") as pool:
            futures = [pool.submit(worker, channel) for channel in channels]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
        if errors:
            raise next((error for error in errors if not isinstance(error, Cancelled)), errors[0])
    finally:
        for channel in channels[1:]:
            channel.close()


def remote_manifest(sftp, source, cancel):
    files, directories = [], []
    def visit(remote, relative, depth, info=None):
        check_cancel(cancel)
        if depth > 80:
            raise ValueError("远端目录层级过深")
        if info is None or info.st_mode is None or (stat.S_ISREG(info.st_mode) and info.st_size is None):
            info = sftp.lstat(remote)
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"不下载符号链接：{remote}")
        if stat.S_ISDIR(info.st_mode):
            directories.append(relative)
            for item in sftp.listdir_attr(remote):
                name = safe_local_name(item.filename)
                visit(posixpath.join(remote, name), relative / name, depth + 1, item)
        elif stat.S_ISREG(info.st_mode):
            files.append((remote, relative, info.st_size))
        else:
            raise ValueError(f"不支持的远端文件类型：{remote}")
    name = safe_local_name(posixpath.basename(source.rstrip("/")))
    visit(source, Path(name), 0)
    # Linux can contain a.txt and A.txt; Windows cannot safely represent both.
    names = [str(item).casefold() for item in directories] + [str(item[1]).casefold() for item in files]
    if len(names) != len(set(names)):
        raise ValueError("远端目录包含 Windows 无法区分的大小写同名文件")
    return files, directories


def _download_file(sftp, remote, partial, size, callback):
    if not isinstance(sftp, paramiko.SFTPClient):
        sftp.get(remote, str(partial), callback=callback, max_concurrent_prefetch_requests=TRANSFER_PREFETCH_REQUESTS)
        return
    info = sftp.stat(remote)
    if info.st_size != size or info.st_mode is not None and not stat.S_ISREG(info.st_mode):
        raise OSError(f"远端文件类型或大小在传输前发生变化：{remote}")
    with sftp.open(remote, "rb") as source, partial.open("xb", buffering=1024 * 1024) as destination:
        offset = 0
        while offset < size:
            chunks = [(position, min(32768, size - position))
                      for position in range(offset, min(size, offset + TRANSFER_PREFETCH_REQUESTS * 32768), 32768)]
            # Finite readv batches bound memory and never leave a whole-file prefetch thread waiting after cancellation.
            blocks = list(source.readv(chunks, max_concurrent_prefetch_requests=TRANSFER_PREFETCH_REQUESTS))
            for (_, length), block in zip(chunks, blocks, strict=True):
                if len(block) != length:
                    raise OSError(f"远端文件读取不完整，未保存：{remote}")
                destination.write(block)
                offset += len(block)
                callback(offset, size)
        if sftp.stat(remote).st_size != size:
            raise OSError(f"远端文件大小在传输期间发生变化，未保存：{remote}")


def download(sftp, source, destination, cancel, progress, sftp_factory=None):
    destination = Path(destination).resolve()
    files, directories = remote_manifest(sftp, source, cancel)
    tracker = _TransferProgress(files, progress)
    # Never overwrite existing local data, including through parent symlinks.
    for relative in directories + [relative for _, relative, _ in files]:
        target = destination / relative
        if not target.resolve().is_relative_to(destination) or target.exists() or target.is_symlink():
            raise ValueError(f"本地目标已存在或路径不安全：{target}；请选择一个新的下载目录")
    for relative in directories:
        check_cancel(cancel)
        (destination / relative).mkdir(parents=True, exist_ok=False)
    def transfer_file(channel, index, item, file_cancel):
        remote, relative, size = item
        check_cancel(file_cancel)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".navdesk-" + uuid.uuid4().hex + ".part")
        try:
            def callback(current, _total):
                check_cancel(file_cancel)
                tracker.update(index, min(current, size), remote)
                check_cancel(file_cancel)
            _download_file(channel, remote, partial, size, callback)
            check_cancel(file_cancel)
            if partial.stat().st_size != size:
                raise OSError(f"远端文件大小在传输期间发生变化，未保存：{remote}")
            # rename on Windows refuses to replace an existing destination.
            partial.rename(target)
        finally:
            partial.unlink(missing_ok=True)
        tracker.update(index, size, remote)
    _transfer_batch(sftp, files, cancel, transfer_file, sftp_factory)
    check_cancel(cancel)
    tracker.update(-1, 0, source, force=True)
    return str(destination / safe_local_name(posixpath.basename(source.rstrip("/"))))


def remote_exists(sftp, path):
    try:
        sftp.lstat(path)
        return True
    except OSError as error:
        if error.errno == 2:
            return False
        raise


def _delete_signature(info):
    return tuple(getattr(info, key, None) for key in ("st_mode", "st_size", "st_mtime", "st_uid", "st_gid"))


def _delete_parent(sftp, path):
    parent = posixpath.dirname(path)
    if sftp.normalize(parent) != parent:
        raise ValueError("不通过符号链接删除远端文件，请选择真实目录")


def remote_delete_plan(sftp, source, cancel):
    if not source.startswith("/") or source.startswith("//") or source != posixpath.normpath(source) or source == "/" or "\x00" in source or any(ord(char) < 32 for char in source):
        raise ValueError("远端删除路径必须是安全的绝对路径，不能删除根目录")
    entries = []
    counts = {"files": 0, "directories": 0, "links": 0}
    def visit(path, depth):
        check_cancel(cancel)
        if depth > 80 or sum(counts.values()) >= 10000:
            raise ValueError("待删除目录过深或超过 10000 项，请分批删除")
        _delete_parent(sftp, path)
        info = sftp.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            kind = "directories"
        elif stat.S_ISREG(info.st_mode):
            kind = "files"
        elif stat.S_ISLNK(info.st_mode):
            kind = "links"
        else:
            raise ValueError(f"不删除特殊类型的远端文件：{path}")
        counts[kind] += 1
        if kind == "directories":
            for item in sorted(sftp.listdir_attr(path), key=lambda item: item.filename):
                name = item.filename
                if not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name or any(ord(char) < 32 for char in name):
                    raise ValueError("待删除目录包含不安全的文件名")
                visit(posixpath.join(path, name), depth + 1)
        entries.append((path, kind, _delete_signature(info)))
    visit(source, 0)
    return {"path": source, "entries": entries, **counts}


def delete_remote_plan(sftp, plan, cancel, progress):
    # Recheck the complete tree before the first mutation; never follow links.
    if remote_delete_plan(sftp, plan["path"], cancel) != plan:
        raise ValueError("远端文件或目录在确认后发生变化，请刷新后重新确认删除")
    total = len(plan["entries"])
    for done, (path, kind, signature) in enumerate(plan["entries"], 1):
        check_cancel(cancel)
        _delete_parent(sftp, path)
        current = sftp.lstat(path)
        if kind == "directories":
            if not stat.S_ISDIR(current.st_mode) or current.st_mode != signature[0]:
                raise ValueError("远端目录在删除过程中发生变化，已停止")
            sftp.rmdir(path)
        else:
            if _delete_signature(current) != signature:
                raise ValueError("远端文件在删除过程中发生变化，已停止")
            sftp.remove(path)
        progress(done, total, path)
    return plan["path"]


def mkdir_remote(sftp, path, known=None):
    if path == "/" or known is not None and path in known:
        return
    try:
        info = sftp.lstat(path)
    except OSError as error:
        if error.errno != 2:
            raise
        info = None
    if info is not None:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"远端不是目录：{path}")
        if known is not None:
            known.add(path)
        return
    mkdir_remote(sftp, posixpath.dirname(path), known)
    sftp.mkdir(path)
    if known is not None:
        known.add(path)


def local_manifest(source):
    source = Path(source)
    if not source.exists() or source.is_symlink() or source.is_junction():
        raise ValueError("本地路径不存在，或是符号链接/目录联接")
    files, directories = [], []
    def visit(path, relative, depth):
        if depth > 80 or path.is_symlink() or path.is_junction():
            raise ValueError(f"不上传链接或过深的目录：{path}")
        if path.is_dir():
            directories.append(relative)
            for child in path.iterdir():
                visit(child, relative / child.name, depth + 1)
        elif path.is_file():
            files.append((path, relative, path.stat().st_size))
        else:
            raise ValueError(f"不支持的本地文件类型：{path}")
    visit(source, Path(source.name), 0)
    return files, directories


def upload(sftp, sources, destination, cancel, progress, sftp_factory=None):
    files, directories = [], []
    for source in sources:
        check_cancel(cancel)
        part_files, part_dirs = local_manifest(source)
        files.extend(part_files)
        directories.extend(part_dirs)
    names = [str(item) for item in directories] + [str(item[1]) for item in files]
    if len(names) != len(set(names)):
        raise ValueError("多个上传来源包含同名文件或目录")
    targets = [(source, posixpath.join(destination, relative.as_posix()), size) for source, relative, size in files]
    required = {destination, *(posixpath.join(destination, relative.as_posix()) for relative in directories),
                *(posixpath.dirname(remote) for _, remote, _ in targets)}
    known, missing = {"/"}, set()
    # Check each directory once, and list each existing target parent once.
    for remote in sorted(required, key=lambda path: (path.count("/"), path)):
        check_cancel(cancel)
        if any(remote.startswith(parent.rstrip("/") + "/") for parent in missing):
            missing.add(remote)
            continue
        try:
            info = sftp.lstat(remote)
        except OSError as error:
            if error.errno != 2:
                raise
            missing.add(remote)
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"远端目录冲突：{remote}")
        known.add(remote)
    parents = {}
    for _, remote, _ in targets:
        parent = posixpath.dirname(remote)
        if parent in missing:
            continue
        if parent not in parents:
            check_cancel(cancel)
            parents[parent] = {item.filename for item in sftp.listdir_attr(parent)}
        if posixpath.basename(remote) in parents[parent]:
            raise ValueError(f"远端文件已存在，未覆盖：{remote}")
    tracker = _TransferProgress(targets, progress)
    for remote in sorted(required, key=lambda path: (path.count("/"), path)):
        check_cancel(cancel)
        mkdir_remote(sftp, remote, known)

    def transfer_file(channel, index, item, file_cancel):
        source, remote, size = item
        check_cancel(file_cancel)
        partial = remote + ".navdesk-" + uuid.uuid4().hex + ".part"
        try:
            def callback(current, _total):
                check_cancel(file_cancel)
                tracker.update(index, min(current, size), remote)
                check_cancel(file_cancel)
            channel.put(str(source), partial, callback=callback, confirm=True)
            if source.stat().st_size != size:
                raise OSError(f"本地文件大小在传输期间发生变化，未上传：{source}")
            channel.chmod(partial, 0o755 if source.suffix == ".sh" else 0o644)
            check_cancel(file_cancel)
            channel.rename(partial, remote)
        finally:
            if remote_exists(channel, partial):
                channel.remove(partial)
        tracker.update(index, size, remote)
    _transfer_batch(sftp, targets, cancel, transfer_file, sftp_factory)
    check_cancel(cancel)
    tracker.update(-1, 0, destination, force=True)
    return destination
