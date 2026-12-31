"""Memory limits for the short-lived local PDF parser."""

import sys

MEMORY_BYTES = 256 * 1024 * 1024


if sys.platform == "win32":
    from ctypes import Structure, WinDLL, byref, c_size_t, c_uint64, get_last_error, sizeof
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LARGE_INTEGER, LPCWSTR, LPVOID, UINT

    class BasicJobLimits(Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", LARGE_INTEGER), ("PerJobUserTimeLimit", LARGE_INTEGER),
            ("LimitFlags", DWORD), ("MinimumWorkingSetSize", c_size_t),
            ("MaximumWorkingSetSize", c_size_t), ("ActiveProcessLimit", DWORD),
            ("Affinity", c_size_t), ("PriorityClass", DWORD), ("SchedulingClass", DWORD),
        ]

    class JobIOCounters(Structure):
        _fields_ = [
            ("ReadOperationCount", c_uint64), ("WriteOperationCount", c_uint64),
            ("OtherOperationCount", c_uint64), ("ReadTransferCount", c_uint64),
            ("WriteTransferCount", c_uint64), ("OtherTransferCount", c_uint64),
        ]

    class ExtendedJobLimits(Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicJobLimits), ("IoInfo", JobIOCounters),
            ("ProcessMemoryLimit", c_size_t), ("JobMemoryLimit", c_size_t),
            ("PeakProcessMemoryUsed", c_size_t), ("PeakJobMemoryUsed", c_size_t),
        ]

    def limit_memory() -> None:
        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [LPVOID, LPCWSTR]
        kernel.CreateJobObjectW.restype = HANDLE
        kernel.SetInformationJobObject.argtypes = [HANDLE, UINT, LPVOID, DWORD]
        kernel.SetInformationJobObject.restype = BOOL
        kernel.GetCurrentProcess.restype = HANDLE
        kernel.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
        kernel.AssignProcessToJobObject.restype = BOOL
        kernel.CloseHandle.argtypes = [HANDLE]
        kernel.CloseHandle.restype = BOOL

        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise OSError("Cannot create PDF memory limit", get_last_error())
        try:
            limits = ExtendedJobLimits()
            limits.BasicLimitInformation.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.ProcessMemoryLimit = MEMORY_BYTES
            extended_limit_information = 9
            if not kernel.SetInformationJobObject(job, extended_limit_information, byref(limits), sizeof(limits)):
                raise OSError("Cannot set PDF memory limit", get_last_error())
            if not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
                raise OSError("Cannot apply PDF memory limit", get_last_error())
        finally:
            kernel.CloseHandle(job)

else:
    import resource

    def limit_memory() -> None:
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = MEMORY_BYTES if hard == resource.RLIM_INFINITY else min(MEMORY_BYTES, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
