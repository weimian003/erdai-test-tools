"""Loopback-only SSH fixture for testing the packaged desktop application."""
import json
import argparse
import queue
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paramiko
from tests.test_monitor import fixture_text
from navdesk.vendor import device_monitor as engine


class Server(paramiko.ServerInterface):
    def __init__(self):
        self.requests = queue.Queue()

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if username == "test" and password == "test-only" else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        self.requests.put((channel, command.decode()))
        return True


def serve(connection, key, frequency_source):
    transport = paramiko.Transport(connection)
    server = Server()
    tick = 0
    try:
        transport.add_server_key(key)
        transport.start_server(server=server)
        while transport.is_active():
            channel = transport.accept(1)
            if channel is None:
                continue
            requested, command = server.requests.get(timeout=5)
            if requested != channel:
                raise RuntimeError("Unexpected fixture channel")
            time.sleep(.02)
            if command == engine.PROBE_COMMAND:
                output = "===MONITOR:hostname===\nfixture-device\n===MONITOR:os_release===\nPRETTY_NAME=\"Linux Fixture (simulated)\"\n===MONITOR:cpuinfo===\nmodel name: QA simulated CPU\n===MONITOR:architecture===\nx86_64\n===MONITOR:clock_ticks===\n100\n===MONITOR:page_size===\n4096\n"
            elif command.startswith(engine.SNAPSHOT_COMMAND):
                output = fixture_text(tick)
                output = output.replace("cpuinfo_cur_freq", frequency_source)
                tick += 1
            elif command.startswith("sudo -S -p '' -- /bin/cat -- "):
                output = "1700000\n"
            else:
                output = ""
            channel.sendall(output.encode())
            channel.send_exit_status(0)
            channel.close()
    except (OSError, EOFError, paramiko.SSHException, queue.Empty):
        pass
    finally:
        transport.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--frequency-source", choices=("cpuinfo_cur_freq", "scaling_cur_freq"), default="cpuinfo_cur_freq")
    args = parser.parse_args()
    key = paramiko.RSAKey.generate(2048)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", args.port))
        listener.listen(5)
        print(json.dumps({"port": listener.getsockname()[1], "fingerprint": engine.fingerprint(key)}), flush=True)
        while True:
            connection, _ = listener.accept()
            threading.Thread(target=serve, args=(connection, key, args.frequency_source), daemon=True).start()


if __name__ == "__main__":
    main()
