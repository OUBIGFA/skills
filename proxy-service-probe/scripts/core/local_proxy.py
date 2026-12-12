# -*- coding: utf-8 -*-
"""
本地代理端点自动探测与解析模块 (core.local_proxy)

根据当前主机实际运行环境动态选用可用的本地代理端点，避免写死单一端口：
1. 显式禁用值 ("direct", "none", "off", "false") -> None（直连/走系统 TUN 路由）
2. 显式配置的端点（远端地址直接使用；本地回环地址先探活，未监听则自动回退探测）
3. 进程环境变量 (HTTPS_PROXY / HTTP_PROXY / ALL_PROXY)
4. 操作系统系统代理 (urllib.request.getproxies()，Windows 自动读取系统代理配置)
5. 本机常见代理客户端端口探活 (7897, 7890, 10809, 10808, 2080, 2081, 7891, 3067, 24999, 1080, 1081)
6. 无可用本地代理端口 -> None（走系统路由/TUN 或直连）
"""
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional, Tuple

COMMON_LOCAL_PROXY_PORTS: Tuple[int, ...] = (
    7897,   # Clash Verge Rev / Mihomo Party
    7890,   # Clash / Mihomo 默认 mixed-port
    10809,  # v2rayN HTTP
    10808,  # v2rayN / v2rayA mixed/SOCKS
    2080,   # Nekoray / NekoBox
    2081,   # Nekoray HTTP
    7891,   # Clash SOCKS/backup
    3067,   # 常见自定义端口
    24999,  # 常见本地客户端端口
    1080,   # 通用 SOCKS/HTTP
    1081,   # 通用 HTTP 备用
)

_DIRECT_KEYWORDS = {"direct", "none", "off", "false"}
_AUTO_KEYWORDS = {"", "auto"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

_CACHE_TTL_SECONDS = 60.0
_CACHE_LOCK = threading.Lock()
_PROXY_CACHE: Dict[str, Tuple[float, Optional[str]]] = {}


def clear_proxy_cache() -> None:
    """清空本机代理探测缓存（主要供测试或网络切换后使用）。"""
    with _CACHE_LOCK:
        _PROXY_CACHE.clear()


def normalize_proxy_url(raw: Optional[str]) -> Optional[str]:
    """规范化代理 URL；无 scheme 时默认补齐 http://。"""
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if "://" not in val:
        val = f"http://{val}"
    return val


def _extract_host_port(proxy_url: str) -> Tuple[Optional[str], Optional[int]]:
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port
        if port is None:
            if parsed.scheme in ("http",):
                port = 80
            elif parsed.scheme in ("https",):
                port = 443
            elif parsed.scheme in ("socks5", "socks5h", "socks4", "socks4a"):
                port = 1080
        return host, port
    except Exception:
        return None, None


def _is_loopback_host(host: Optional[str]) -> bool:
    if not host:
        return False
    return host.lower() in _LOOPBACK_HOSTS


def is_local_port_open(host: str, port: int, timeout: float = 0.15) -> bool:
    """快速检测本机 TCP 端口是否处于监听状态。"""
    target_host = "127.0.0.1" if host in ("0.0.0.0", "localhost") else host
    try:
        with socket.create_connection((target_host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _is_proxy_usable(proxy_url: Optional[str],
                     probe_fn: Callable[[str, int], bool]) -> Optional[str]:
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        return None
    host, port = _extract_host_port(norm)
    if not host or not port:
        return None
    if _is_loopback_host(host):
        return norm if probe_fn(host, port) else None
    return norm


def _detect_env_proxy(probe_fn: Callable[[str, int], bool]) -> Optional[str]:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        raw = os.environ.get(key)
        usable = _is_proxy_usable(raw, probe_fn)
        if usable:
            return usable
    return None


def _detect_system_proxy(probe_fn: Callable[[str, int], bool]) -> Optional[str]:
    try:
        sys_proxies = urllib.request.getproxies() or {}
    except Exception:
        return None
    for scheme in ("https", "http", "all"):
        raw = sys_proxies.get(scheme)
        usable = _is_proxy_usable(raw, probe_fn)
        if usable:
            return usable
    return None


def _detect_common_local_proxy(probe_fn: Callable[[str, int], bool]) -> Optional[str]:
    for port in COMMON_LOCAL_PROXY_PORTS:
        if probe_fn("127.0.0.1", port):
            return f"http://127.0.0.1:{port}"
    return None


def resolve_local_proxy(
    configured: Optional[str] = None,
    *,
    probe_fn: Optional[Callable[[str, int], bool]] = None,
    use_cache: bool = True,
) -> Optional[str]:
    """
    解析当前本机实际可用的代理端点。

    Args:
        configured: 配置文件或命令行传入的代理值（支持 None / "" / "auto" / "direct" / 具体 URL）。
        probe_fn: 可选的 (host, port) -> bool 探活函数（便于单元测试注入）。
        use_cache: 是否启用进程内短时缓存（注入自定义 probe_fn 时自动禁用缓存）。
    Returns:
        可用的代理 URL 字符串；若需直连/走系统 TUN 路由则返回 None。
    """
    raw = (configured or "").strip()
    lower = raw.lower()
    if lower in _DIRECT_KEYWORDS:
        return None

    custom_probe = probe_fn is not None
    checker = probe_fn or is_local_port_open

    if use_cache and not custom_probe:
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _PROXY_CACHE.get(raw)
            if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
                return cached[1]

    resolved: Optional[str] = None

    # 1. 优先验证显式配置的代理端点
    if lower not in _AUTO_KEYWORDS:
        resolved = _is_proxy_usable(raw, checker)

    # 2. 进程环境变量
    if not resolved:
        resolved = _detect_env_proxy(checker)

    # 3. 操作系统系统代理（如 Windows 注册表代理）
    if not resolved:
        resolved = _detect_system_proxy(checker)

    # 4. 本机常见代理客户端端口探活
    if not resolved:
        resolved = _detect_common_local_proxy(checker)

    if use_cache and not custom_probe:
        with _CACHE_LOCK:
            _PROXY_CACHE[raw] = (time.monotonic(), resolved)

    return resolved
