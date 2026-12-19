"""The bundled adapters must serve DAP over ordinary inherited pipes on
every platform. On Windows they used to die at startup with "[WinError 6]
The handle is invalid", before answering `initialize`."""

import asyncio
import os
import subprocess
import sys

import pytest

from tdb._proc import stop_group
from tdb.adapters.stdio import BlockingWriter, start_reader_thread
from tdb.dap.protocol import encode_message, read_message


@pytest.mark.parametrize("language", ["perl", "bash", "powershell", "ruby"])
def test_adapter_answers_initialize_then_exits_on_eof(language):
    request = {"seq": 1, "type": "request", "command": "initialize", "arguments": {}}
    proc = subprocess.run(
        [sys.executable, "-m", f"tdb.adapters.{language}"],
        input=encode_message(request),
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    assert b'"command":"initialize"' in proc.stdout
    assert b'"success":true' in proc.stdout


async def test_threaded_reader_and_blocking_writer_round_trip():
    read_fd, write_fd = os.pipe()
    reader = start_reader_thread(read_fd)
    writer = BlockingWriter(write_fd)
    # Small enough for the pipe's buffer, so the write cannot block.
    message = {"seq": 1, "type": "event", "event": "é" * 100}
    writer.write(encode_message(message))
    await writer.drain()
    assert await asyncio.wait_for(read_message(reader), 5) == message
    os.close(write_fd)
    assert await asyncio.wait_for(reader.read(), 5) == b""


async def test_blocking_writer_reports_a_lost_client_from_drain():
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    writer = BlockingWriter(write_fd)
    try:
        writer.write(b"x")
        with pytest.raises(ConnectionResetError):
            await writer.drain()
    finally:
        os.close(write_fd)


async def test_stop_group_without_grace_reaps_the_child():
    """How the Perl adapter ends its debuggee. Windows has no
    signal.SIGKILL, so escalating to it raised AttributeError."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        start_new_session=True,  # stop_group signals the child's own group
    )
    await stop_group(proc, grace=0, kill_grace=10)
    assert proc.returncode is not None
