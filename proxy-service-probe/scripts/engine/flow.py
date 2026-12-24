# -*- coding: utf-8 -*-
"""
检测流水线编排 (mihomo 主流水线与 sing-box 备用流水线共用，差异只在内核适配器)。

阶段 (设计文档 docs/superpowers/specs/2026-11-22-probe-pipeline-rewrite-design.md §5):
  1. 测活：全部节点高并发门禁 (单次 204 探测)，通过者采样丢包与延迟；
     门禁失败者做 1 次长超时复测 (UDP 类低并发)，同时 (仅本地) 经最多 3 个已判活前置单次探测，
     直连复测通过优先判直连，确认直连不通且经前置测通才判落地。
  2. 出口核验：测活通过后在测活线程内立即核验出口，未验证或与本机基线重合即淘汰；通过后才进入服务检测与测速线。
  3. 服务检测 (属地/AI/流媒体/WAF 并行 + 常驻浏览器的 YouTube 与浏览器免盾) ∥ 测速线 (本地串行)。
  4. 汇总：统一判定层给出徽章 → Key 复核与授予 → 落地测速与前置池核验 → 编号命名 → 导出。
所有对外网络操作都经 Probes 注入，流程测试用本地函数替换，不访问外网。
"""

import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, fields, replace
from typing import Callable

from . import egress as egress_mod
from . import liveness as live_mod
from . import services as services_mod
from . import resources
from . import speed as speed_mod
from .browser import BrowserPool
from .egress import is_ip_region_inconsistent
from .kernels import direct_listener
from .naming import NamedItem, arrange, format_name, parse_name
from .regions import flag_emoji
from .render import check_template
from .report import (Checkpoint, default_checkpoint_path, print_focus_summary, print_summary_table,
                     summarize_focus_targets, write_report)
from .scheduler import SERVICE, SPEED, Job, LineScheduler
from .verdict import (Evidence, Options, apply_speed_badges, decide, is_front_capable, is_key_protocol_allowed,
                      key_eligibility, key_score, residential_tier)

RECHECK_WORKERS = 8
_IPLC_RE = re.compile(r"(?i)iplc|专线")


def probe_runner_baseline(args, mihomo_bin, probe_egress=egress_mod.probe_egress):
    """
    跑机真实出口基线，用于识别“流量未经节点转发”的节点。指定 --direct-proxy 时以其为准；
    否则经 mihomo DIRECT 监听、绑定物理网卡测得。系统路由出口可能被本机 TUN 接管，只记录不作基线。
    """
    if args.direct_proxy:
        ips = set(probe_egress({"http": args.direct_proxy, "https": args.direct_proxy})["observed_ips"])
        print(f"      跑机基线出口 (--direct-proxy): {sorted(ips) or '未检测到'}")
    else:
        ips = set()
        try:
            with direct_listener(args.iface, mihomo_bin) as port:
                url = f"http://127.0.0.1:{port}"
                ips = set(probe_egress({"http": url, "https": url})["observed_ips"])
        except Exception as e:
            print(f"      [警告] 物理网卡直连基线探测失败: {e}")
        print(f"      物理网卡直连出口 (跑机基线): {sorted(ips) or '未检测到'}")
        system_ips = set(probe_egress(None)["observed_ips"])
        if system_ips and system_ips != ips:
            print(f"      系统路由出口: {sorted(system_ips)} —— 与物理直连不同 (本机经 TUN/系统代理使用节点)，不作基线")
    if not ips:
        print("      [警告] 未取得跑机基线，本轮不做\"出口与本机重合\"淘汰")
    # 懒加载一次 Google 官方 Gemini 支持地区表 (失败时自动退回受限黑名单模式)
    try:
        supported = egress_mod.refresh_gemini_supported_countries(
            proxies={"http": args.direct_proxy, "https": args.direct_proxy} if args.direct_proxy else None
        )
        if supported:
            print(f"      已同步 Google 官方 Gemini 支持地区表: {len(supported)} 个国家/地区")
    except Exception:
        pass
    return ips


@dataclass
class Probes:
    """全部网络探测入口；默认指向真实实现，测试可逐项替换。"""
    gate: Callable = live_mod.gate
    sample: Callable = live_mod.sample
    egress: Callable = egress_mod.probe_egress
    geolocation: Callable = egress_mod.probe_geolocation
    services: Callable = services_mod.probe_services
    browser_pool: Callable = BrowserPool
    measure: Callable = speed_mod.measure_node_speed
    stall: Callable = speed_mod.measure_speed_and_stall
    baseline: Callable = probe_runner_baseline
    assess: Callable = None  # None 时用流量监测判定测速是否受干扰


def add_flow_arguments(parser):
    """两条流水线共用的流程参数 (输入输出与内核路径等由入口脚本添加)。"""
    parser.add_argument("--report", "-r", help="保存测试详情的 JSON 报告文件路径")
    parser.add_argument("--template", "-t", help="自定义 Clash 母版模版路径 (默认使用内置 template.yaml)")
    parser.add_argument("--tests", default="all", help="指定测试维度: all, 或组合逗号分隔 ip,ai,youtube,shield,media,speed")
    parser.add_argument("--no-browser", action="store_true", help="轻量模式: 跳过 Playwright 浏览器实测 (跳过 YouTube 与浏览器免盾)")
    parser.add_argument("--iface", help="绑定物理网卡名称 (如 WLAN, 以太网)，防止被本地 TUN (如 Karing) 接管，不指定则自动探测")
    parser.add_argument("--direct-proxy",
                        help="跑机基线出口探测改走指定的直连代理 (如 http://127.0.0.1:24999)；默认经 mihomo 绑定物理网卡直连测得")
    parser.add_argument("--mihomo", help="显式指定 Mihomo 可执行文件路径 (跑机基线出口也经它探测)")
    parser.add_argument("--batch-size", type=int, default=64,
                        help="单个临时内核实例承载的节点监听数 (默认: 64)；某节点配置被内核拒绝时自动二分隔离")
    parser.add_argument("--alive-workers", type=int, default=None,
                        help="测活并发数 (默认按本机资源预算：min(64, 可用核心 × 3))")
    parser.add_argument("--workers", type=int, default=None,
                        help="服务检测并发数，同时为常驻浏览器数 (默认按本机资源预算，至少 1)")
    parser.add_argument("--resource-share", type=float, default=resources.MAX_RESOURCE_SHARE,
                        help="最多使用本机多少比例的 CPU 与内存 (默认且上限 0.6)")
    parser.add_argument("--dry-run", action="store_true", help="干跑测试: 仅解析节点与模版，不发起真实网络连接")
    parser.add_argument("--start-index", type=int, default=0, help="从指定节点序号 (0-based) 开始测试")
    parser.add_argument("--checkpoint", help="断点续测状态 JSON 文件路径 (默认自动开启并保存至 _temp/checkpoints/)")
    parser.add_argument("--no-checkpoint", action="store_true", help="禁用默认断点保护 (不读取也不保存断点状态)")
    parser.add_argument("--resort", action="store_true",
                        help="仅在用户主动要求重排序时使用: 同地区按标签与信誉重排并从 1 重新编号 (默认保留原节点编号)")
    parser.add_argument("--merge-into", default=None,
                        help="合流目标配置路径 (Clash YAML / sing-box JSON): 测试完成后直接并入目标订阅底库")
    parser.add_argument("--insert", dest="insert_mode", action="store_true",
                        help="合流时的中间插入模式: 打破原有编号完全重排序并从 1 重新编号 (默认优先保留目标底库原节点及原有编号)")
    parser.add_argument("--max-nodes-per-sub", type=int, default=None,
                        help="单订阅源节点数量上限 (默认: 300，超过此上限的远程订阅/聚合源将被自动丢弃)")
    parser.add_argument("--loss-samples", type=int, default=live_mod.DEFAULT_SAMPLES,
                        help=f"门禁通过后的丢包采样次数 (默认: {live_mod.DEFAULT_SAMPLES})")
    parser.add_argument("--max-loss-rate", type=float, default=live_mod.DEFAULT_MAX_LOSS_RATE,
                        help="丢包率淘汰线百分比 (默认: 50.0，>=该阈值判定为不可用直接淘汰)")
    parser.add_argument("--key-max-loss-rate", type=float, default=live_mod.DEFAULT_KEY_MAX_LOSS_RATE,
                        help="Key 与 ✨️ 的丢包率门槛百分比 (默认: 20.0，>=该阈值取消资格)")
    speed_mod.add_speed_arguments(parser)


