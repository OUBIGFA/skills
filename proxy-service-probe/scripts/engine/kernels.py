# -*- coding: utf-8 -*-
"""
测试内核适配：mihomo / sing-box 定位、临时监听生成、分片启动与被拒节点二分隔离、物理网卡探测与直连中继。

两种内核共用同一套生命周期 (kernel_process) 与分片隔离 (start_isolated)；适配器只决定节点配置如何写成内核配置。
所有监听只绑定 127.0.0.1 动态端口并避让常见客户端端口；内核关闭 TUN，有物理网卡时出站绑定该网卡。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from copy import deepcopy

import yaml

from . import resources

# 常见代理客户端默认端口黑名单 (杜绝与本地正在运行的 Karing, Sing-box, Clash/Mihomo, Xray 产生端口冲突)
BLACKLIST_PORTS = frozenset({
    53, 1053, 2080, 2081, 3067, 5353, 7890, 7891, 7892, 7893, 7894, 7895, 9090, 10808, 10809, 24999
})

SKILL_CORE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "core")

_VIRTUAL_IFACE_RE = re.compile(
    r'TUN|Wintun|Virtual|TAP|Sing-box|Karing|Clash|Mihomo|Tailscale|WireGuard|'
    r'ZeroTier|VPN|Loopback|vEthernet|Hyper-V|VMware|VirtualBox|WSL|Docker|Npcap',
    re.IGNORECASE
)
_TUN_IFACE_RE = re.compile(
    r'TUN|Wintun|Karing|Clash|Mihomo|Sing-box|WireGuard|Tailscale|ZeroTier',
    re.IGNORECASE
)
_PHYSICAL_IF_TYPES = frozenset({6, 71})  # IF_TYPE_ETHERNET_CSMACD (6), IF_TYPE_IEEE80211 (71)
_TUN_IF_TYPES = frozenset({53, 131})      # IF_TYPE_PROP_VIRTUAL (53), IF_TYPE_TUNNEL (131)
_WIN32_IFACE_CACHE = None


class _MIB_IPFORWARDROW(ctypes.Structure):
    _fields_ = [
        ("dwForwardDest", wt.DWORD),
        ("dwForwardMask", wt.DWORD),
        ("dwForwardPolicy", wt.DWORD),
        ("dwForwardNextHop", wt.DWORD),
        ("dwForwardIfIndex", wt.DWORD),
        ("dwForwardType", wt.DWORD),
        ("dwForwardProto", wt.DWORD),
        ("dwForwardAge", wt.DWORD),
        ("dwForwardNextHopAS", wt.DWORD),
        ("dwForwardMetric1", wt.DWORD),
        ("dwForwardMetric2", wt.DWORD),
        ("dwForwardMetric3", wt.DWORD),
        ("dwForwardMetric4", wt.DWORD),
        ("dwForwardMetric5", wt.DWORD),
    ]


class _IP_ADAPTER_ADDRESSES_PREFIX(ctypes.Structure):
    _fields_ = [
        ("Length", wt.ULONG),
        ("IfIndex", wt.DWORD),
        ("Next", ctypes.c_void_p),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.c_void_p),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", wt.LPWSTR),
        ("Description", wt.LPWSTR),
        ("FriendlyName", wt.LPWSTR),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wt.DWORD),
        ("Flags", wt.DWORD),
        ("Mtu", wt.DWORD),
        ("IfType", wt.DWORD),
        ("OperStatus", wt.DWORD),
    ]


def find_mihomo_bin(custom_path=None):
    """寻找可用的 Mihomo 可执行文件。"""
    if custom_path and os.path.isfile(custom_path) and os.access(custom_path, os.X_OK):
        return os.path.abspath(custom_path)

    env_bin = os.environ.get("MIHOMO_BIN")
    if env_bin and os.path.isfile(env_bin):
        return os.path.abspath(env_bin)

    # 优先检查工作目录或上级目录的 _temp/mihomo.exe 或 _temp/mihomo
    candidates = [
        os.path.join(os.getcwd(), "_temp", "mihomo.exe"),
        os.path.join(os.getcwd(), "_temp", "mihomo"),
        os.path.join(os.path.dirname(os.getcwd()), "_temp", "mihomo.exe"),
        os.path.join(os.path.dirname(os.getcwd()), "_temp", "mihomo"),
        # 技能自带内核: Windows 用 core/mihomo.exe，Linux (如 GitHub Actions) 用 core/mihomo
        os.path.join(SKILL_CORE_DIR, "mihomo.exe" if sys.platform == "win32" else "mihomo"),
    ]
    for cand in candidates:
        if os.path.isfile(cand) and (sys.platform == "win32" or os.access(cand, os.X_OK)):
            return os.path.abspath(cand)

    # 环境变量 PATH 中查找
    found = shutil.which("mihomo") or shutil.which("mihomo.exe")
    if found:
        return os.path.abspath(found)

    return None


def get_free_port(avoid_ports=None):
    """获取一个未被占用的本地 TCP 端口，自动避开常用客户端默认端口与已分配端口。"""
    avoid = set(avoid_ports or ()) | BLACKLIST_PORTS
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(('127.0.0.1', 0))
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            port = s.getsockname()[1]
            if port not in avoid:
                return port
    return port


def clear_physical_interface_cache():
    """清理 Windows 自动探测物理网卡的模块级缓存（供测试或网络变更后调用）。"""
    global _WIN32_IFACE_CACHE
    _WIN32_IFACE_CACHE = None


def _win32_network_topology():
    """
    通过 Win32 iphlpapi.dll (GetIpForwardTable + GetAdaptersAddresses) 读取当前活跃网卡与默认路由 (< 20ms)。
    返回 (physical_iface_name_or_None, has_active_tun) 或在 API 失败时返回 None。
    """
    if sys.platform != "win32":
        return None
    try:
        iphlpapi = ctypes.windll.iphlpapi

        # 1. 查询 IPv4 路由表，识别 0.0.0.0/0 物理默认网关路由与 0.0.0.0/1 + 128.0.0.0/1 TUN 分流路由
        fsize = wt.DWORD(0)
        iphlpapi.GetIpForwardTable(None, ctypes.byref(fsize), False)
        if fsize.value <= 4:
            return None
        fbuf = ctypes.create_string_buffer(fsize.value)
        if iphlpapi.GetIpForwardTable(fbuf, ctypes.byref(fsize), False) != 0:
            return None
        num_routes = struct.unpack_from("<I", fbuf.raw, 0)[0]
        row_size = ctypes.sizeof(_MIB_IPFORWARDROW)
        default_route_metrics = {}
        tun_route_ifaces = set()
        for idx in range(num_routes):
            offset = 4 + idx * row_size
            if offset + row_size > len(fbuf.raw):
                break
            row = _MIB_IPFORWARDROW.from_buffer_copy(fbuf.raw, offset)
            if row.dwForwardDest == 0 and row.dwForwardMask == 0 and row.dwForwardNextHop != 0:
                cur = default_route_metrics.get(row.dwForwardIfIndex)
                if cur is None or row.dwForwardMetric1 < cur:
                    default_route_metrics[row.dwForwardIfIndex] = row.dwForwardMetric1
            elif (row.dwForwardDest == 0 and row.dwForwardMask == 128) or (
                    row.dwForwardDest == 128 and row.dwForwardMask == 128):
                # 0.0.0.0/1 或 128.0.0.0/1 (网络字节序 128.0.0.0 小端=128)
                tun_route_ifaces.add(row.dwForwardIfIndex)

        # 2. 枚举 UP 状态适配器 (AF_INET=2, GAA_FLAG_INCLUDE_GATEWAYS=0x80)
        asize = wt.ULONG(0)
        iphlpapi.GetAdaptersAddresses(2, 0x0080, None, None, ctypes.byref(asize))
        if asize.value <= 0:
            return None
        abuf = ctypes.create_string_buffer(asize.value)
        if iphlpapi.GetAdaptersAddresses(2, 0x0080, None, abuf, ctypes.byref(asize)) != 0:
            return None

        up_adapters = []
        ptr = ctypes.addressof(abuf)
        while ptr:
            aa = _IP_ADAPTER_ADDRESSES_PREFIX.from_address(ptr)
            if aa.OperStatus == 1:
                up_adapters.append((
                    int(aa.IfIndex),
                    (aa.FriendlyName or "").strip(),
                    (aa.Description or "").strip(),
                    int(aa.IfType),
                    int(aa.PhysicalAddressLength),
                ))
            ptr = aa.Next

        has_tun = bool(tun_route_ifaces) or any(
            if_type in _TUN_IF_TYPES or _TUN_IFACE_RE.search(fname) or _TUN_IFACE_RE.search(desc)
            for _, fname, desc, if_type, _ in up_adapters
        )

        physical_candidates = []
        for if_index, fname, desc, if_type, mac_len in up_adapters:
            if not fname:
                continue
            if if_type not in _PHYSICAL_IF_TYPES or mac_len <= 0:
                continue
            if if_index in tun_route_ifaces:
                continue
            if _VIRTUAL_IFACE_RE.search(fname) or (desc and _VIRTUAL_IFACE_RE.search(desc)):
                continue
            metric = default_route_metrics.get(if_index)
            physical_candidates.append((0 if metric is not None else 1, metric if metric is not None else 999999, fname))

        if not physical_candidates:
            return None, has_tun
        physical_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        return physical_candidates[0][2], has_tun
    except Exception:
        return None


def detect_active_tun():
    """检测本机是否存在活跃的 TUN 虚拟网卡或 TUN 劫持分流路由。"""
    if sys.platform != "win32":
        return False
    topo = _win32_network_topology()
    if topo is not None:
        return bool(topo[1])
    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-NetAdapter | Where-Object Status -eq 'Up' | ForEach-Object { \"$($_.Name)|$($_.InterfaceDescription)\" }"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if _TUN_IFACE_RE.search(line):
                    return True
    except Exception:
        pass
    return False


def detect_physical_interface(refresh=False):
    """
    自动检测当前联网的物理网卡名称 (例如 WLAN 或 以太网)。
    避开 Karing、Sing-box、Clash 等客户端创建的虚拟 TUN 网卡。
    """
    global _WIN32_IFACE_CACHE
    env_iface = os.environ.get("FREENODE_TEST_INTERFACE") or os.environ.get("PROXY_PROBE_INTERFACE")
    if env_iface:
        return env_iface.strip()

    if sys.platform != "win32":
        return None

    if not refresh and _WIN32_IFACE_CACHE is not None:
        return _WIN32_IFACE_CACHE or None

    topo = _win32_network_topology()
    if topo is not None:
        if topo[0]:
            _WIN32_IFACE_CACHE = topo[0]
            return topo[0]
        _WIN32_IFACE_CACHE = ""
        return None

    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.HardwareInterface -eq $true } | "
            "ForEach-Object { \"$($_.Name)|$($_.InterfaceDescription)\" }"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                raw = line.strip()
                if not raw:
                    continue
                name, _, desc = raw.partition("|")
                name, desc = name.strip(), desc.strip()
                if not name:
                    continue
                if _VIRTUAL_IFACE_RE.search(name) or (desc and _VIRTUAL_IFACE_RE.search(desc)):
                    continue
                _WIN32_IFACE_CACHE = name
                return name
    except Exception:
        pass

    return None


def resolve_physical_interface(explicit_iface=None, fail_on_tun_without_iface=True):
    """
    解析并校验本次测试使用的物理网卡。
    若在 Windows 下检测到活跃 TUN 却无法确定物理网卡，拒绝静默回退走系统路由（否则直连测试会经本机 TUN 泄露，
    导致不能直连的落地节点被误判为直连）。
    """
    if explicit_iface:
        return str(explicit_iface).strip()
    iface = detect_physical_interface()
    if iface:
        return iface
    if fail_on_tun_without_iface and sys.platform == "win32" and detect_active_tun():
        raise RuntimeError(
            "检测到本机存在活跃 TUN 虚拟网卡，但未能自动识别物理网卡；"
            "继续测试会导致直连流量走本机 TUN 泄露（误将落地节点判为直连），请通过 --iface 显式指定物理网卡名称（如 --iface WLAN）。"
        )
    return None


def wait_port_open(port, timeout=8.0, proc=None):
    """等待本地端口开始接受 TCP 连接；给出 proc 时进程提前退出 (如配置被拒) 立即返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(0.1)
    return False


