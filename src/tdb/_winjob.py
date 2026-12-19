"""Windows: end a debuggee when the adapter that owns it goes away.

An adapter killed outright (TerminateProcess) runs no cleanup, and Windows
does not end a process's children with it: perl5db then loses its debugger
socket and spins at full CPU forever. A job object marked kill-on-close
covers every way out, because the system closes the adapter's only handle
to the job when the adapter exits.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

# The job's handle. Never closed: process exit closes it, ending the members.
_job: int | None = None


def kill_with_parent(pid: int) -> bool:
    """Tie `pid`, and whatever it starts from now on, to this process's
    lifetime. Best effort: False (logged) on failure, and off Windows."""
    if sys.platform != "win32":
        return False
    try:
        _assign(pid)
    except OSError as e:
        log.warning("process %s may outlive its adapter: %s", pid, e)
        return False
    return True


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _EXTENDED_LIMIT_INFORMATION = 9  # JobObjectExtendedLimitInformation
    # A program may still start one that outlives it, by asking explicitly
    # with CREATE_BREAKAWAY_FROM_JOB.
    _LIMIT_BREAKAWAY_OK = 0x0800
    _LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_ulonglong * 6),  # IO_COUNTERS
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL

    def _error() -> OSError:
        return ctypes.WinError(ctypes.get_last_error())

    def _create_job() -> int:
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise _error()
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = (
            _LIMIT_KILL_ON_JOB_CLOSE | _LIMIT_BREAKAWAY_OK
        )
        if not _k32.SetInformationJobObject(
            job,
            _EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            err = _error()
            _k32.CloseHandle(job)
            raise err
        return job

    def _assign(pid: int) -> None:
        global _job
        if _job is None:
            _job = _create_job()
        process = _k32.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, pid)
        if not process:
            raise _error()
        try:
            if not _k32.AssignProcessToJobObject(_job, process):
                raise _error()
        finally:
            _k32.CloseHandle(process)
