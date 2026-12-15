"""Loopback-only simulated shell for packaged terminal integration checks."""
import json
import base64
import io
import posixpath
import queue
import socket
import stat
import threading
from pathlib import Path

import paramiko


class Server(paramiko.ServerInterface):
    def __init__(self):
        self.requests = queue.Queue()
        self.files = {"/": (stat.S_IFDIR | 0o755, b""), "/data": (stat.S_IFDIR | 0o755, b""),
                      "/data/navdesk_delete_fixture": (stat.S_IFDIR | 0o755, b""),
                      "/data/navdesk_delete_fixture/result.txt": (stat.S_IFREG | 0o644, b"fixture result"),
                      "/data/navdesk_delete_fixture/keep.txt": (stat.S_IFREG | 0o644, b"keep"),
                      "/data/navdesk_delete_fixture/empty": (stat.S_IFDIR | 0o755, b"")}
        for path in ("/reports", "/reports/cruise", "/reports/cruise/goal_accuracy", "/reports/cruise/goal_accuracy/session"):
            self.files[path] = (stat.S_IFDIR | 0o755, b"")
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jY1sAAAAASUVORK5CYII=")
        sample = Path(__file__).resolve().parents[1] / "qa-output/sample-report/details_001.png"
        if sample.is_file():
            image = sample.read_bytes()
        prefix = "/reports/cruise/goal_accuracy/session/"
        self.files[prefix + "details_001.png"] = (stat.S_IFREG | 0o644, image)
        self.files[prefix + "results.json"] = (stat.S_IFREG | 0o644, json.dumps({"schema": 1, "kind": "goal", "valid_count": 1,
            "results": [{}], "end_time": "2026-12-14T10:48:31+08:00", "images": ["details_001.png"]}).encode())

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if username == "test" and password == "test-only" else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, term, width, height, pixelwidth, pixelheight, modes):
        return True

    def check_channel_window_change_request(self, channel, width, height, pixelwidth, pixelheight):
        return True

    def check_channel_shell_request(self, channel):
        self.requests.put((channel, "shell"))
        return True

    def check_channel_exec_request(self, channel, command):
        self.requests.put((channel, "exec"))
        return True

    def check_channel_subsystem_request(self, channel, name):
        if name != "sftp":
            return False
        self.requests.put((channel, "sftp"))
        return super().check_channel_subsystem_request(channel, name)


class FixtureSFTP(paramiko.SFTPServerInterface):
    def __init__(self, server, *args, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.files = server.files

    def canonicalize(self, path):
        return "/home/test" if path == "." else posixpath.normpath("/" + path.lstrip("/"))

    def lstat(self, path):
        if path not in self.files:
            return paramiko.SFTP_NO_SUCH_FILE
        mode, data = self.files[path]
        info = paramiko.SFTPAttributes()
        info.st_mode, info.st_size, info.st_mtime, info.st_atime = mode, len(data), 0, 0
        info.st_uid, info.st_gid = 1000, 1000
        return info

    stat = lstat

    def open(self, path, flags, attr):
        info = self.lstat(path)
        if isinstance(info, int):
            return info
        if not stat.S_ISREG(info.st_mode):
            return paramiko.SFTP_PERMISSION_DENIED
        handle = paramiko.SFTPHandle(flags)
        handle.readfile = io.BytesIO(self.files[path][1])
        return handle

    def list_folder(self, path):
        info = self.lstat(path)
        if isinstance(info, int) or not stat.S_ISDIR(info.st_mode):
            return paramiko.SFTP_NO_SUCH_FILE
        prefix = path.rstrip("/") + "/"
        result = []
        for name in self.files:
            relative = name[len(prefix):] if name.startswith(prefix) else ""
            if relative and "/" not in relative:
                item = self.lstat(name)
                item.filename = relative
                result.append(item)
        return result

    def remove(self, path):
        info = self.lstat(path)
        if isinstance(info, int):
            return info
        if stat.S_ISDIR(info.st_mode):
            return paramiko.SFTP_FAILURE
        del self.files[path]
        return paramiko.SFTP_OK

    def rmdir(self, path):
        info = self.lstat(path)
        if isinstance(info, int):
            return info
        if not stat.S_ISDIR(info.st_mode) or self.list_folder(path):
            return paramiko.SFTP_FAILURE
        del self.files[path]
        return paramiko.SFTP_OK


def handle(channel, kind):
    try:
        if kind == "exec":
            channel.sendall(b"fixture command completed\r\n")
            channel.send_exit_status(0)
            return
        prompt = b"\x1b[36mtest@fixture\x1b[0m:~$ "
        channel.sendall("\x1b[32mLoopback SSH - 中文终端\x1b[0m\r\n".encode() + prompt)
        pending = b""
        domain = ""
        while True:
            data = channel.recv(8192)
            if not data:
                return
            for byte in data:
                if byte == 3:
                    pending = b""
                    channel.sendall(b"^C\r\n" + prompt)
                elif byte in (10, 13):
                    command = pending.decode("utf8", errors="replace").strip()
                    pending = b""
                    channel.sendall(b"\r\n")
                    if command == "exit":
                        channel.sendall(b"logout\r\n")
                        channel.send_exit_status(0)
                        return
                    if command.startswith("export ROS_DOMAIN_ID="):
                        domain = command.partition("=")[2]
                    elif command.startswith("echo "):
                        output = command[5:].replace("$ROS_DOMAIN_ID", domain)
                        channel.sendall((output + "\r\n").encode())
                    elif command.startswith("sleep "):
                        continue
                    elif command and not command.startswith("source "):
                        channel.sendall(b"fixture output\r\n")
                    channel.sendall(prompt)
                elif byte in (8, 127):
                    pending = pending[:-1]
                    channel.sendall(b"\b \b")
                elif byte == 9:
                    pending += b"-completion"
                    channel.sendall(b"-completion")
                else:
                    pending += bytes([byte])
                    channel.sendall(bytes([byte]))
    except (OSError, EOFError, paramiko.SSHException):
        pass
    finally:
        channel.close()


def serve(connection, key):
    transport = paramiko.Transport(connection)
    server = Server()
    try:
        transport.add_server_key(key)
        transport.set_subsystem_handler("sftp", paramiko.SFTPServer, FixtureSFTP)
        transport.start_server(server=server)
        while transport.is_active():
            channel = transport.accept(.5)
            if channel is not None:
                requested, kind = server.requests.get(timeout=5)
                if channel != requested:
                    raise RuntimeError("Unexpected fixture channel")
                if kind != "sftp":
                    threading.Thread(target=handle, args=(channel, kind), daemon=True).start()
    except (OSError, EOFError, paramiko.SSHException, queue.Empty):
        pass
    finally:
        transport.close()


if __name__ == "__main__":
    key = paramiko.RSAKey.generate(2048)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        print(json.dumps({"port": listener.getsockname()[1]}), flush=True)
        while True:
            connection, _ = listener.accept()
            threading.Thread(target=serve, args=(connection, key), daemon=True).start()
