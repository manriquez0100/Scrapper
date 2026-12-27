"""Tie only the Meta automation driver and its descendants to this process."""
import os
from selenium.webdriver.edge.service import Service


def attach_job(pid):
    import ctypes as c
    from ctypes import wintypes as w

    class Limits(c.Structure):
        _fields_ = [('process_time', c.c_longlong), ('job_time', c.c_longlong),
                    ('flags', w.DWORD), ('minimum', c.c_size_t), ('maximum', c.c_size_t),
                    ('processes', w.DWORD), ('affinity', c.c_size_t),
                    ('priority', w.DWORD), ('schedule', w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [('limits', Limits), ('io', c.c_ulonglong * 6), ('memory', c.c_size_t * 4)]

    api = c.WinDLL('kernel32', use_last_error=True)
    for name, args in {
        'CreateJobObjectW': [w.LPVOID, w.LPCWSTR],
        'SetInformationJobObject': [w.HANDLE, c.c_int, w.LPVOID, w.DWORD],
        'OpenProcess': [w.DWORD, w.BOOL, w.DWORD],
        'AssignProcessToJobObject': [w.HANDLE, w.HANDLE],
        'CloseHandle': [w.HANDLE],
    }.items():
        fn = getattr(api, name)
        fn.argtypes = args
        fn.restype = w.HANDLE if name in ('CreateJobObjectW', 'OpenProcess') else w.BOOL

    job = api.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        info = Extended()
        info.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(job, 9, c.byref(info), c.sizeof(info)):
            raise c.WinError(c.get_last_error())
        process = api.OpenProcess(0x101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise c.WinError(c.get_last_error())
        try:
            if not api.AssignProcessToJobObject(job, process):
                raise c.WinError(c.get_last_error())
        finally:
            api.CloseHandle(process)
    except Exception:
        api.CloseHandle(job)
        raise
    return lambda: api.CloseHandle(job)


class MetaEdgeService(Service):
    release_job = None

    def start(self):
        super().start()
        if os.name == 'nt':
            try:
                self.release_job = attach_job(self.process.pid)
            except OSError:
                super().stop()
                raise

    def stop(self):
        try:
            super().stop()
        finally:
            if self.release_job:
                self.release_job()
                self.release_job = None
