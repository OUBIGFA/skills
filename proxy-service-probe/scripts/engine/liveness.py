# -*- coding: utf-8 -*-
"""
测活：快速门禁 + 丢包采样两级。

- 门禁 (gate)：每个节点只发 1 次请求，状态码必须与端点约定完全一致 (generate_204 只认 204)，用于高并发快速分流；
  门禁失败的节点由流程层做 1 次低并发长超时复测与经前置探测，不再对死节点重复尝试 5 + 5 次。
- 采样 (sample)：门禁通过后采 N 次，轮换 Google / Cloudflare / Apple 三个运营方的端点。
  每个端点交替发送“新建连接 + 保活”与“复用连接 + 关闭”两种请求，分别计时：
    handshake_ms = 新建连接耗时中位数 (含经代理的 TCP/TLS 握手)；
    delay_ms     = 复用连接 RTT 中位数 (单次往返)；
    jitter_ms    = 复用连接 RTT 的四分位距，不再混入握手开销。
- 丢包率 = 失败次数 / 实际发送次数；merge 合并两轮样本计数后重算，避免小样本取最大值造成的误判。
"""
import statistics
import time
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from typing import List, Optional

import requests

from .verdict import is_front_capable


@dataclass(frozen=True)
class Target:
    url: str
    expect_status: int
    body_marker: Optional[str] = None


DEFAULT_TARGETS = (
    Target("https://www.gstatic.com/generate_204", 204),
    Target("https://cp.cloudflare.com/generate_204", 204),
    Target("https://captive.apple.com/hotspot-detect.html", 200, "Success"),
)
GATE_TIMEOUT = 5.0
RECHECK_TIMEOUT = 10.0
SAMPLE_TIMEOUT = 4.5
DEFAULT_SAMPLES = 10
DEFAULT_MAX_LOSS_RATE = 50.0
DEFAULT_KEY_MAX_LOSS_RATE = 20.0
FAST_FAIL_CONSECUTIVE = 5
MAX_CHAIN_FRONTS = 3
# 这些协议承载在 UDP 上，经前置链式时前置必须能转发 UDP
UDP_TRANSPORT_TYPES = frozenset({"hysteria", "hysteria2", "tuic", "wireguard"})
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"


@dataclass
class GateResult:
    ok: bool
    ms: Optional[float] = None
    error: Optional[str] = None


@dataclass
class Liveness:
    alive: bool
    total: int
    loss_count: int
    loss_rate: float
    delay_ms: Optional[float]
    handshake_ms: Optional[float]
    jitter_ms: Optional[float]
    reason: str
    max_loss_rate: float = DEFAULT_MAX_LOSS_RATE
    warm_ms: List[float] = field(default_factory=list)
    cold_ms: List[float] = field(default_factory=list)
    attempts: List[dict] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


def _check(response, target):
    """校验一次响应是否符合端点约定，返回错误描述或 None。"""
    if response.status_code != target.expect_status:
        return f"http_{response.status_code}"
    if target.body_marker and target.body_marker not in response.text:
        return "marker_missing"
    return None


def _request(session, proxy_url, target, timeout, keep_alive):
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {"User-Agent": UA} if keep_alive else {"User-Agent": UA, "Connection": "close"}
    started = time.monotonic()
    try:
        resp = session.get(target.url, proxies=proxies, timeout=(timeout, timeout), allow_redirects=False,
                           headers=headers)
        error = _check(resp, target)
        resp.close()
    except requests.RequestException as exc:
        return None, type(exc).__name__
    return round((time.monotonic() - started) * 1000, 1), error


def gate(proxy_url, target=DEFAULT_TARGETS[0], timeout=GATE_TIMEOUT) -> GateResult:
    """门禁：单次新建连接请求。"""
    with requests.Session() as session:
        session.trust_env = False
        ms, error = _request(session, proxy_url, target, timeout, keep_alive=False)
    return GateResult(ok=ms is not None and error is None, ms=ms if error is None else None, error=error)


def gate_any(probes, timeout=GATE_TIMEOUT):
    """
    并行门禁多个候选 (用于经多个前置探测同一节点)：probes = {key: (proxy_url, target)}。
    任一通过即返回 (key, 已完成结果)，全部失败返回 (None, 结果)。
    """
    if not probes:
        return None, {}
    pool = ThreadPoolExecutor(max_workers=len(probes))
    try:
        futures = {pool.submit(gate, url, target, timeout): key for key, (url, target) in probes.items()}
        results = {}
        for future in as_completed(futures):
            key = futures[future]
            results[key] = future.result()
            if results[key].ok:
                return key, results
        return None, results
    finally:
        pool.shutdown(wait=False)