@contextmanager
def node_listeners(items, anchor_front=None, is_landing=False, iface=None, mihomo_bin=None):
    """
    为一组节点启动临时 Mihomo 混合监听。
    items: 可以是 proxy 字典列表，或 (proxy, extra) 元组列表。
    anchor_front: 落地节点使用的固定前置跳板节点字典。
    is_landing: 是否是落地链式测试。
    iface: 绑定的物理网卡（如 WLAN / 以太网），若未指定则尝试自动探测，用于绕开本地 TUN 接管。
    mihomo_bin: 指定的内核可执行文件路径。

    yields: [(port, proxy, extra...), ...]
    """
    binary = find_mihomo_bin(mihomo_bin)
    if not binary:
        raise RuntimeError("未检测到可用的 Mihomo 内核，请确认系统 PATH 或 _temp/mihomo.exe 存在。")

    if not items:
        yield []
        return

    # 若未显式指定网卡，则尝试自动探测物理网卡以防 TUN 劫持
    effective_iface = iface or detect_physical_interface()

    # 解析元素
    normalized = []
    for item in items:
        if isinstance(item, tuple):
            proxy = item[0]
            rest = item[1:]
        else:
            proxy = item
            rest = ()
        normalized.append((proxy, rest))

    # 分配端口与构造监听器
    targets = []
    listeners = []
    proxies_to_load = []
    used_ports = set()

    # 规范化名称防冲突
    front_name = "🛡️_Front_Anchor"
    if is_landing and anchor_front:
        front_proxy = deepcopy(anchor_front)
        front_proxy["name"] = front_name
        front_proxy.pop("dialer-proxy", None)
        front_proxy.pop("interface-name", None)
        front_proxy.pop("routing-mark", None)
        proxies_to_load.append(front_proxy)

    for idx, (proxy, rest) in enumerate(normalized):
        port = get_free_port(avoid_ports=used_ports)
        used_ports.add(port)
        proxy_copy = deepcopy(proxy)
        unique_name = f"node_{idx}_{proxy_copy.get('name', 'unnamed')}"
        proxy_copy["name"] = unique_name
        proxy_copy.pop("interface-name", None)
        proxy_copy.pop("routing-mark", None)

        if is_landing and anchor_front:
            proxy_copy["dialer-proxy"] = front_name
        else:
            proxy_copy.pop("dialer-proxy", None)

        proxies_to_load.append(proxy_copy)
        listeners.append({
            "name": f"mixed_{idx}",
            "type": "mixed",
            "listen": "127.0.0.1",
            "port": port,
            "proxy": unique_name
        })
        targets.append((port, proxy, *rest))

    ports = [targets[0][0]] + ([targets[-1][0]] if len(targets) > 1 else [])
    with _run_mihomo(binary, _mihomo_config(listeners, proxies_to_load, effective_iface), ports):
        yield targets


