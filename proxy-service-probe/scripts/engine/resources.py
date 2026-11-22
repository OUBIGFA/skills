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
import os
import sys

MAX_RESOURCE_SHARE = 0.6
CHROMIUM_GB = 0.6
CORES_PER_BROWSER = 3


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
    """按预算填充或压低并发参数，返回预算字典。"""
    plan = budget(getattr(args, "resource_share", MAX_RESOURCE_SHARE))
    args.workers = min(args.workers, plan["browsers"]) if args.workers else plan["browsers"]
    args.alive_workers = min(args.alive_workers, plan["alive_workers"]) if args.alive_workers else plan["alive_workers"]
    return plan


def lower_priority():
    """把当前进程设为低于正常优先级 (Windows: BELOW_NORMAL_PRIORITY_CLASS；其他平台 nice +5)。"""
    try:
        if sys.platform == "win32":
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x00004000)
        else:
            os.nice(5)
    except (OSError, AttributeError):
        pass
