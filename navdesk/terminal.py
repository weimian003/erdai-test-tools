"""An isolated interactive SSH channel with bounded, cursor-based output."""
import codecs
import threading
import uuid


MAX_BUFFER = 1024 * 1024
MAX_READ = 65536
MAX_INPUT = 65536


def dimensions(cols, rows):
    if isinstance(cols, bool) or isinstance(rows, bool):
        raise ValueError("终端尺寸无效")
    cols, rows = int(cols), int(rows)
    if not 2 <= cols <= 500 or not 2 <= rows <= 200:
        raise ValueError("终端尺寸超出范围")
    return cols, rows


class TerminalSession:
    def __init__(self, client, cols=100, rows=24, prelude=""):
        cols, rows = dimensions(cols, rows)
        self.id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._input_lock = threading.Lock()
        self._stop = threading.Event()
        self._buffer = ""
        self._cursor = 0
        self._status = "opening"
        self._error = ""
        self._exit_code = None
        self._channel = None
        self._thread = None
        try:
            self._channel = client.get_transport().open_session(timeout=15)
            self._channel.settimeout(15)
            self._channel.get_pty(term="xterm-256color", width=cols, height=rows)
            self._channel.invoke_shell()
            self._channel.settimeout(2)
            if prelude:
                self._channel.sendall((prelude.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r") + "\r").encode("utf-8"))
            self._status = "open"
            self._thread = threading.Thread(target=self._receive, name="ssh-terminal-" + self.id, daemon=True)
            self._thread.start()
        except Exception:
            if self._channel is not None:
                self._channel.close()
            raise

    def _append(self, text):
        with self._lock:
            self._cursor += len(text)
            self._buffer = (self._buffer + text)[-MAX_BUFFER:]

    def _receive(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while not self._stop.is_set():
                if self._channel.recv_ready():
                    data = self._channel.recv(16384)
                    if not data:
                        break
                    self._append(decoder.decode(data))
                elif self._channel.closed or self._channel.exit_status_ready():
                    break
                else:
                    self._stop.wait(.02)
            self._append(decoder.decode(b"", final=True))
            with self._lock:
                if not self._stop.is_set():
                    self._status = "exited"
                    if self._channel.exit_status_ready():
                        code = self._channel.recv_exit_status()
                        self._exit_code = code if code >= 0 else None
        except Exception as error:
            with self._lock:
                if not self._stop.is_set():
                    self._status = "failed"
                    self._error = str(error) or "SSH 终端已断开"
        finally:
            self._channel.close()

    @property
    def active(self):
        with self._lock:
            return self._status in ("opening", "open")

    def read(self, cursor=0):
        cursor = max(0, int(cursor))
        with self._lock:
            start = self._cursor - len(self._buffer)
            reset = cursor < start or cursor > self._cursor
            position = start if reset else cursor
            text = self._buffer[position - start:position - start + MAX_READ]
            end = position + len(text)
            return {"id": self.id, "status": self._status, "error": self._error,
                    "exit_code": self._exit_code, "text": text, "cursor": end,
                    "reset": reset, "more": end < self._cursor}

    def send(self, text):
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_INPUT:
            raise ValueError("单次终端输入不能超过 64 KiB")
        with self._input_lock:
            if not self.active:
                raise ValueError("终端会话已结束，请重新打开")
            self._channel.sendall(text.encode("utf-8"))

    def resize(self, cols, rows):
        cols, rows = dimensions(cols, rows)
        with self._input_lock:
            if self.active:
                self._channel.resize_pty(width=cols, height=rows)

    def close(self):
        with self._lock:
            self._stop.set()
            self._status = "closed"
        self._channel.close()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(3)