def _mihomo_config(listeners, proxies, iface):
    """临时实例配置: 强制关闭 TUN、仅监听 127.0.0.1；指定网卡时所有出站 (含 DIRECT) 绑定该网卡以绕开本机 TUN。"""
    config = {
        "port": 0,
        "socks-port": 0,
        "mode": "rule",
        "log-level": "warning",
        "allow-lan": False,
        "unified-delay": True,
        "tcp-concurrent": True,
        "tun": {"enable": False},
        "dns": {
            "enable": True,
            "listen": "127.0.0.1:0",
            "enhanced-mode": "redir-host",
            "default-nameserver": ["223.5.5.5", "119.29.29.29"],
            "proxy-server-nameserver": [
                "https://223.5.5.5/dns-query",
                "https://223.6.6.6/dns-query",
                "https://1.1.1.1/dns-query"
            ],
            "nameserver": [
                "https://223.5.5.5/dns-query",
                "https://223.6.6.6/dns-query",
                "https://1.1.1.1/dns-query"
            ]
        },
        "listeners": listeners,
        "proxies": proxies,
        "rules": ["MATCH,DIRECT"]
    }
    if iface:
        config["interface-name"] = iface
    return config


class KernelStartError(RuntimeError):
    """临时内核 (mihomo / sing-box) 未能启动 (多为某个节点配置被内核拒绝)，message 带内核日志末尾。"""


