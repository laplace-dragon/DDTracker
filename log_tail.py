"""Bounded reads of the last lines in the application's UTF-8 logs."""

import os


def tail(path, lines):
    if lines <= 0:
        return []
    block_size = 8 * 1024
    max_bytes = 128 * 1024
    try:
        with open(path, "rb") as fh:
            offset = fh.seek(0, os.SEEK_END)
            minimum = max(0, offset - max_bytes)
            chunks = []
            breaks = 0
            needed = lines
            while offset > minimum and breaks < needed:
                size = min(block_size, offset - minimum)
                offset -= size
                fh.seek(offset)
                chunk = fh.read(size)
                if not chunks and chunk.endswith(b"\n"):
                    needed += 1
                chunks.append(chunk)
                breaks += chunk.count(b"\n")
    except OSError:
        return []

    rows = b"".join(reversed(chunks)).split(b"\n")
    if not rows[-1]:
        rows.pop()
    return [row.decode("utf-8", errors="replace").rstrip() for row in rows[-lines:]]
