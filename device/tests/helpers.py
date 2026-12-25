"""What several test files need. The standard library only: these tests also run on Python 3.8."""

import os
import subprocess
import sys
import threading
import time


def python(code):
    """A command line for this machine's shell that runs Python code. As hex digits the code needs no quoting."""
    call = "%s'%s' -c \"exec(bytes.fromhex('%s').decode())\""
    return call % ("& " if os.name == "nt" else "", sys.executable, code.encode("utf-8").hex())


def alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:  # a zombie has ended, only nobody has asked for its exit code yet
            with open("/proc/%d/stat" % pid, encoding="ascii", errors="replace") as stream:
                return stream.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:  # there is no /proc on macOS
            asked = subprocess.run(["ps", "-o", "state=", "-p", str(pid)], stdout=subprocess.PIPE, check=False)
            return asked.stdout.strip()[:1] not in (b"", b"Z")
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    code = ctypes.c_ulong()
    kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
    kernel.CloseHandle(ctypes.c_void_p(handle))
    return code.value == 259


_KEPT = []


class Console:
    """One in which somebody marks text: it takes nothing until it is free. None of them is ever thrown away, as
    Python 3.11 crashes when that happens while it prints there."""

    def __init__(self):
        self.free, self.shown = threading.Event(), []
        _KEPT.append(self)

    def write(self, text):
        self.free.wait(60)
        self.shown.append(text)

    def flush(self):
        pass


def eventually(check, seconds=40.0):
    """Wait for something another process or thread does; the last value it gave."""
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(0.05)