_ERROR_LINE = re.compile(r"level=(?:error|fatal)|\b(?:FATAL|ERROR)\b")


def _log_tail(path, limit=300):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.strip() for line in f if line.strip()]
    except OSError:
        return ""
    errors = [line for line in lines if _ERROR_LINE.search(line)]
    return (errors or lines)[-1][-limit:] if (errors or lines) else ""


def _kernel_env():
    """限制内核子进程 (Go 运行时) 的并发 OS 线程数，避免多分片把全机逻辑核心打满。"""
    env = os.environ.copy()
    cap = resources.kernel_gomaxprocs()
    try:
        existing = int(env.get("GOMAXPROCS", ""))
    except (TypeError, ValueError):
        existing = 0
    if not (1 <= existing <= cap):
        env["GOMAXPROCS"] = str(cap)
    return env


@contextmanager
def kernel_process(label, command, config_name, config_text, ports, controller=None, monitor=None):
    """
    写入配置并启动临时内核进程 (mihomo 与 sing-box 共用)，等待全部监听端口就绪；退出时先终止进程再删临时目录。
    command(临时目录, 配置路径) 返回启动参数；controller=(端口, 密钥) 时就绪后把其 /traffic 流量统计接入 monitor。
    进程提前退出抛出 KernelStartError，端口迟迟未就绪抛出 TimeoutError，均带内核日志末尾。
    """
    tmp_dir = tempfile.mkdtemp(prefix=f"{label.lower().replace('-', '')}_probe_")
    cfg_path = os.path.join(tmp_dir, config_name)
    log_path = os.path.join(tmp_dir, "kernel.log")
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(config_text)

    proc = None
    log_file = open(log_path, "wb")
    try:
        proc = subprocess.Popen(command(tmp_dir, cfg_path), stdout=log_file, stderr=subprocess.STDOUT,
                                env=_kernel_env())
        for p in list(ports) + ([controller[0]] if controller else []):
            if not wait_port_open(p, timeout=12.0, proc=proc):
                detail = _log_tail(log_path)
                if proc.poll() is not None:
                    raise KernelStartError(f"{label} 启动失败: {detail or f'退出码 {proc.returncode}'}")
                raise TimeoutError(f"{label} 临时监听端口 {p} 启动超时 {detail}".strip())
        if controller and monitor is not None:
            monitor.watch(*controller)
        yield
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        log_file.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@contextmanager
def _run_mihomo(binary, config, ports, monitor=None):
    """
    启动临时 mihomo 并等待端口就绪。给出 monitor (TrafficMonitor) 时开启仅本机可达、带随机密钥的
    external-controller，并接入 /traffic 流量统计。
    """
    config = dict(config)
    controller = None
    if monitor is not None:
        controller = (get_free_port(avoid_ports=ports), secrets.token_hex(12))
        config["external-controller"] = f"127.0.0.1:{controller[0]}"
        config["secret"] = controller[1]
    with kernel_process("Mihomo", lambda tmp_dir, cfg_path: [binary, "-d", tmp_dir, "-f", cfg_path], "config.yaml",
                        yaml.safe_dump(config, allow_unicode=True), ports, controller=controller, monitor=monitor):
        yield


