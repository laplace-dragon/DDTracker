"""Rotate local runtime logs without keeping the active file open."""

import os
import threading


MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3


def rotate_log(path):
    pending = path + ".rotating"
    try:
        if not os.path.isfile(pending):
            if os.path.getsize(path) < MAX_LOG_BYTES:
                return
            # Move the active file first. A Windows sharing violation leaves all backups intact.
            os.replace(path, pending)
        for number in range(LOG_BACKUPS, 1, -1):
            previous = f"{path}.{number - 1}"
            if os.path.isfile(previous):
                os.replace(previous, f"{path}.{number}")
        os.replace(pending, path + ".1")
    except OSError:
        # A reader may still hold an open handle. Keep appending and retry on the next write.
        pass


class CollectorLog:
    """Write complete lines with short-lived handles so rotation can run between them."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.buffers = {}

    def write(self, text):
        thread = threading.get_ident()
        with self.lock:
            current = self.buffers.pop(thread, "") + text
            complete, separator, remainder = current.rpartition("\n")
            if separator:
                self._append(complete + separator)
            if remainder:
                self.buffers[thread] = remainder
        return len(text)

    def flush(self):
        with self.lock:
            for value in self.buffers.values():
                self._append(value)
            self.buffers.clear()

    def isatty(self):
        return False

    def _append(self, text):
        rotate_log(self.path)
        try:
            with open(self.path, "a", encoding=self.encoding, errors=self.errors) as handle:
                handle.write(text)
        except OSError:
            pass
