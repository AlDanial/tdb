"""The asyncio reader/writer pair a bundled adapter serves DAP on.

POSIX connects stdin and stdout to the event loop directly. That cannot
work on Windows: the Proactor loop only accepts handles opened for
overlapped I/O, and the pipes a process inherits as stdin/stdout are not
(registering one fails with "[WinError 6] The handle is invalid"). There a
thread does blocking reads of stdin and writes go straight to stdout.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from typing import Any


async def open_stdio() -> tuple[asyncio.StreamReader, Any]:
    """A StreamReader on stdin and a writer (write/drain) on stdout."""
    if sys.platform == "win32":
        return _open_threaded()
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout.buffer
    )
    return reader, asyncio.StreamWriter(transport, protocol, None, loop)


def _open_threaded() -> tuple[asyncio.StreamReader, BlockingWriter]:
    # Read a private duplicate and leave the null device as stdin: a child
    # that inherits a pipe another thread is blocked reading can hang in
    # its own startup on Windows.
    stdin_fd = sys.stdin.fileno()
    fd = os.dup(stdin_fd)
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, stdin_fd)
    finally:
        os.close(null)
    return start_reader_thread(fd), BlockingWriter(sys.stdout.fileno())


def start_reader_thread(fd: int) -> asyncio.StreamReader:
    """Feed a StreamReader from blocking reads of `fd`, which the thread
    owns and closes. Daemon: a read that never returns must not keep the
    adapter alive."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()

    def pump() -> None:
        try:
            while True:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""  # the client is gone; same as EOF
                try:
                    if not data:
                        loop.call_soon_threadsafe(reader.feed_eof)
                        return
                    loop.call_soon_threadsafe(reader.feed_data, data)
                except RuntimeError:
                    return  # the loop closed while we were reading
        finally:
            os.close(fd)

    threading.Thread(target=pump, name="tdb-adapter-stdin", daemon=True).start()
    return reader


class BlockingWriter:
    """The part of asyncio.StreamWriter the DAP servers use, over blocking
    writes to a descriptor. As with StreamWriter, write() never raises and a
    lost client is reported by drain()."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._error: OSError | None = None

    def write(self, data: bytes) -> None:
        if self._error is not None:
            return
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(self._fd, view) :]
        except OSError as e:
            self._error = e

    async def drain(self) -> None:
        if self._error is not None:
            raise ConnectionResetError("Connection lost") from self._error