def _listener_config(entries, iface):
    """
    entries: [(key, proxy, front)]，front 为 None 表示直连，否则为该节点经过的前置节点字典 (dialer-proxy 链)。
    每个节点一个 mixed 监听；同一前置只加载一次。返回 (配置, {key: 端口})。
    """
    proxies, listeners, ports, fronts = [], [], {}, {}
    used = set()
    for idx, (key, proxy, front) in enumerate(entries):
        node = deepcopy(proxy)
        node["name"] = f"node_{idx}"
        node.pop("dialer-proxy", None)
        node.pop("interface-name", None)
        node.pop("routing-mark", None)
        if front is not None:
            front_id = id(front)
            if front_id not in fronts:
                front_copy = deepcopy(front)
                front_copy["name"] = f"front_{len(fronts)}"
                front_copy.pop("dialer-proxy", None)
                front_copy.pop("interface-name", None)
                front_copy.pop("routing-mark", None)
                fronts[front_id] = front_copy["name"]
                proxies.append(front_copy)
            node["dialer-proxy"] = fronts[front_id]
        proxies.append(node)
        port = get_free_port(avoid_ports=used)
        used.add(port)
        ports[key] = port
        listeners.append({"name": f"mixed_{idx}", "type": "mixed", "listen": "127.0.0.1", "port": port,
                          "proxy": node["name"]})
    return _mihomo_config(listeners, proxies, iface), ports


