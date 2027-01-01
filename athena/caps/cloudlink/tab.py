"""A linked worker's tab on this Mac: the terminal its runner holds, byte for byte.

The tab is an ordinary terminal of the human's own Rex, which draws it and keeps what scrolled off. This only carries: what the
runner's program prints comes here as it is, and what is typed goes there as it is, over the SSH connection athena has open. It counts
the bytes it was given, so after a drop it asks for the rest and nothing is shown twice or lost."""
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import termios
import threading
import tty

from athena.caps.cloudlink import agent

RESET = b"\x1bc\x1b[3J"  # another terminal than the one shown until now: this one starts clean
NAMED = b"\x1b]7501;state=idle:app=claude-code\x1b\\"  # what this tab is, for Rex's icon: this carrier is only its process


class Tab:
    def __init__(self, out=1):
        self.out, self.id, self.at, self.far, self._lock = out, None, 0, None, threading.RLock()  # again from a resize's signal, which comes at any line

    def _write(self, data):
        while data:
            data = data[os.write(self.out, data):]

    def _send(self, kind, data):
        """To the runner, or nowhere while there is no connection: what is typed then is not kept, as nobody saw it land."""
        with self._lock:
            if self.far:
                with contextlib.suppress(OSError, ValueError):
                    self.far.stdin.write(agent._frame(kind, data))

    def say(self, text):
        """Until there is a terminal to show."""
        self._write(NAMED + f"\x1b[H\x1b[2J\x1b[2m{text}\x1b[0m\r\n".encode())

    def typed(self, data):
        self._send(b"i", data)

    def resize(self):
        size = shutil.get_terminal_size()
        self._send(b"r", json.dumps([size.lines, size.columns]).encode())

    def follow(self, argv, start=subprocess.Popen) -> bool:
        """One connection, until it ends. Whether it got as far as the terminal."""
        far = start(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            far.stdin.write(json.dumps({"id": self.id, "after": self.at}).encode() + b"\n")
            head = b""
            while not head.endswith(b"\n"):
                byte = far.stdout.read(1)
                if not byte:
                    return False
                head += byte
            given = json.loads(head)
            if given["id"] != self.id:
                self._write(RESET + NAMED)
                self.id = given["id"]
            self.at = given["at"]
            with self._lock:
                self.far = far
            self.resize()
            while True:
                data = os.read(far.stdout.fileno(), 65536)
                if not data:
                    return True
                self._write(data)
                self.at += len(data)
        except (OSError, ValueError, KeyError):
            return False
        finally:
            with self._lock:
                self.far = None
            far.terminate()
            far.wait()


@contextlib.contextmanager
def raw(tab, stream=None):
    """Every key the runner's: this Mac's terminal passes them on untouched, and is given back as it was."""
    fd = (stream or sys.stdin).fileno()
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    signal.signal(signal.SIGWINCH, lambda *_: tab.resize())

    def keys():
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                data = b""
            if not data:
                os._exit(0)
            tab.typed(data)
    threading.Thread(target=keys, daemon=True).start()
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
