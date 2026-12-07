import base64
import hashlib
import hmac
import os
import posixpath
import stat
import tempfile
import uuid
from pathlib import Path

import paramiko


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


def remote_manifest(sftp, source, cancel):
    files, directories = [], []
    def visit(remote, relative, depth):
        check_cancel(cancel)
        if depth > 80:
            raise ValueError("远端目录层级过深")
        info = sftp.lstat(remote)
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"不下载符号链接：{remote}")
        if stat.S_ISDIR(info.st_mode):
            directories.append(relative)
            for item in sftp.listdir_attr(remote):
                name = safe_local_name(item.filename)
                visit(posixpath.join(remote, name), relative / name, depth + 1)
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


def download(sftp, source, destination, cancel, progress):
    destination = Path(destination).resolve()
    files, directories = remote_manifest(sftp, source, cancel)
    total = sum(size for _, _, size in files)
    # Never overwrite existing local data, including through parent symlinks.
    for relative in directories + [relative for _, relative, _ in files]:
        target = destination / relative
        if not target.resolve().is_relative_to(destination) or target.exists() or target.is_symlink():
            raise ValueError(f"本地目标已存在或路径不安全：{target}；请选择一个新的下载目录")
    done = 0
    for relative in directories:
        check_cancel(cancel)
        (destination / relative).mkdir(parents=True, exist_ok=False)
    for remote, relative, size in files:
        check_cancel(cancel)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".navdesk-" + uuid.uuid4().hex + ".part")
        try:
            def callback(current, _total):
                check_cancel(cancel)
                progress(done + current, total, remote)
            sftp.get(remote, str(partial), callback=callback, max_concurrent_prefetch_requests=16)
            check_cancel(cancel)
            # rename on Windows refuses to replace an existing destination.
            partial.rename(target)
        finally:
            partial.unlink(missing_ok=True)
        done += size
        progress(done, total, remote)
    return str(destination / safe_local_name(posixpath.basename(source.rstrip("/"))))


def remote_exists(sftp, path):
    try:
        sftp.lstat(path)
        return True
    except OSError as error:
        if error.errno == 2:
            return False
        raise


def mkdir_remote(sftp, path):
    if path == "/":
        return
    if remote_exists(sftp, path):
        if not stat.S_ISDIR(sftp.lstat(path).st_mode):
            raise ValueError(f"远端不是目录：{path}")
        return
    mkdir_remote(sftp, posixpath.dirname(path))
    sftp.mkdir(path)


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


def upload(sftp, sources, destination, cancel, progress):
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
    # Preflight the entire batch before writing; renames also refuse overwrite.
    for relative in directories:
        remote = posixpath.join(destination, relative.as_posix())
        if remote_exists(sftp, remote) and not stat.S_ISDIR(sftp.lstat(remote).st_mode):
            raise ValueError(f"远端目录冲突：{remote}")
    for _, remote, _ in targets:
        if remote_exists(sftp, remote):
            raise ValueError(f"远端文件已存在，未覆盖：{remote}")
    total, done = sum(size for _, _, size in targets), 0
    mkdir_remote(sftp, destination)
    for relative in directories:
        check_cancel(cancel)
        mkdir_remote(sftp, posixpath.join(destination, relative.as_posix()))
    for source, remote, size in targets:
        check_cancel(cancel)
        mkdir_remote(sftp, posixpath.dirname(remote))
        partial = remote + ".navdesk-" + uuid.uuid4().hex + ".part"
        try:
            def callback(current, _total):
                check_cancel(cancel)
                progress(done + current, total, remote)
            sftp.put(str(source), partial, callback=callback, confirm=True)
            sftp.chmod(partial, 0o755 if source.suffix == ".sh" else 0o644)
            check_cancel(cancel)
            sftp.rename(partial, remote)
        finally:
            if remote_exists(sftp, partial):
                sftp.remove(partial)
        done += size
        progress(done, total, remote)
    return destination
