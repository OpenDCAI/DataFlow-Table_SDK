"""Run a suspended child in a bounded Windows Job Object before resuming it."""

import argparse
import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import subprocess
import sys


class BasicLimits(C.Structure):
    _fields_ = [('ProcessTime', C.c_int64), ('JobTime', C.c_int64),
                ('LimitFlags', W.DWORD), ('MinWorkingSet', C.c_size_t),
                ('MaxWorkingSet', C.c_size_t), ('ActiveProcessLimit', W.DWORD),
                ('Affinity', C.c_size_t), ('PriorityClass', W.DWORD),
                ('SchedulingClass', W.DWORD)]


class IO(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in
                ('ReadOps', 'WriteOps', 'OtherOps', 'ReadBytes', 'WriteBytes', 'OtherBytes')]


class ExtendedLimits(C.Structure):
    _fields_ = [('Basic', BasicLimits), ('IO', IO), ('ProcessMemory', C.c_size_t),
                ('JobMemory', C.c_size_t), ('PeakProcessMemory', C.c_size_t),
                ('PeakJobMemory', C.c_size_t)]


class CompletionPort(C.Structure):
    _fields_ = [('Key', C.c_void_p), ('Port', W.HANDLE)]


def run(command, output, memory_bytes):
    if sys.platform != 'win32' or memory_bytes <= 0 or not command:
        raise ValueError('Windows, a positive memory limit and a command are required.')
    import _winapi
    import msvcrt
    from eval_file_io import write_json_atomic
    k = C.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'CreateJobObjectW': ([C.c_void_p, W.LPCWSTR], W.HANDLE),
        'CreateIoCompletionPort': ([W.HANDLE, W.HANDLE, C.c_size_t, W.DWORD], W.HANDLE),
        'SetInformationJobObject': ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
        'QueryInformationJobObject': ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
        'AssignProcessToJobObject': ([W.HANDLE, W.HANDLE], W.BOOL),
        'ResumeThread': ([W.HANDLE], W.DWORD),
        'TerminateJobObject': ([W.HANDLE, W.UINT], W.BOOL),
        'WaitForSingleObject': ([W.HANDLE, W.DWORD], W.DWORD),
        'GetExitCodeProcess': ([W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
        'GetQueuedCompletionStatus': ([W.HANDLE, C.POINTER(W.DWORD), C.POINTER(C.c_size_t),
                                      C.POINTER(C.c_void_p), W.DWORD], W.BOOL),
        'CloseHandle': ([W.HANDLE], W.BOOL),
    }
    for name, (args, result) in signatures.items():
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, result

    def require(value):
        if not value:
            raise C.WinError(C.get_last_error())
        return value

    job = require(k.CreateJobObjectW(None, None))
    port = None
    process = thread = None
    report = {'memory_limit_bytes': memory_bytes, 'scope': 'entire_process_tree',
              'assigned_before_execution': False, 'memory_limit_notification_received': False,
              'status': 'preparing', 'model_calls_by_guard': 0}
    try:
        limits = ExtendedLimits()
        limits.Basic.LimitFlags = 0x200 | 0x2000  # job memory; kill tree when guard closes
        limits.JobMemory = memory_bytes
        require(k.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)))
        port = require(k.CreateIoCompletionPort(W.HANDLE(-1), None, 0, 1))
        associate = CompletionPort(1, port)
        require(k.SetInformationJobObject(job, 7, C.byref(associate), C.sizeof(associate)))
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESTDHANDLES
        with open(os.devnull, 'rb') as null_input:
            handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in
                       (null_input, sys.stdout, sys.stderr)]
            inherited = [os.get_handle_inheritable(h) for h in handles]
            try:
                for h in handles:
                    os.set_handle_inheritable(h, True)
                startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
                process, thread, pid, _ = _winapi.CreateProcess(
                    None, subprocess.list2cmdline(command), None, None, True,
                    0x4 | 0x08000000, None, None, startup)
            finally:
                for h, original in zip(handles, inherited):
                    os.set_handle_inheritable(h, original)
        require(k.AssignProcessToJobObject(job, process))
        report.update(pid=pid, assigned_before_execution=True, status='running')
        write_json_atomic(output, report)
        if k.ResumeThread(thread) == 0xFFFFFFFF:
            raise C.WinError(C.get_last_error())
        hit = False
        while True:
            message, key, detail = W.DWORD(), C.c_size_t(), C.c_void_p()
            if k.GetQueuedCompletionStatus(port, C.byref(message), C.byref(key), C.byref(detail), 100):
                if message.value == 10:  # JOB_OBJECT_MSG_JOB_MEMORY_LIMIT
                    hit = True
                    require(k.TerminateJobObject(job, 88))
            else:
                error = C.get_last_error()
                if error != 258:  # WAIT_TIMEOUT
                    raise C.WinError(error)
            if k.WaitForSingleObject(process, 0) == 0:
                # Drain notifications queued immediately before process exit.
                while k.GetQueuedCompletionStatus(port, C.byref(message), C.byref(key), C.byref(detail), 0):
                    hit = hit or message.value == 10
                break
        measured = ExtendedLimits()
        require(k.QueryInformationJobObject(job, 9, C.byref(measured), C.sizeof(measured), None))
        code = W.DWORD()
        require(k.GetExitCodeProcess(process, C.byref(code)))
        report.update(status='resource_limit' if hit else 'exited',
                      memory_limit_notification_received=hit,
                      enforced_memory_limit_bytes=measured.JobMemory,
                      enforced_limit_flags=measured.Basic.LimitFlags,
                      peak_job_memory_bytes=measured.PeakJobMemory,
                      child_exit_code=code.value)
        write_json_atomic(output, report)
        return 88 if hit else code.value
    except BaseException as error:
        report.update(status='guard_error', error_type=type(error).__name__)
        write_json_atomic(output, report)
        raise
    finally:
        # Also clean up a suspended child if setup failed before assignment.
        if process is not None and k.WaitForSingleObject(process, 0) != 0:
            _winapi.TerminateProcess(process, 89)
        for handle in (thread, process, job, port):
            if handle:
                k.CloseHandle(handle)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--result', type=Path, required=True)
    parser.add_argument('--limit-mib', type=int, default=8192)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    raise SystemExit(run(command, args.result, args.limit_mib * 1024 ** 2))