def test_dimensions(args):
    req = {t.strip().lower() for t in args.tests.split(",")}
    every = "all" in req
    shield = every or "shield" in req
    return {
        "ai": every or "ai" in req,
        "media": every or "media" in req,
        "shield": shield,
        "browser_shield": shield and not args.no_browser,
        "youtube": (every or "youtube" in req) and not args.no_browser,
        # 未主动测速时由 3 秒防断流快检兜底；主动测速时完整测速已覆盖断流判定
        "stall": (every or "speed" in req or args.speed_test) and not args.speed_test,
    }


def _liveness_obj(data):
    names = {f.name for f in fields(live_mod.Liveness)}
    return live_mod.Liveness(**{k: v for k, v in (data or {}).items() if k in names})


def evidence_of(row, dims, opts_speed=None):
    """把一行检测结果整理成判定层证据；本轮未测的维度为 None。"""
    orig = row.get("orig_name") or ""
    shield = services_mod.shield_summary(row["shield_details"]) if row.get("shield_details") else None
    return Evidence(
        proxy=row["proxy"], cc=row.get("cc") or "UNK", geo=row.get("geo_decision") or {},
        path=row.get("path") or "direct", exit_ip=row.get("exit_ip"), loss_rate=row.get("loss_rate"),
        delay=row.get("delay"), ai=row.get("ai_details") if dims.get("ai") and row.get("ai_details") else None,
        youtube=row.get("youtube_passed") if dims.get("youtube") else None, shield=shield,
        media=row.get("media_details") if dims.get("media") and row.get("media_details") is not None else None,
        reputation=row.get("ip_reputation"), ip_info=row.get("ip_info"), speed=row.get("speed_result"),
        speed_qualified=bool(row.get("speed_qualified")), direct_unstable=bool(row.get("direct_unstable")),
        iplc=bool(_IPLC_RE.search(orig)), chromego="_ChromeGo" in orig)


