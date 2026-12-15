"""Loopback-only disk-backed SFTP server for transfer regression and benchmarks."""
import argparse
import json
import os
from pathlib import Path
import socket
import threading
import time

import paramiko


class Server(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("test", "test-only") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class Handle(paramiko.SFTPHandle):
    def __init__(self, flags, delay):
        super().__init__(flags)
        self.delay = delay

    def read(self, offset, length):
        if self.delay:
            time.sleep(self.delay)
        return super().read(offset, length)

    def write(self, offset, data):
        if self.delay:
            time.sleep(self.delay)
        return super().write(offset, data)

    def stat(self):
        try:
            return paramiko.SFTPAttributes.from_stat(os.fstat((getattr(self, "readfile", None) or self.writefile).fileno()))
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)


class DiskSFTP(paramiko.SFTPServerInterface):
    def __init__(self, server, root, delay=0):
        super().__init__(server)
        self.root, self.delay = Path(root).resolve(), delay

    def path(self, remote):
        if self.delay:
            time.sleep(self.delay)
        target = (self.root / remote.lstrip("/")).resolve()
        if not target.is_relative_to(self.root):
            raise PermissionError(13, "Outside fixture root")
        return target

    def lstat(self, remote):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(remote).lstat())
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    stat = lstat

    def list_folder(self, remote):
        try:
            result = []
            for path in self.path(remote).iterdir():
                item = paramiko.SFTPAttributes.from_stat(path.lstat())
                item.filename = path.name
                result.append(item)
            return result
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def open(self, remote, flags, attr):
        try:
            descriptor = os.open(self.path(remote), flags | getattr(os, "O_BINARY", 0), 0o644)
            mode = "r+b" if flags & os.O_RDWR else "wb" if flags & os.O_WRONLY else "rb"
            stream = os.fdopen(descriptor, mode, buffering=0)
            handle = Handle(flags, self.delay)
            if not flags & os.O_WRONLY:
                handle.readfile = stream
            if flags & (os.O_WRONLY | os.O_RDWR):
                handle.writefile = stream
            return handle
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def mkdir(self, remote, attr):
        return self.mutate(lambda: self.path(remote).mkdir())

    def remove(self, remote):
        return self.mutate(lambda: self.path(remote).unlink())

    def rmdir(self, remote):
        return self.mutate(lambda: self.path(remote).rmdir())

    def rename(self, old, new):
        def move():
            source, target = self.path(old), self.path(new)
            if target.exists():
                raise FileExistsError(17, "Exists")
            source.rename(target)
        return self.mutate(move)

    def chattr(self, remote, attr):
        return self.mutate(lambda: paramiko.SFTPServer.set_file_attr(str(self.path(remote)), attr))

    @staticmethod
    def mutate(operation):
        try:
            operation()
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)


class LoopbackSFTP:
    def __init__(self, root, delay=0):
        self.root, self.delay = Path(root), delay
        self.key = paramiko.RSAKey.generate(2048)
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.transports, self.threads = [], []

    def serve(self, connection):
        transport = paramiko.Transport(connection)
        self.transports.append(transport)
        try:
            transport.add_server_key(self.key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, DiskSFTP, root=self.root, delay=self.delay)
            transport.start_server(server=Server())
            channels = []
            while transport.is_active() and not self.stop.is_set():
                channel = transport.accept(.2)
                if channel:
                    channels.append(channel)
        except (OSError, EOFError, paramiko.SSHException):
            pass
        finally:
            transport.close()

    def accept(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self.serve, args=(connection,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def __enter__(self):
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.listener.close()
        self.thread.join(2)
        for transport in self.transports:
            transport.close()
        for thread in self.threads:
            thread.join(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    with LoopbackSFTP(args.root, args.delay) as fixture:
        print(json.dumps({"port": fixture.port}), flush=True)
        fixture.thread.join()


if __name__ == "__main__":
    main()