def start_isolated(stack, entries, launch_group, shard_size=64):
    """
    entries 每 shard_size 个起一个临时内核实例，存活到 stack 关闭为止 (mihomo 与 sing-box 共用)。
    某个节点配置被内核拒绝时整组二分重试，只把真正无法加载的节点单独剔除，不连累同组其他节点。
    launch_group(group) 返回 (未进入的上下文管理器, {key: 端口})。返回 ({key: 端口}, {key: 失败原因})。
    """
    ports, failed = {}, {}

    def launch(group):
        if not group:
            return
        context, group_ports = launch_group(group)
        try:
            stack.enter_context(context)
            ports.update(group_ports)
        except (KernelStartError, TimeoutError) as error:
            if len(group) == 1:
                failed[group[0][0]] = f"内核无法加载该节点配置: {error}"
                return
            middle = len(group) // 2
            launch(group[:middle])
            launch(group[middle:])

    entries = list(entries)
    size = max(1, shard_size)
    for start in range(0, len(entries), size):
        launch(entries[start:start + size])
    return ports, failed


def start_node_group(stack, entries, iface=None, mihomo_bin=None, monitor=None, shard_size=64):
    """
    在 ExitStack 中为 entries 启动临时 mihomo 监听，存活到 stack 关闭为止 (供测活、服务检测、测速各阶段复用)。
    分片与被拒节点的二分隔离见 start_isolated。返回 ({key: 端口}, {key: 失败原因})。
    """
    binary = find_mihomo_bin(mihomo_bin)
    if not binary:
        raise RuntimeError("未检测到可用的 Mihomo 内核，请确认系统 PATH 或 _temp/mihomo.exe 存在。")
    effective_iface = iface or detect_physical_interface()

    def launch_group(group):
        config, group_ports = _listener_config(group, effective_iface)
        return _run_mihomo(binary, config, list(group_ports.values()), monitor=monitor), group_ports

    return start_isolated(stack, entries, launch_group, shard_size)


class MihomoKernel:
    """mihomo 内核适配器：交给内核的节点配置即 Clash 节点字典。"""
    label = "mihomo"

    def __init__(self, binary, iface=None):
        self.binary = binary
        self.iface = iface

    @staticmethod
    def node(proxy):
        return proxy

    def start(self, stack, entries, monitor=None, shard_size=64):
        return start_node_group(stack, entries, iface=self.iface, mihomo_bin=self.binary, monitor=monitor,
                                shard_size=shard_size)


@contextmanager
def direct_listener(iface=None, mihomo_bin=None):
    """
    启动只走 DIRECT 的临时监听，出站与节点测试绑定同一物理网卡 (未指定时自动探测)。
    经它测得的是本机真实的物理直连出口：即使本机客户端开着 TUN/系统代理并正在使用某个节点，
    也不会把该节点的出口误当成本机出口。yields 监听端口。
    """
    binary = find_mihomo_bin(mihomo_bin)
    if not binary:
        raise RuntimeError("未检测到可用的 Mihomo 内核，请确认系统 PATH 或 _temp/mihomo.exe 存在。")
    port = get_free_port()
    # 也作 sing-box 流水线的物理直连中继，需转发 hysteria2/tuic 等 UDP 节点
    listeners = [{"name": "direct_baseline", "type": "mixed", "listen": "127.0.0.1", "port": port, "udp": True,
                  "proxy": "DIRECT"}]
    with _run_mihomo(binary, _mihomo_config(listeners, [], iface or detect_physical_interface()), [port]):
        yield port


# ---------------- sing-box ----------------
SUPPORTED_TYPES = {'vless', 'vmess', 'trojan', 'shadowsocks', 'hysteria2', 'tuic', 'http', 'socks', 'wireguard', 'hysteria'}
STRIP_OUTBOUND_FIELDS = {'domain_resolver', 'tls_fragment', 'detour'}
VALID_FINGERPRINTS = {'chrome', 'firefox', 'safari', 'ios', 'android', 'edge', '360', 'qq', 'random'}