class ProbeRun:
    """一次完整运行的状态与各阶段编排。"""

    def __init__(self, args, profile_name, kernel, proxies, mihomo_bin=None, probes=None):
        self.args = args
        self.profile_name = profile_name
        self.kernel = kernel
        self.mihomo_bin = mihomo_bin
        self.probes = probes or Probes()
        self.dims = test_dimensions(args)
        self.speed_opts = speed_mod.speed_options(args)
        # 落地测速只判 Fast 与淘汰：单路上限可低于直连测速，以便经不同前置多路并行而总占用不变
        self.landing_speed_opts = {**self.speed_opts,
                                   "rate_limit_mbps": getattr(args, "landing_rate_limit_mbps", None) or args.rate_limit_mbps}
        self.landing_speed_workers = 1
        self.speed_targets = [args.speed_target] if args.speed_target else speed_mod.DEFAULT_SUSTAINED_TARGETS
        self.opts = Options(key_max_loss_rate=args.key_max_loss_rate, min_stable_mbps=args.min_speed_mbps)
        self.t0 = time.monotonic()
        self._print_lock = threading.Lock()
        self.monitor = speed_mod.TrafficMonitor()
        self.checkpoint = Checkpoint(default_checkpoint_path(args, kernel.label), proxies, kernel.label)
        # 链式前置只用于本地：云端 Runner 在海外，直连不通即视为不可用
        self.chain_enabled = profile_name == "local" and not args.no_landing_probe
        self.max_chain_fronts = live_mod.MAX_CHAIN_FRONTS
        self.rows = [{"idx": i, "proxy": p, "orig_name": p.get("name")} for i, p in enumerate(proxies)]
        self.ports = {}
        self.chain_ports = {}
        self.timeline = {}
        self.landing_speed_fronts = []
        self.sched = None
        self._baseline = None
        self.browser = None
        # 出口核验专用线程池：测活结论在主线程汇总，核验若放在主线程会串行化 (实测每分钟仅约 10 个节点)
        self.egress_pool = None
        self.egress_futures = []

    # ---- 基础设施 ----
    def log(self, message):
        with self._print_lock:
            print(f"[{time.monotonic() - self.t0:6.1f}s] {message}")

    def mark(self, name):
        self.timeline[name] = round(time.monotonic() - self.t0, 1)

    def runner_ips(self):
        return self._baseline.result()

    def label(self, row_or_idx):
        row = self.rows[row_or_idx] if isinstance(row_or_idx, int) else row_or_idx
        return row["proxy"].get("name")

    def url(self, row, front_idx=None):
        port = self.ports[row["idx"]] if front_idx is None else self.chain_ports[(row["idx"], front_idx)]
        return f"http://127.0.0.1:{port}"

    def assess(self, measured):
        if self.probes.assess is not None:
            return self.probes.assess(measured)
        return speed_mod.assess_contention(measured, self.monitor, capacity_floor=self.args.rate_limit_mbps,
                                           service_busy=self.sched.service_busy)

    def row_done(self, row):
        if not row.get("liveness_done"):
            return False
        if not row.get("alive"):
            return True
        if not row.get("service_done"):
            return False
        return not self.args.speed_test or bool(row.get("speed_final") or row.get("speed_skipped") or row.get("service_drop"))

    def finished(self, row):
        if self.row_done(row):
            self.checkpoint.record(row)

    def start_group(self, stack, entries):
        node = self.kernel.node
        return self.kernel.start(stack, [(key, node(row["proxy"]), None if front is None else node(front["proxy"]))
                                         for key, row, front in entries],
                                 monitor=self.monitor, shard_size=self.args.batch_size)

    def start_chains(self, stack, pairs):
        missing = [((row["idx"], front["idx"]), row, front) for row, front in pairs
                   if (row["idx"], front["idx"]) not in self.chain_ports]
        if not missing:
            return {}
        ports, failed = self.start_group(stack, missing)
        self.chain_ports.update(ports)
        return failed

    def front_ok(self, row):
        """可作前置：协议与角色允许，且按本轮证据不是 🏠 真家宽、不是 WARP。"""
        ev = evidence_of(row, self.dims)
        residential = residential_tier(ev)[0] if row.get("ip_reputation") is not None else False
        warp = bool((ev.shield or {}).get("warp"))
        return is_front_capable(row["proxy"], residential=residential, warp=warp)

    # ---- 阶段 1: 测活 ----
    def sample_opts(self, timeout=live_mod.SAMPLE_TIMEOUT):
        return {"samples": self.args.loss_samples, "max_loss_rate": self.args.max_loss_rate, "timeout": timeout}

    def gate_then_sample(self, url, gate_timeout):
        try:
            res = self.probes.gate(url, timeout=gate_timeout)
            if not res.ok:
                return res, None
            return res, self.probes.sample(url, **self.sample_opts())
        except Exception as e:
            return live_mod.GateResult(ok=False, error=f"{type(e).__name__}: {e}"), None

    def run_liveness(self, stack, pending):
        ports, failed = self.start_group(stack, [(row["idx"], row, None) for row in pending])
        self.ports.update(ports)
        for idx, reason in failed.items():
            self.eliminate_dead(self.rows[idx], reason)
        testable = [row for row in pending if row["idx"] in ports]
        self.log(f"测活门禁: {len(testable)} 个节点 (并发 {self.args.alive_workers}，单次 204 探测 "
                 f"{live_mod.GATE_TIMEOUT:.0f}s；通过者采样 {self.args.loss_samples} 次，丢包≥{self.args.max_loss_rate:.0f}%淘汰)...")
        dead = []
        with ThreadPoolExecutor(max_workers=max(1, self.args.alive_workers)) as pool:
            futures = {pool.submit(self.gate_then_sample, self.url(row), live_mod.GATE_TIMEOUT): row for row in testable}
            for future in as_completed(futures):
                row = futures[future]
                gate_res, live = future.result()
                if live is None:
                    row["first_gate"] = {"alive": False, "error": gate_res.error}
                    dead.append(row)
                elif live.alive:
                    self.conclude_direct(row, live)
                else:
                    self.eliminate_dead(row, f"直连可达但{live.reason}", live)
        self.mark("direct_liveness_done")
        return dead

    def eliminate_dead(self, row, reason, live=None):
        if live is not None:
            row["liveness"] = live.to_dict()
        row.update(alive=False, liveness_done=True, eliminated_reason=reason)
        self.log(f"[测活✗] {self.label(row)}: {reason}")
        self.finished(row)

    def conclude_direct(self, row, live, note=""):
        data = live.to_dict()
        if row.get("first_gate"):
            data["first_round"] = row["first_gate"]
        row.update(alive=True, liveness_done=True, path="direct", delay=live.delay_ms, loss_rate=live.loss_rate,
                   is_landing=False, liveness=data)
        # 实测直连：去掉旧的落地链式字段，不沿用旧名中的 _Lnd
        row["proxy"].update(_is_landing=False, path="direct")
        row["proxy"].pop("dialer-proxy", None)
        row["proxy"].pop("detour", None)
        self.log(f"[测活✓] {self.label(row)}: 直连 {live.delay_ms or 0:.0f}ms (丢包 {live.loss_rate:.0f}%"
                 f", 抖动 {live.jitter_ms or 0:.0f}ms){note}")
        self.egress_futures.append(self.egress_pool.submit(self.verify_egress_safe, row))

    def run_second_round(self, stack, dead):
        if not dead:
            return
        plans = {row["idx"]: [] for row in dead}
        if self.chain_enabled:
            alive_direct = [r for r in self.rows if r.get("alive") and r.get("path") == "direct"]
            pairs = []
            for row in dead:
                fronts = live_mod.rank_chain_fronts(alive_direct, row["proxy"])
                plans[row["idx"]] = [f["idx"] for f in fronts]
                pairs += [(row, f) for f in fronts]
            self.start_chains(stack, pairs)
        where = (f"，同时经最多 {self.max_chain_fronts} 个已判活前置单次探测" if self.chain_enabled else
                 " (云端 Runner 不做前置链式测活)" if self.profile_name != "local" else " (已用 --no-landing-probe 关闭前置链式测活)")
        self.log(f"第二轮测活: {len(dead)} 个门禁失败节点，低并发长超时单次复测{where}...")

        def via_fronts(row):
            urls = {f: self.url(row, f) for f in plans[row["idx"]] if (row["idx"], f) in self.chain_ports}
            key, results = None, {}
            if urls:
                # 多个前置并行单次探测，任一测通即用它采样，其余结果只做记录
                pool = ThreadPoolExecutor(max_workers=len(urls))
                try:
                    futures = {pool.submit(self.probes.gate, u, timeout=live_mod.RECHECK_TIMEOUT): f for f, u in urls.items()}
                    for future in as_completed(futures):
                        f = futures[future]
                        try:
                            results[f] = future.result()
                        except Exception as e:
                            results[f] = live_mod.GateResult(ok=False, error=f"{type(e).__name__}: {e}")
                        if results[f].ok:
                            key = f
                            break
                finally:
                    pool.shutdown(wait=False)
            live = self.probes.sample(self.url(row, key), **self.sample_opts()) if key is not None else None
            return key, live, results

        state = {row["idx"]: {} for row in dead}
        # 高并发误伤主要发生在 UDP 承载的协议上：UDP 节点低并发复测，TCP 与链式探测错峰限流
        tcp_workers = max(4, max(1, self.args.alive_workers) // 2)
        chain_workers = max(4, max(1, self.args.alive_workers) // 3)
        with ThreadPoolExecutor(max_workers=RECHECK_WORKERS) as udp_pool, \
                ThreadPoolExecutor(max_workers=tcp_workers) as tcp_pool, \
                ThreadPoolExecutor(max_workers=chain_workers) as chain_pool:
            futures = {(udp_pool if live_mod.uses_udp_transport(row["proxy"]) else tcp_pool).submit(
                self.gate_then_sample, self.url(row), live_mod.RECHECK_TIMEOUT): (row, "direct") for row in dead}
            if self.chain_enabled:
                futures.update({chain_pool.submit(via_fronts, row): (row, "chain") for row in dead})
            for future in as_completed(futures):
                row, kind = futures[future]
                state[row["idx"]][kind] = future.result()
                if not row.get("liveness_done"):
                    self.conclude_second_round(row, state[row["idx"]], plans[row["idx"]])
        self.mark("second_round_done")

    def conclude_second_round(self, row, seen, plan):
        direct, chain = seen.get("direct"), seen.get("chain")
        if direct is None:
            return  # 一律等低并发直连复测出结论，杜绝前置抢跑把可直连节点判成落地
        gate_res, live = direct
        if live is not None and live.alive:
            self.conclude_direct(row, live, note=" (门禁未通，低并发复测通过)")
            return
        if live is not None:
            self.eliminate_dead(row, f"直连可达但{live.reason}", live)
            return
        if self.chain_enabled and chain is None:
            return
        if chain is not None:
            key, chain_live, results = chain
            row["chain_liveness"] = {self.label(f): {"ok": r.ok, "error": r.error} for f, r in results.items()}
            if key is not None and chain_live is not None and chain_live.alive:
                self.conclude_front(row, key, chain_live, plan, results)
                return
        tried = "、".join(self.label(f) for f in plan)
        detail = gate_res.error or "无响应"
        if tried:
            reason = f"直连两轮与经前置({tried})均不可达 ({detail})"
        else:
            reason = f"直连两轮均不可达 ({detail})" + ("，且无可用前置" if self.chain_enabled else
                                                    " (云端 Runner 不做前置链式测活)" if self.profile_name != "local" else
                                                    " (已关闭前置链式测活)")
        self.eliminate_dead(row, reason)

    def conclude_front(self, row, front_idx, live, plan, results):
        row["front_backups"] = [f for f in plan if f != front_idx and (results.get(f) is None or results[f].ok)]
        row.update(alive=True, liveness_done=True, path="front", is_landing=True, front_idx=front_idx,
                   front_node=self.label(front_idx), delay=live.delay_ms, loss_rate=live.loss_rate,
                   liveness={**live.to_dict(), "first_round": row.get("first_gate")})
        row["proxy"].update(_is_landing=True, path="front")
        self.log(f"[测活✓] {self.label(row)}: 直连不通，经前置 {row['front_node']} 测通 {live.delay_ms or 0:.0f}ms (落地)")
        self.egress_futures.append(self.egress_pool.submit(self.verify_egress_safe, row))

    # ---- 阶段 2/3: 出口、服务、测速 ----
    def resources(self, row, front_idx=None):
        keys = {("node", row["idx"])}
        if front_idx is not None:
            keys.add(("node", front_idx))
        return keys

    def verify_egress_safe(self, row):
        try:
            self.verify_egress(row)
        except Exception as e:
            self.service_failed(row, f"出口核验异常:{type(e).__name__}: {e}")

    def verify_egress(self, row):
        """
        出口核验 (在测活线程内直接执行，不排进服务线，避免排在长耗时服务检测后面让测速线空等)：
        出口未验证或与本机基线重合即淘汰；落地节点经当前前置拿不到出口时依次换备用前置。
        通过后直连节点进入测速线，所有节点进入完整服务检测。
        """
        while True:
            front_idx = row.get("front_idx")
            proxies = {"http": self.url(row, front_idx), "https": self.url(row, front_idx)}
            try:
                eg = self.probes.egress(proxies)
                exit_ip = eg["ipv4"]["ip"] or eg["ipv6"]["ip"]
                if not exit_ip:
                    # 高延迟节点 (如跨国 Reality 握手) 偶发超时，放宽超时复测一次
                    time.sleep(0.5)
                    eg = self.probes.egress(proxies, timeout=(4.0, 7.0))
                    exit_ip = eg["ipv4"]["ip"] or eg["ipv6"]["ip"]
            except Exception as e:
                eg, exit_ip = {"error": f"{type(e).__name__}: {e}"}, None
            row["exit_ip"], row["egress"] = exit_ip, eg
            if exit_ip or not self.switch_service_front(row):
                break
        if not exit_ip:
            self.service_failed(row, "未验证到公网出口" if row["path"] == "direct"
                                else f"经前置({row.get('front_node')})未验证到公网出口")
            return
        if exit_ip in self.runner_ips():
            self.service_failed(row, "出口与本机物理直连出口重合(流量未经该节点转发)")
            return
        if self.args.speed_test and row["path"] == "direct":
            # 先测速：测速线不再因节点被服务检测占用而空等；测速判淘汰的节点跳过服务检测
            self.sched.add(SPEED, self.speed_job(row))
        else:
            self.sched.add(SERVICE, self.service_job(row))

    def service_failed(self, row, reason):
        row["service_drop"] = reason
        row["service_done"] = True
        self.log(f"[服务✗] {self.label(row)}: {reason}")
        self.finished(row)

    def switch_service_front(self, row):
        """经前置拿不到公网出口 (该前置到此节点不通) 时换下一个备用前置重做；已换返回 True。"""
        if row["path"] != "front":
            return False
        backups = [f for f in row.get("front_backups") or [] if (row["idx"], f) in self.chain_ports]
        if not backups:
            return False
        tried = row["front_node"]
        row.setdefault("front_attempts", []).append({"stage": "service", "front": tried, "reason": "未验证到公网出口"})
        row.update(front_idx=backups[0], front_node=self.label(backups[0]), front_backups=backups[1:])
        self.log(f"[服务~] {self.label(row)}: 经前置 {tried} 未验证到公网出口，换前置 {row['front_node']} 重测")
        return True

    def service_job(self, row):
        front_idx = row.get("front_idx")

        def run():
            if row["path"] == "direct" and row.get("speed_final") and row.get("speed_drop"):
                row["services_skipped"] = "测速已判淘汰"
                row["service_done"] = True
                self.finished(row)
                return
            started = time.monotonic()
            try:
                self.run_services(row, self.url(row, front_idx))
            except Exception as e:
                row["service_drop"] = f"服务检测异常:{type(e).__name__}: {e}"
            row["service_seconds"] = round(time.monotonic() - started, 1)
            row["service_done"] = True
            if row.get("service_drop"):
                self.log(f"[服务✗] {self.label(row)}: {row['service_drop']}")
            else:
                ai = row.get("ai_summary") or {}
                self.log(f"[服务✓] {flag_emoji(row.get('cc'))} {self.label(row)} | IP: {row.get('exit_ip')} | "
                         f"AI: {ai.get('score', '-')} | YT: {'✓' if row.get('youtube_passed') else '✗'} | "
                         f"盾: {'✓' if row.get('shield_passed') else '✗'} | {row['service_seconds']}s")
            self.finished(row)
        # 直连节点优先：落地测速要按直连节点的完整服务证据 (属地/家宽/WARP) 选前置
        return Job(run, self.resources(row, front_idx), tag=row["path"], name=self.label(row),
                   priority=1 if row["path"] == "direct" else 0)

    def run_services(self, row, proxy_url):
        """单节点完整服务检测：浏览器 (YouTube + 免盾复核) 与 属地→AI/流媒体/WAF 两路并行。"""
        dims = self.dims
        proxies = {"http": proxy_url, "https": proxy_url}
        if dims["stall"]:
            stall = self.probes.stall(proxies)
            row.update(stall)
            if stall.get("eliminated_reason"):
                row["service_drop"] = stall["eliminated_reason"]
                return
        browser_box = {}
        player = None
        if self.browser is not None and (dims["youtube"] or dims["browser_shield"]):
            def play():
                browser_box.update(self.browser.run(proxy_url, row["exit_ip"], youtube=dims["youtube"],
                                                    shield=dims["browser_shield"]))
            player = threading.Thread(target=play, daemon=True)
            player.start()
        try:
            row.update(self.probes.geolocation(proxies, egress=row["egress"]))
            found = self.probes.services(proxies, row.get("google_region"), dims)
        finally:
            if player is not None:
                player.join()
        if "ai" in found:
            row["ai_details"] = found["ai"]["details"]
            row["ai_observations"] = found["ai"]["observations"]
            row["ai_summary"] = found["ai"].get("summary", {})
        if "media" in found:
            row["media_details"] = found["media"]["details"]
            row["media_observations"] = found["media"].get("observations")
        if dims["shield"]:
            combined = dict(found.get("shield") or {})
            for k, v in (browser_box.get("shield") or {}).items():
                combined[k] = {**combined[k], **v} if isinstance(combined.get(k), dict) and isinstance(v, dict) else v
            row["shield_details"] = combined
            row["shield_passed"] = services_mod.shield_passed(combined)
        if dims["youtube"]:
            yt = browser_box.get("youtube") or {"status": "unknown", "reason": "browser_unavailable"}
            row["youtube_details"] = yt
            row["youtube_passed"] = yt.get("status") == "passed"

    def speed_job(self, row, front_idx=None, quiet=False):
        criteria = self.speed_opts["criteria"]

        def run():
            if row.get("service_drop"):
                row["speed_skipped"] = "服务检测已判淘汰"
                self.finished(row)
                return
            options = self.speed_opts if front_idx is None else self.landing_speed_opts
            measured, deferred = speed_mod.measure_with_retry(self.url(row, front_idx), options,
                                                              self.speed_targets, assess=self.assess,
                                                              measure=self.probes.measure)
            if quiet:
                measured = speed_mod.better_measurement(row.pop("speed_pending"), measured)
            elif deferred:
                row["speed_pending"] = measured
                self.log(f"[测速~] {self.label(row)}: {speed_mod.describe_speed(measured)} | 受并行检测流量干扰，链路空闲后重测")
                self.sched.add(SPEED, self.speed_job(row, front_idx, quiet=True))
                self.queue_services_after_speed(row, front_idx)
                return
            if front_idx is not None and measured.get("stable_mbps") is None and self.switch_speed_front(row, front_idx, measured):
                return
            speed_mod.apply_speed_result(row, measured, criteria)
            row["speed_qualified"] = row.pop("is_fast")
            row["speed_final"] = True
            via = ""
            if front_idx is not None:
                row.update(speed_front_idx=front_idx, speed_front_node=self.label(front_idx))
                via = f" (经前置 {row['speed_front_node']})"
            verdict = "✓ Key/Fast 级" if row["speed_qualified"] else "✗ 淘汰" if row.get("speed_drop") else "○ 保留"
            self.log(f"[测速] {self.label(row)}{via}: {verdict} | {speed_mod.describe_speed(measured)}")
            self.queue_services_after_speed(row, front_idx)
            self.finished(row)
        return Job(run, self.resources(row, front_idx), quiet=quiet, tag="landing" if front_idx is not None else "direct",
                   name=self.label(row))

    def queue_services_after_speed(self, row, front_idx):
        """直连节点测速后进入服务检测 (每个节点只入队一次；测速已判淘汰时服务任务直接跳过)。"""
        if front_idx is None and row.get("path") == "direct" and not row.get("service_queued"):
            row["service_queued"] = True
            self.sched.add(SERVICE, self.service_job(row))

    def switch_speed_front(self, row, front_idx, measured):
        row.setdefault("speed_unreachable_fronts", []).append(front_idx)
        row.setdefault("front_attempts", []).append(
            {"stage": "speed", "front": self.label(front_idx), "reason": speed_mod.describe_speed(measured)})
        queue = row.get("speed_front_queue") or []
        if not queue:
            return False
        row["speed_front_queue"] = queue[1:]
        self.log(f"[测速~] {self.label(row)}: 经前置 {self.label(front_idx)} 取不到测速样本，换前置 {self.label(queue[0])} 重测")
        self.sched.add(SPEED, self.speed_job(row, queue[0]))
        return True

    def rank_fronts(self, rows, tier):
        """达到指定测速档、具备前置资格的直连节点，按 Key 评分降序。"""
        ranked = []
        for r in rows:
            if (r.get("path") != "direct" or not r.get("exit_ip") or r.get("direct_unstable")
                    or not self.front_ok(r) or (r.get("loss_rate") or 0.0) >= self.opts.key_max_loss_rate
                    or not speed_mod.speed_qualified(r.get("speed_result"), *tier)):
                continue
            ranked.append((key_score(evidence_of(r, self.dims), self.opts), r))
        ranked.sort(key=lambda item: -item[0])
        return [r for _, r in ranked]

    def open_landing_parallelism(self):
        """
        直连测速全部结束后按实测链路容量放开测速线并发：容量 × 0.8 能容纳几路落地满速测速就并行几路
        (不超过 --landing-concurrency)；流量统计缺失时容量未知，保持串行。
        """
        args = self.args
        capacity = self.monitor.capacity_mbps() if self.monitor.available else None
        lanes = speed_mod.landing_parallelism(capacity, self.landing_speed_opts["rate_limit_mbps"],
                                              getattr(args, "landing_concurrency", None) or 1)
        self.landing_speed_workers = max(args.speed_concurrency, lanes)
        self.sched.set_speed_limit(self.landing_speed_workers)
        return capacity

    def schedule_landing_speed(self, stack):
        """直连测速 (含空闲重测) 结束后，经测速达标的前置为落地节点测速；每个落地最多备 3 个不同服务器前置。"""
        landing = [r for r in self.rows if r.get("alive") and r.get("path") == "front" and not r.get("speed_final")]
        if not landing:
            return
        candidates = [r for r in self.rows if r.get("path") == "direct" and r.get("speed_final")
                      and not r.get("service_drop") and not r.get("speed_drop")]
        ranked, kinds = [], {}
        for kind, tier in (("Key 候选", (self.args.min_speed_mbps, self.args.min_floor_mbps)),
                           ("备用前置", speed_mod.FRONT_FALLBACK_TIER)):
            for front in self.rank_fronts(candidates, tier):
                if front["idx"] not in kinds:
                    kinds[front["idx"]] = kind
                    ranked.append(front)
        if not ranked:
            for row in landing:
                row["speed_skipped"] = "无测速达标的可前置节点，无法为落地节点测速"
                self.log(f"[测速-] {self.label(row)}: {row['speed_skipped']}")
                self.finished(row)
            return
        capacity = self.open_landing_parallelism()
        floor = self.landing_speed_opts["rate_limit_mbps"]
        # 仍有落地服务检测经其转发的前置不参与轮换：测速会占住该前置，让这些服务任务排队，服务线反成瓶颈
        service_fronts = {r.get("front_idx") for r in landing if not r.get("service_done")}

        def fast_front(needs_udp):
            # 自身测速不低于落地单路上限的前置才参与轮换，前置不成为落地测速的瓶颈
            return lambda f: (((f.get("speed_result") or {}).get("stable_mbps") or 0.0) >= floor
                              and f["idx"] not in service_fronts and (not needs_udp or bool(f["proxy"].get("udp"))))

        plans = {}
        for turn, row in enumerate(landing):
            plan = live_mod.pick_chain_fronts(ranked, row["proxy"])
            if self.landing_speed_workers > 1:
                plan = live_mod.rotate_first_front(plan, turn, fast_front(live_mod.uses_udp_transport(row["proxy"])))
            plans[row["idx"]] = plan
        failed = self.start_chains(stack, [(row, f) for row in landing for f in plans[row["idx"]]])
        used = {f["idx"] for plan in plans.values() for f in plan}
        self.landing_speed_fronts = [{"idx": f["idx"], "name": f["proxy"].get("name"), "kind": kinds[f["idx"]]}
                                     for f in ranked if f["idx"] in used]
        lanes = (f"，{self.landing_speed_workers} 路并行 (每路上限 {floor:.0f}Mbps，实测链路容量 {capacity:.0f}Mbps)"
                 if self.landing_speed_workers > 1 else "，串行" + ("" if capacity else " (链路容量未知)"))
        self.log(f"落地节点测速: {len(landing)} 个{lanes}，前置: "
                 + "、".join(f"[{f['kind']}] {f['name']}" for f in self.landing_speed_fronts))
        for row in landing:
            queue = [f["idx"] for f in plans[row["idx"]] if (row["idx"], f["idx"]) in self.chain_ports]
            if not queue:
                reasons = [failed[(row["idx"], f["idx"])] for f in plans[row["idx"]] if (row["idx"], f["idx"]) in failed]
                row["speed_skipped"] = reasons[0] if reasons else "前置链路启动失败，无法为落地节点测速"
                self.finished(row)
                continue
            row["speed_front_queue"] = queue[1:]
            self.sched.add(SPEED, self.speed_job(row, front_idx=queue[0]))

    def confirm_key_candidates(self):
        """评 Key 前对测速达标的直连候选再采样一次并与首轮合并，剔除长跑后失效或高丢包的节点。"""
        candidates = [r for r in self.rows if r.get("alive") and r.get("path") == "direct" and r.get("speed_qualified")
                      and not r.get("service_drop") and not r.get("speed_drop") and r["idx"] in self.ports
                      and self.front_ok(r)]
        if not candidates:
            return
        self.log(f"Key 直连候选最终复核: {len(candidates)} 个...")

        def check(row):
            try:
                return row, self.probes.sample(self.url(row), **self.sample_opts())
            except Exception as e:
                return row, live_mod.Liveness(alive=False, total=0, loss_count=0, loss_rate=100.0, delay_ms=None,
                                              handshake_ms=None, jitter_ms=None, reason=f"复核异常: {e}")

        with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
            for row, res in pool.map(check, candidates):
                merged = live_mod.merge(_liveness_obj(row.get("liveness")), res)
                row["direct_recheck"] = {k: v for k, v in res.to_dict().items() if k != "attempts"}
                row["loss_rate"] = merged.loss_rate
                if not res.alive or merged.loss_rate >= self.opts.key_max_loss_rate:
                    row["direct_unstable"] = True
                    self.log(f"[直连复核✗] {self.label(row)}: {res.reason} (合并丢包 {merged.loss_rate:.0f}%，取消 Key 资格)")

    # ---- 主流程 ----
    def restore(self):
        restored = self.checkpoint.load()
        for idx, saved in restored.items():
            if 0 <= idx < len(self.rows) and saved.get("orig_name") == self.rows[idx]["orig_name"]:
                proxy = self.rows[idx]["proxy"]
                saved["proxy"] = proxy
                if saved.get("path") == "direct":
                    proxy.update(_is_landing=False, path="direct")
                    proxy.pop("dialer-proxy", None)
                    proxy.pop("detour", None)
                elif saved.get("path") == "front":
                    proxy.update(_is_landing=True, path="front")
                self.rows[idx] = saved
        pending = [r for r in self.rows[self.args.start_index:] if not self.row_done(r)]
        for row in pending:
            for key in list(row):
                if key not in ("idx", "proxy", "orig_name"):
                    del row[key]
        if restored:
            self.log(f"[断点] 复用已完成节点 {sum(1 for r in self.rows if self.row_done(r))} 个，待测 {len(pending)} 个")
        return pending

    def execute(self):
        args = self.args
        pending = self.restore()
        speed_workers = args.speed_concurrency if args.speed_test else 0
        max_speed_workers = max(speed_workers, getattr(args, "landing_concurrency", None) or 1) if args.speed_test else 0
        self.sched = LineScheduler(max(1, args.workers), speed_workers, max_speed_workers=max_speed_workers,
                                   on_error=lambda line, job: self.log(f"[任务异常] {job.name} ({line}): {job.error}"))
        with ExitStack() as stack, ThreadPoolExecutor(max_workers=1) as baseline_pool:
            stack.callback(self.monitor.stop)
            if pending and (self.dims["youtube"] or self.dims["browser_shield"]):
                self.browser = self.probes.browser_pool(max(1, args.workers))
                stack.callback(self.browser.close)
            self._baseline = baseline_pool.submit(self.probes.baseline, args, self.mihomo_bin)
            egress_workers = max(4, min(16, max(1, args.alive_workers) // 2))
            self.egress_pool = stack.enter_context(ThreadPoolExecutor(max_workers=egress_workers))
            self.sched.open_producer(SERVICE, SPEED)
            self.sched.start()
            try:
                dead = self.run_liveness(stack, pending) if pending else []
                self.run_second_round(stack, dead)
                # 核验会派生服务与测速任务：全部核验结束后才能关闭服务线生产者
                for future in list(self.egress_futures):
                    future.result()
                # 直连测速结束后才派生服务任务：等非静默直连测速全部结束再关闭服务线生产者，
                # 否则服务工作线程可能先退出，后派生的服务任务无人执行 (静默重测在延期时已派生过服务任务)
                self.sched.wait_until(lambda s: s.pending(SPEED, lambda job: job.tag == "direct" and not job.quiet) == 0)
            finally:
                self.sched.close_producer(SERVICE)
            try:
                if args.speed_test:
                    self.sched.wait_until(lambda s: s.pending(SPEED, lambda job: job.tag == "direct") == 0)
                    self.mark("direct_speed_done")
                    # 前置资格与排名依赖直连节点的服务结论，未完成时会把未确认的家宽/WARP 误当前置
                    self.sched.wait_until(lambda s: s.pending(SERVICE, lambda job: job.tag == "direct") == 0)
                    self.mark("direct_service_done")
                    self.schedule_landing_speed(stack)
            finally:
                self.sched.close_producer(SPEED)
            self.sched.join()
            self.mark("lines_done")
            service_end = self.sched.service_ended_at()
            if service_end is not None:
                self.timeline["service_line_done"] = round(service_end - self.t0, 1)
            if args.speed_test:
                self.confirm_key_candidates()
            self.runner_ips()
        self.checkpoint.record(None, force=True)

    # ---- 阶段 4: 汇总、判定与命名 ----
    def aggregate(self):
        args = self.args
        results, eliminated = [], []

        def drop(row, reason):
            row["eliminated_reason"] = reason
            eliminated.append(row)

        runner_ips = self.runner_ips()
        for row in self.rows[args.start_index:]:
            if not row.get("alive"):
                drop(row, row.get("eliminated_reason") or "未测活")
            elif not self.row_done(row):
                drop(row, "检测任务未完成，不能作为合格节点导出 (详见运行日志)")
            elif row.get("service_drop"):
                drop(row, row["service_drop"])
            elif row.get("path") == "front" and row.get("exit_ip") in (
                    runner_ips | set((self.rows[row["front_idx"]].get("egress") or {}).get("observed_ips") or [])
                    | {self.rows[row["front_idx"]].get("exit_ip")}):
                drop(row, "出口与前置节点或本机出口重合(流量未经该节点转发)")
            elif row.get("path") == "direct" and args.speed_test and row.get("speed_drop"):
                drop(row, row["speed_drop"])
            else:
                row.pop("eliminated_reason", None)
                results.append(row)

        self.decide_badges(results)

        if args.speed_test:
            # 落地速度受前置限制：只有经入选 Key 的前置测得的结论才据以淘汰
            for row in [r for r in results if r.get("path") == "front" and r.get("speed_drop")]:
                sampled = (row.get("speed_result") or {}).get("stable_mbps") is not None
                judged = [row["speed_front_idx"]] if sampled else (row.get("speed_unreachable_fronts") or [row["speed_front_idx"]])
                keys = [self.label(f) for f in judged if self.rows[f].get("is_key")]
                if not keys:
                    row["speed_note"] = ("经非 Key 前置测速，速度受前置限制，只记录不淘汰" if sampled else
                                         f"经 {len(judged)} 个前置均取不到测速样本，前置均未入选 Key，只记录不淘汰")
                    continue
                results.remove(row)
                drop(row, row["speed_drop"] if sampled else
                     f"经前置({'、'.join(self.label(f) for f in judged)})均取不到测速样本 (其中已入选 Key: {'、'.join(keys)})")

        if any(r.get("path") == "front" for r in results):
            directs = [r for r in results if r.get("path") == "direct"]
            keys = sorted((r for r in directs if r.get("is_key")), key=lambda r: -(r.get("key_score") or 0.0))
            if keys:
                fronts, kind = keys, "key"
            elif args.speed_test:
                fronts, kind = self.rank_fronts(directs, speed_mod.FRONT_FALLBACK_TIER)[:10], "fallback"
            else:
                fronts, kind = [r for r in directs if self.front_ok(r)], None
            front_ids = {r["idx"] for r in fronts}
            for row in [r for r in results if r.get("path") == "front"]:
                # 最终前置池必须包含至少一条本轮真正验证过的链路，不能换成未验证的 HTTP/DIRECT 后照常导出
                verified = {row["front_idx"]}
                if (row.get("speed_result") or {}).get("stable_mbps") is not None:
                    verified.add(row.get("speed_front_idx"))
                if not verified & front_ids:
                    results.remove(row)
                    drop(row, "无已验证且保留的合格前置，无法导出可用落地链路")
            if kind == "fallback" and any(r.get("path") == "front" for r in results):
                for r in fronts:
                    r["is_front_fallback"] = True
                    r["proxy"]["_front_fallback"] = True
        return results, eliminated

    def decide_badges(self, results):
        """统一判定层给出徽章与 Key；未主动测速时 Key/Fast 继承原名但仍受资格约束。"""
        for r in results:
            ev = evidence_of(r, self.dims)
            prior = parse_name(r.get("orig_name") or "")
            b = decide(ev, prior, self.opts)
            if self.args.speed_test:
                eligible, reason = key_eligibility(ev, b, self.opts)
                apply_speed_badges(b, eligible, bool(r.get("speed_qualified")), is_key_protocol_allowed(r["proxy"]))
            else:
                eligible, reason = key_eligibility(replace(ev, speed_qualified=True), b, self.opts)
                # 未测速：Key/Fast/Go 只继承原名且仍受资格约束，直连中没有关键词的一律记 Mid
                b.key = bool(prior and prior.key and eligible)
                b.fast = bool(prior and prior.fast and b.landing and not b.key)
                b.go = bool(prior and prior.go and not b.landing and not b.key and not is_key_protocol_allowed(r["proxy"]))
                b.mid = bool(not b.landing and not b.key and not b.go)
            r.update(badges=b, is_key=b.key, is_fast=b.fast, is_go=b.go, is_mid=b.mid, key_reason="ok" if b.key else reason,
                     key_score=key_score(ev, self.opts) if eligible else 0.0,
                     ai_supported=b.ai, shield_passed=r.get("shield_passed"))
            r["proxy"].update(_is_key=b.key, _key_score=r["key_score"], _is_residential=b.residential)

    def finalize_names(self, results):
        """编号与命名：默认保留属地未变的原编号，新节点补空号；--resort 时按能力重排后从 1 编号。"""
        items = []
        for idx, r in enumerate(results):
            prior = parse_name(r.get("orig_name") or "")
            rep = r.get("ip_reputation") or {}
            items.append(NamedItem(badges=r["badges"], payload=r, orig_index=idx,
                                   prior_slot=prior.slot if prior and prior.cc == r["badges"].cc else None,
                                   inconsistent=is_ip_region_inconsistent(r),
                                   reputation=rep.get("score") if rep.get("status") == "observed" else None))
        ordered = arrange(items, resort=self.args.resort)
        results[:] = [it.payload for it in ordered]
        for r in results:
            b = r["badges"]
            name = format_name(b)
            r.update(final_name=name, slot=b.slot, is_landing=b.landing)
            p = r["proxy"]
            p.update(name=name, _is_landing=b.landing, is_landing=b.landing)
            if not b.landing:
                p.pop("dialer-proxy", None)
                p.pop("detour", None)
            if isinstance(p.get("_singbox_outbound"), dict) and not b.landing:
                p["_singbox_outbound"].pop("detour", None)


def prepare_run(args, check_output=True):
    """解析运行 Profile、校验测速参数与 (需导出时) 母版，出错直接退出；返回 (profile_name, profile)。"""
    profile_name, profile = speed_mod.apply_profile(args)
    plan = resources.apply_budget(args)
    print(f"[资源] 最多使用本机 {int(min(args.resource_share, resources.MAX_RESOURCE_SHARE) * 100)}% 资源："
          f"可用核心 {plan['cores']}，服务并发/常驻浏览器 {args.workers}，测活并发 {args.alive_workers}")
    error = speed_mod.validate_speed_options(args) if args.speed_test else None
    if error:
        print(f"错误: {error}")
        sys.exit(2)
    if check_output:
        try:
            print(f"[0/4] Clash 母版校验通过: {check_template(args.template)}")
        except (OSError, ValueError) as e:
            print(f"错误: {e}")
            sys.exit(2)
    return profile_name, profile


def dry_run(args, proxies, export):
    """干跑：不联网，按原名解析的徽章命名并导出，用于检查解析、命名与母版渲染。"""
    print("[Dry-run] 干跑模式: 跳过真实网络连接，直接执行命名与模版渲染...")
    rows = []
    for idx, p in enumerate(proxies):
        prior = parse_name(p.get("name") or "")
        cc = prior.cc if prior else ("US" if idx % 2 == 0 else "JP")
        landing = bool(p.get("dialer-proxy") or p.get("detour") or (prior and prior.landing))
        b = replace(prior, landing=landing) if prior else decide(Evidence(proxy=p, cc=cc, path="front" if landing else "direct"),
                                                             None, Options())
        rows.append({"idx": idx, "proxy": p, "orig_name": p.get("name"), "cc": cc, "badges": b, "path": "front" if landing else "direct",
                     "is_key": b.key, "is_fast": b.fast})
    run = type("DryRun", (), {"args": args})()
    ProbeRun.finalize_names(run, rows)
    print_summary_table(rows, speed_tested=args.speed_test)
    export(rows)
    return 0


def run_probe(args, profile_name, profile, kernel, proxies, export, mihomo_bin=None, started=None, probes=None):
    """
    对 proxies 执行完整流程；汇总后打标命名、写报告，再交给 export(results) 导出。
    返回进程退出码：全部淘汰时写报告并返回 1，不导出空配置。
    """
    start_time = started or time.time()
    resources.lower_priority()  # 子进程 mihomo / Chromium 继承低优先级，前台程序优先获得 CPU
    resources.apply_cpu_limit(getattr(args, "resource_share", resources.MAX_RESOURCE_SHARE))
    run = ProbeRun(args, profile_name, kernel, proxies, mihomo_bin, probes)
    dims = run.dims
    print(f"[2/4] 测试维度与流程 ({kernel.label} 内核):")
    print(f"      AI解锁: {'✓' if dims['ai'] else '✗'} | 流媒体: {'✓' if dims['media'] else '✗'} | "
          f"免盾: {'✓' if dims['shield'] else '✗'} (浏览器:{'✓' if dims['browser_shield'] else '✗'}) | "
          f"YT免登实播: {'✓' if dims['youtube'] else '✗'}")
    if args.speed_test:
        print(f"      【测速模式】完整下载测速 [Profile: {profile_name} | {profile['vantage']}]: 稳态≥{args.min_speed_mbps}Mbps "
              f"且最低≥{args.min_floor_mbps}Mbps 达标，稳态<{args.drop_below_mbps}Mbps 淘汰；上限 {args.rate_limit_mbps}Mbps、"
              f"直连并发 {args.speed_concurrency}；落地每路上限 {run.landing_speed_opts['rate_limit_mbps']}Mbps、"
              f"按实测带宽最多 {getattr(args, 'landing_concurrency', None) or 1} 路")
    else:
        print("      【测速模式】未激活 (默认非主动: 执行 3秒/<16KB 防断流轻量快检)")
    print("[3/4] 测活、服务检测与测速 (跑机基线出口在后台同时探测)...")
    run.execute()
    print("\n[4/4] 汇总交叉核对，执行淘汰、Key 评选、规范化打标、命名与配置渲染...")
    results, eliminated = run.aggregate()
    for e in eliminated:
        print(f"      [淘汰] {e['proxy'].get('name')}: {e['eliminated_reason']}")
    if results:
        run.finalize_names(results)
        print_summary_table(results, speed_tested=args.speed_test)
        print_focus_summary(summarize_focus_targets(results))
    else:
        print("警告: 本轮所有节点均未通过服务测试或已被淘汰，不导出配置。")
    if args.report:
        write_report(args.report, run, profile, results, eliminated, len(proxies), start_time)
    if not results:
        return 1
    export(results)
    if getattr(args, "merge_into", None):
        from core.merger import merge_into_target_file
        insert = bool(getattr(args, "insert_mode", False) or args.resort)
        print(f"\n[*] 正在将 {len(results)} 个合格节点合流并入目标底库: {args.merge_into}...")
        try:
            dest, stats = merge_into_target_file(target_path=args.merge_into, new_nodes_or_file=[r["proxy"] for r in results],
                                                 insert_mode=insert, template_path=args.template)
            print(f"      底库原节点: {stats['base_count']} 个，新增: {stats['added_count']} 个，去重跳过: "
                  f"{stats['skipped_count']} 个，合并后总节点数: {stats['total_count']} 个")
            print(f"      [✓] 目标底库已成功更新: {dest}")
        except Exception as err:
            print(f"      [!] 合流并入底库失败: {err}")
    elapsed = round(time.time() - start_time, 1)
    timeline = ", ".join(f"{k}={v}s" for k, v in run.timeline.items())
    print(f"\n全部处理完毕，耗时 {elapsed} 秒 ({timeline})，合格节点: {len(results)}/{len(proxies)} "
          f"(其中 Key: {sum(1 for r in results if r.get('is_key'))} 个)。")
    return 0
