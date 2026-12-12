# -*- coding: utf-8 -*-
"""
本机资源预算：检测流水线最多使用本机约 3/5 的 CPU 与内存，避免电脑超负荷。

- 可用核心 = 逻辑核心数 × 份额 (默认 0.6)；
- 常驻浏览器数 (同时为服务检测并发) = min(可用核心 ÷ 3, 可用内存 × 份额 ÷ 每个 Chromium 约 0.6 GB)，至少 1；
- 测活并发 = min(64, 可用核心 × 3)：测活以等待网络为主，但每个请求都要经 mihomo 转发，按核心数限流；
- 进程优先级设为“低于正常”，子进程 (mihomo、Chromium) 继承，前台程序优先获得 CPU。
用户显式传入的并发参数也会被压到预算以内。
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys

MAX_RESOURCE_SHARE = 0.6
CHROMIUM_GB = 0.6
CORES_PER_BROWSER = 3

_JOB_HANDLE = None
_ACTIVE_SHARE = MAX_RESOURCE_SHARE


class _JobCpuRateControlInfo(ctypes.Structure):
    _fields_ = [("ControlFlags", wt.DWORD), ("CpuRate", wt.DWORD)]


def available_memory_gb():
    """当前可用物理内存 (GB)；无法读取时返回 None。"""
    if sys.platform == "win32":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = MemoryStatus()
        status.dwLength = ctypes.sizeof(MemoryStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.ullAvailPhys / 1024 ** 3
        return None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            info = dict(line.split(":", 1) for line in f)
        return int(info["MemAvailable"].split()[0]) / 1024 ** 2
    except (OSError, KeyError, ValueError):
        return None


def budget(share=MAX_RESOURCE_SHARE, cores=None, memory_gb=None):
    """返回 {cores, browsers, alive_workers}；share 不超过 MAX_RESOURCE_SHARE。"""
    share = min(max(share, 0.05), MAX_RESOURCE_SHARE)
    cores = cores if cores is not None else (os.cpu_count() or 2)
    usable = max(1, int(cores * share))
    browsers = max(1, usable // CORES_PER_BROWSER)
    memory_gb = memory_gb if memory_gb is not None else available_memory_gb()
    if memory_gb is not None:
        browsers = max(1, min(browsers, int(memory_gb * share / CHROMIUM_GB)))
    return {"cores": usable, "browsers": browsers, "alive_workers": max(4, min(64, usable * 3))}


def apply_budget(args):
    """按预算填充或压低并发参数，记录当前资源上限份额并返回预算字典。"""
    global _ACTIVE_SHARE
    raw_share = getattr(args, "resource_share", MAX_RESOURCE_SHARE)
    share = min(max(MAX_RESOURCE_SHARE if raw_share is None else raw_share, 0.05), MAX_RESOURCE_SHARE)
    _ACTIVE_SHARE = share
    plan = budget(share)
    args.workers = min(args.workers, plan["browsers"]) if args.workers else plan["browsers"]
    args.alive_workers = min(args.alive_workers, plan["alive_workers"]) if args.alive_workers else plan["alive_workers"]
    return plan


def current_resource_share():
    """返回最近一次记录的资源占用上限比例。"""
    return _ACTIVE_SHARE


def kernel_gomaxprocs(share=None, cores=None):
    """计算单个内核子进程 (mihomo / sing-box) 允许使用的最大 Go 调度线程数。"""
    effective = _ACTIVE_SHARE if share is None else share
    usable = budget(share=effective, cores=cores, memory_gb=None)["cores"]
    return max(1, min(4, usable // 2 or 1))


def apply_cpu_limit(share=MAX_RESOURCE_SHARE, cores=None):
    """在操作系统层面为当前进程及其后续子进程施加硬性 CPU 占比上限。"""
    global _ACTIVE_SHARE, _JOB_HANDLE
    share = min(max(MAX_RESOURCE_SHARE if share is None else share, 0.05), MAX_RESOURCE_SHARE)
    _ACTIVE_SHARE = share
    try:
        if sys.platform == "win32":
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
            k32.CreateJobObjectW.restype = wt.HANDLE
            k32.SetInformationJobObject.argtypes = [wt.HANDLE, wt.INT, wt.LPVOID, wt.DWORD]
            k32.SetInformationJobObject.restype = wt.BOOL
            k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
            k32.AssignProcessToJobObject.restype = wt.BOOL
            k32.GetCurrentProcess.argtypes = []
            k32.GetCurrentProcess.restype = wt.HANDLE
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL

            # 0x1 = ENABLE, 0x4 = HARD_CAP; CpuRate 以万分比为单位 (60% -> 6000)
            info = _JobCpuRateControlInfo(0x1 | 0x4, max(100, min(10000, int(round(share * 10000)))))
            if _JOB_HANDLE is None:
                job = k32.CreateJobObjectW(None, None)
                if not job:
                    return False
                if not k32.SetInformationJobObject(job, 15, ctypes.byref(info), ctypes.sizeof(info)):
                    k32.CloseHandle(job)
                    return False
                if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
                    k32.CloseHandle(job)
                    return False
                _JOB_HANDLE = job
                return True
            return bool(k32.SetInformationJobObject(_JOB_HANDLE, 15, ctypes.byref(info), ctypes.sizeof(info)))
        if hasattr(os, "sched_setaffinity"):
            usable = budget(share=share, cores=cores, memory_gb=None)["cores"]
            avail = sorted(os.sched_getaffinity(0))
            if usable < len(avail):
                os.sched_setaffinity(0, avail[:usable])
            return True
    except (OSError, AttributeError):
        return False
    return False


def lower_priority():
    """把当前进程设为低于正常优先级 (Windows: BELOW_NORMAL_PRIORITY_CLASS；其他平台 nice +5)。"""
    try:
        if sys.platform == "win32":
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x00004000)
        else:
            os.nice(5)
    except (OSError, AttributeError):
        pass