def find_singbox_bin(custom_path=None):
    """寻找可用的 sing-box 可执行文件。"""
    if custom_path and os.path.isfile(custom_path):
        return os.path.abspath(custom_path)

    env_bin = os.environ.get("SINGBOX_BIN")
    if env_bin and os.path.isfile(env_bin):
        return os.path.abspath(env_bin)

    candidates = [
        os.path.join(SKILL_CORE_DIR, "sing-box.exe" if sys.platform == "win32" else "sing-box"),
        os.path.join(os.getcwd(), "bin", "sing-box.exe"),
        os.path.join(os.getcwd(), "bin", "sing-box"),
        os.path.join(os.getcwd(), "_temp", "sing-box.exe"),
        os.path.join(os.getcwd(), "_temp", "sing-box"),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return os.path.abspath(cand)

    found = shutil.which("sing-box") or shutil.which("sing-box.exe")
    if found:
        return os.path.abspath(found)

    return None


def clean_node_for_singbox(node):
    """
    清洗待测节点，过滤掉 sing-box 1.10+ 不支持的协议或传输层，
    并剔除可能导致 FATAL 的快照定制字段（tls_tricks、fingerprint: custom 等）。
    """
    if not isinstance(node, dict):
        return None
    t = str(node.get("type", "")).lower()
    if t not in SUPPORTED_TYPES:
        return None

    tr = node.get("transport", {})
    if tr and isinstance(tr, dict) and tr.get("type") in ("xhttp", "splithttp"):
        return None

    clean = {k: v for k, v in node.items() if k not in STRIP_OUTBOUND_FIELDS}
    if 'tls' in clean and isinstance(clean['tls'], dict):
        clean['tls'] = deepcopy(clean['tls'])
        clean['tls'].pop('tls_tricks', None)
        utls = clean['tls'].get('utls')
        if isinstance(utls, dict) and utls.get('fingerprint'):
            fp = str(utls.get('fingerprint', '')).lower()
            if fp not in VALID_FINGERPRINTS:
                clean['tls']['utls']['fingerprint'] = 'chrome'
    return clean


def _port_allocator():
    """动态申请空闲端口，自动避让常用代理客户端端口黑名单与本批已分配端口。"""
    used = set()

    def next_port():
        port = get_free_port(avoid_ports=used)
        used.add(port)
        return port
    return next_port


def apply_physical_relay(outbounds, relay):
    """
    本机 TUN 接管系统路由时，让节点出站 (含节点前置) 经绑定物理网卡的本地 SOCKS 中继出网。
    sing-box 1.14 在 Windows 上开着外部 TUN 时 bind_interface/default_interface 不生效 (实测连不通)，
    不经中继则测试流量会先经过本机客户端正在使用的节点，测速与属地都会失真。
    已有 detour 的落地节点经前置出网；回环地址上的出站无需中继。
    """
    if not relay:
        return outbounds
    for out in outbounds:
        if out.get("detour") or out.get("type") in ("direct", "wireguard"):
            continue
        if str(out.get("server", "")).startswith("127."):
            continue
        out["detour"] = "physical-relay"
    outbounds.append({"type": "socks", "tag": "physical-relay", "server": relay[0], "server_port": int(relay[1])})
    return outbounds


def _singbox_listener_config(entries, relay=None):
    """
    entries: [(key, 节点出站, 前置出站或 None)]。每个节点一个 127.0.0.1 mixed 入站，按入站路由到该节点；
    经前置的节点以 detour 链到前置，同一前置只加载一次。relay 见 apply_physical_relay。返回 (配置, {key: 端口})。
    """
    inbounds, outbounds, rules, ports, fronts = [], [], [], {}, {}
    next_port = _port_allocator()
    for idx, (key, node, front) in enumerate(entries):
        out = deepcopy(node)
        out["tag"] = f"node_{idx}"
        out.pop("detour", None)
        if front is not None:
            if id(front) not in fronts:
                anchor = deepcopy(front)
                anchor["tag"] = f"front_{len(fronts)}"
                anchor.pop("detour", None)
                fronts[id(front)] = anchor["tag"]
                outbounds.append(anchor)
            out["detour"] = fronts[id(front)]
        outbounds.append(out)
        ports[key] = next_port()
        inbounds.append({"type": "mixed", "tag": f"in_{idx}", "listen": "127.0.0.1", "listen_port": ports[key]})
        rules.append({"inbound": [f"in_{idx}"], "outbound": out["tag"]})
    apply_physical_relay(outbounds, relay)
    outbounds.append({"type": "direct", "tag": "direct-out"})
    config = {
        "log": {"level": "warn"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules, "final": "direct-out"},
        "dns": {
            "servers": [{"tag": "dns-main", "type": "udp", "server": "223.5.5.5"}],
            "strategy": "ipv4_only"
        }
    }
    return config, ports


@contextmanager
def _run_singbox(binary, config, ports, monitor=None):
    """
    启动临时 sing-box 并等待端口就绪。给出 monitor (TrafficMonitor) 时开启仅本机可达、带随机密钥的
    Clash API，接入与 mihomo 相同的 /traffic 流量统计 (sing-box 官方构建含 with_clash_api)。
    """
    config = dict(config)
    controller = None
    if monitor is not None:
        controller = (get_free_port(avoid_ports=ports), secrets.token_hex(12))
        config["experimental"] = {"clash_api": {"external_controller": f"127.0.0.1:{controller[0]}",
                                                "secret": controller[1]}}
    with kernel_process("sing-box",
                        lambda tmp_dir, cfg_path: [binary, "run", "-D", tmp_dir, "--disable-color", "-c", cfg_path],
                        "config.json", json.dumps(config, ensure_ascii=False, indent=2), ports,
                        controller=controller, monitor=monitor):
        yield


def start_singbox_group(stack, entries, singbox_bin=None, relay=None, monitor=None, shard_size=64):
    """
    在 ExitStack 中为 entries 启动临时 sing-box 监听，存活到 stack 关闭为止 (供测活、服务检测、测速各阶段复用)。
    分片与被拒节点的二分隔离与 mihomo 相同 (见 start_isolated)。返回 ({key: 端口}, {key: 失败原因})。
    """
    binary = find_singbox_bin(singbox_bin)
    if not binary:
        raise RuntimeError("未检测到可用的 sing-box 可执行文件，请确认安装或指定路径。")

    def launch_group(group):
        config, group_ports = _singbox_listener_config(group, relay)
        return _run_singbox(binary, config, list(group_ports.values()), monitor=monitor), group_ports

    return start_isolated(stack, entries, launch_group, shard_size)


class SingboxKernel:
    """sing-box 内核适配器：交给内核的节点配置为清洗后的 sing-box 出站 (proxy["_singbox_outbound"])。"""
    label = "sing-box"

    def __init__(self, binary, relay=None):
        self.binary = binary
        self.relay = relay

    @staticmethod
    def node(proxy):
        return proxy["_singbox_outbound"]

    def start(self, stack, entries, monitor=None, shard_size=64):
        return start_singbox_group(stack, entries, singbox_bin=self.binary, relay=self.relay, monitor=monitor,
                                   shard_size=shard_size)


def start_physical_relay(stack, iface, mihomo_bin):
    """
    sing-box 节点出站 (含前置) 统一经绑定物理网卡的 mihomo DIRECT 中继出网，与 mihomo 流水线 interface-name 同一路径。
    sing-box 1.14 在 Windows 外部 TUN 下 bind_interface 不生效；TUN 客户端又常把回显站点分流直连，按出口 IP 判断不可靠。
    无法确定物理网卡 (如 Linux 云端 Runner) 时不启用；检测到活跃 TUN 却找不到物理网卡时拒绝运行。返回中继地址或 None。
    """
    iface = iface or detect_physical_interface()
    if not iface:
        if sys.platform == "win32" and detect_active_tun():
            raise RuntimeError("检测到本机存在活跃 TUN 虚拟网卡，但未能自动识别物理网卡；"
                               "拒绝在可能被 TUN 接管的环境下直跑，请通过 --iface 指定物理网卡（如 --iface WLAN）")
        return None
    try:
        port = stack.enter_context(direct_listener(iface, mihomo_bin))
    except Exception as e:
        raise RuntimeError(f"无法启动物理网卡 {iface} 的直连中继: {e}；拒绝改走可能被 TUN 接管的路径") from e
    return ("127.0.0.1", port)