def _summarize(total, loss_count, warm, cold, attempts, max_loss_rate):
    loss_rate = round(loss_count * 100.0 / total, 1) if total else 100.0
    succeeded = total - loss_count
    if not succeeded:
        alive, reason = False, "连通性检测全部失败(100%丢包)"
    elif loss_rate >= max_loss_rate:
        alive, reason = False, f"丢包率过高({loss_rate:.0f}% >= {max_loss_rate:.0f}%)"
    else:
        alive, reason = True, "ok"
    rtts = warm or cold
    jitter = None
    if len(warm) >= 2:
        q = statistics.quantiles(warm, n=4, method="inclusive")
        jitter = round(q[2] - q[0], 1)
    elif warm:
        jitter = 0.0
    return Liveness(alive=alive, total=total, loss_count=loss_count, loss_rate=loss_rate,
                    delay_ms=round(statistics.median(rtts), 1) if rtts else None,
                    handshake_ms=round(statistics.median(cold), 1) if cold else None,
                    jitter_ms=jitter, reason=reason, max_loss_rate=max_loss_rate,
                    warm_ms=list(warm), cold_ms=list(cold), attempts=attempts)


def sample(proxy_url, samples=DEFAULT_SAMPLES, targets=DEFAULT_TARGETS, timeout=SAMPLE_TIMEOUT,
           max_loss_rate=DEFAULT_MAX_LOSS_RATE, pause=0.05) -> Liveness:
    """丢包与延迟采样；起始连续 FAST_FAIL_CONSECUTIVE 次失败且无成功时提前熔断。"""
    warm, cold, attempts = [], [], []
    # 每个主机至多保留一个“刚新建且保活”的会话：下一次访问该主机时复用它测 RTT，随后关闭。
    # 用独立会话而不是共享连接池，保证新建/复用的划分不依赖服务端是否回写 Connection: close。
    open_sessions = {}
    losses = consecutive = 0
    n = max(1, len(targets))
    try:
        for index in range(max(1, samples)):
            target = targets[index % n]
            host = urlsplit(target.url).netloc
            session = open_sessions.pop(host, None)
            is_warm = session is not None
            if session is None:
                session = requests.Session()
                session.trust_env = False
            ms, error = _request(session, proxy_url, target, timeout, keep_alive=not is_warm)
            ok = ms is not None and error is None
            if ok and not is_warm:
                open_sessions[host] = session
            else:
                session.close()
            attempts.append({"target": target.url, "ok": ok, "warm": is_warm, "ms": ms if ok else None,
                             **({} if ok else {"error": error})})
            if ok:
                (warm if is_warm else cold).append(ms)
                consecutive = 0
            else:
                losses += 1
                consecutive += 1
                if consecutive >= min(FAST_FAIL_CONSECUTIVE, samples) and not (warm or cold):
                    break
            if pause and index + 1 < samples:
                time.sleep(pause)
    finally:
        for session in open_sessions.values():
            session.close()
    return _summarize(len(attempts), losses, warm, cold, attempts, max_loss_rate)


def merge(a: Liveness, b: Liveness) -> Liveness:
    """合并两轮采样的计数与计时后重算 (Key 复核与首轮样本合并)。"""
    return _summarize(a.total + b.total, a.loss_count + b.loss_count, a.warm_ms + b.warm_ms,
                      a.cold_ms + b.cold_ms, a.attempts + b.attempts, a.max_loss_rate)


def uses_udp_transport(proxy):
    return str((proxy or {}).get("type") or "").strip().lower() in UDP_TRANSPORT_TYPES


def _host(proxy):
    return str((proxy or {}).get("server") or "").strip().lower().rstrip(".")


def pick_chain_fronts(rows, landing_proxy, limit=MAX_CHAIN_FRONTS):
    """
    从已按偏好排序的行中取最多 limit 个前置：可作前置、先按服务器主机去重 (避免多个前置其实是同一台机器)，
    不足时按 (主机, 端口) 补足；被测节点走 UDP 时把声明支持 UDP 的前置提前。
    """
    needs_udp = uses_udp_transport(landing_proxy)
    ordered = sorted((r for r in rows if is_front_capable(r["proxy"])),
                     key=lambda r: needs_udp and not r["proxy"].get("udp"))
    chosen, hosts, endpoints = [], set(), set()
    for strict in (True, False):
        for row in ordered:
            host = _host(row["proxy"])
            ep = (host, row["proxy"].get("port"))
            if ep in endpoints or (strict and host and host in hosts):
                continue
            hosts.add(host)
            endpoints.add(ep)
            chosen.append(row)
            if len(chosen) >= limit:
                return chosen
    return chosen


def rotate_first_front(plan, turn, preferred):
    """
    落地测速分流：在 plan 中满足 preferred 的前置之间按 turn 轮换首选，其余前置保持原顺序作备用。
    不同落地节点的首选前置因此分散，测速线可同时经不同前置测速；满足条件的前置不足 2 个时原样返回。
    """
    eligible = [f for f in plan if preferred(f)]
    if len(eligible) < 2:
        return list(plan)
    first = eligible[turn % len(eligible)]
    return [first] + [f for f in plan if f is not first]


def rank_chain_fronts(alive_rows, landing_proxy, limit=MAX_CHAIN_FRONTS):
    """测活阶段的前置偏好：丢包率升序、延迟升序。"""
    def quality(r):
        live = r.get("liveness") or {}
        return live.get("loss_rate") or 0.0, live.get("delay_ms") or 1e9
    return pick_chain_fronts(sorted(alive_rows, key=quality), landing_proxy, limit)
