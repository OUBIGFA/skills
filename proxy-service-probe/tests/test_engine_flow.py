# -*- coding: utf-8 -*-
"""
检测流水线端到端场景 (mihomo 与 sing-box 两个入口同一套验收)：分级测活、经前置落地、出口核验、
服务与测速、Key 复核、前置池核验、断点续测与失败不导出。所有网络探测经 Probes 注入本地模拟。
"""
import copy
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.flow import Probes
from engine.resources import budget
from engine.liveness import GateResult, Liveness

RUNNER_IP = "120.0.0.1"
NODES = [
    {"name": "🇯🇵 日本_1", "type": "trojan", "server": "jp1", "port": 443, "udp": True},   # 快 -> Key
    {"name": "🇯🇵 日本_2", "type": "trojan", "server": "jp2", "port": 443},                # 慢 -> 测速淘汰
    {"name": "🇺🇸 美国_1_Lnd", "type": "tuic", "server": "us1", "port": 8080,
     "dialer-proxy": "🛡️ Front前置"},                                                       # 直连不通、经前置通
    {"name": "🇭🇰 香港_9", "type": "vless", "server": "198.51.100.1", "port": 443},       # 假节点
    {"name": "🇸🇬 新加坡_1", "type": "trojan", "server": "sg1", "port": 443},             # 首测受干扰 -> 空闲重测达标
    {"name": "🇰🇷 韩国_1", "type": "hysteria2", "server": "kr1", "port": 443},           # 首轮被并发误伤 -> 复测通过
]
EXIT_IP = {"jp1": "1.0.0.1", "jp2": "1.0.0.2", "us1": "1.0.0.3", "sg1": "1.0.0.5", "kr1": "1.0.0.6", "hk1": "1.0.0.7"}
CC = {"jp1": "JP", "jp2": "JP", "us1": "US", "sg1": "SG", "kr1": "KR", "hk1": "HK"}
SPEED_PLAN = {
    "jp1": [{"verdict": "qualified", "stable_mbps": 30.0, "floor_mbps": 25.0}],
    "jp2": [{"verdict": "drop", "stable_mbps": 2.0, "floor_mbps": 1.0}],
    "us1": [{"verdict": "qualified", "stable_mbps": 20.0, "floor_mbps": 15.0}],
    "sg1": [{"verdict": "drop", "stable_mbps": 3.0, "floor_mbps": 1.0, "contention": {"contended": True}},
            {"verdict": "qualified", "stable_mbps": 25.0, "floor_mbps": 20.0}],
    "kr1": [{"verdict": "keep", "stable_mbps": 9.0, "floor_mbps": 7.0}],
}
UNREACHABLE = {"verdict": "drop", "stable_mbps": None, "floor_mbps": None, "reason": "ProxyError: 前置到节点不通"}


def to_singbox(node):
    """把用例中的 Clash 节点写成等价的 sing-box 出站 (dialer-proxy 对应 detour)。"""
    out = {"type": node["type"], "tag": node["name"], "server": node["server"], "server_port": node["port"]}
    if node["type"] in ("trojan", "hysteria2"):
        out["password"] = "secret"
    else:
        out["uuid"] = "00000000-0000-0000-0000-000000000001"
    if node["type"] == "trojan":
        out["tls"] = {"enabled": True, "server_name": node["server"]}
    if node.get("dialer-proxy"):
        out["detour"] = node["dialer-proxy"]
    return out


class FakeKernel:
    """测试内核：不启动进程，把本地端口映射到 (节点服务器, 前置服务器)。"""

    def __init__(self, harness, label, node):
        self.harness, self.label, self.node = harness, label, node

    def start(self, stack, entries, monitor=None, shard_size=64):
        return self.harness.fake_group(stack, entries)


class FakeBrowserPool:
    result = {"youtube": None, "shield": None}

    def __init__(self, size):
        pass

    def run(self, proxy_url, expected_ip=None, youtube=True, shield=True):
        return {"youtube": self.result["youtube"] if youtube else None, "shield": self.result["shield"] if shield else None}

    def close(self):
        pass


class FlowHarness(unittest.TestCase):
    """
    端到端夹具：本地监听端口映射到 (节点服务器, 前置服务器)，门禁、采样、出口、属地与测速按场景模拟。
    同一场景分别经 probe_services (mihomo) 与 probe_singbox (sing-box) 入口运行，两条流水线应得出相同结论。
    """
    NODES = NODES
    SPEED_PLAN = SPEED_PLAN

    def setUp(self):
        self.speed = copy.deepcopy(self.SPEED_PLAN)
        self.port_owner = {}
        self.events = []
        self.lock = threading.Lock()
        self.alive_calls = 0
        self.gates = {}
        self.samples = {}
        self.services_result = {}

    # ---- 场景 (子类可覆盖) ----
    def is_alive(self, server, front, attempt):
        """门禁：attempt 为同一 (节点, 前置) 的第几次门禁。"""
        if server == "kr1" and front is None:
            return attempt > 1  # 首轮高并发下被误伤，低并发复测通过
        return server in ("jp1", "jp2", "sg1") or (server == "us1" and front is not None)

    def sample_alive(self, server, front, n):
        """采样：n 为同一 (节点, 前置) 的第几次采样。"""
        return True

    def exit_for(self, server, front):
        return EXIT_IP[server]

    # ---- 模拟 ----
    def fake_group(self, stack, entries):
        ports = {}
        with self.lock:
            for key, node, front in entries:
                port = 50000 + len(self.port_owner)
                self.port_owner[port] = (node["server"], front["server"] if front else None)
                ports[key] = port
        return ports, {}

    def owner(self, url):
        return self.port_owner[int(str(url).rsplit(":", 1)[1])]

    def fake_gate(self, url, timeout=None, **kwargs):
        with self.lock:
            self.alive_calls += 1
            key = self.owner(url)
            self.gates[key] = attempt = self.gates.get(key, 0) + 1
        ok = self.is_alive(*key, attempt)
        return GateResult(ok=ok, ms=90.0 if ok else None, error=None if ok else "ConnectTimeout")

    def fake_sample(self, url, samples=10, max_loss_rate=50.0, timeout=None, **kwargs):
        with self.lock:
            self.alive_calls += 1
            key = self.owner(url)
            self.samples[key] = n = self.samples.get(key, 0) + 1
        ok = self.sample_alive(*key, n)
        lost = 0 if ok else samples
        return Liveness(alive=ok, total=samples, loss_count=lost, loss_rate=lost * 100.0 / samples,
                        delay_ms=90.0 if ok else None, handshake_ms=300.0 if ok else None, jitter_ms=5.0 if ok else None,
                        reason="ok" if ok else "连通性检测全部失败(100%丢包)", max_loss_rate=max_loss_rate,
                        warm_ms=[90.0] * (samples // 2) if ok else [], cold_ms=[300.0] * (samples // 2) if ok else [])

    def fake_egress(self, proxies=None, *args, **kwargs):
        ip = self.exit_for(*self.owner(proxies["http"]))
        return {"ipv4": {"ip": ip}, "ipv6": {"ip": None}, "observed_ips": [ip] if ip else []}

    def fake_geo(self, proxies, egress=None, **kwargs):
        server, front = self.owner(proxies["http"])
        return {"cc": CC[server], "exit_ip": self.exit_for(server, front), "egress": egress, "google_region": {},
                "ip_info": {}, "ip_info_by_ip": {}, "geo_decision": {"egress_stable": True, "is_pool": False}}

    def fake_services(self, proxies, google_region, dims):
        return dict(self.services_result)

    def fake_measure(self, proxy_url, targets=None, **options):
        server, front = self.owner(proxy_url)
        with self.lock:
            self.events.append(("speed", server, front))
            plan = self.speed[(server, front)] if (server, front) in self.speed else self.speed[server]
            measured = dict(plan.pop(0))
        if measured["stable_mbps"] is None:
            measured.update(status="transfer_error", sample_mbps=[], started_monotonic=None, bytes_received=0)
        else:
            measured.update(status="complete", sample_mbps=[measured["stable_mbps"]] * 10,
                            started_monotonic=time.monotonic())
        return measured

    def probes(self):
        return Probes(gate=self.fake_gate, sample=self.fake_sample, egress=self.fake_egress, geolocation=self.fake_geo,
                      services=self.fake_services, browser_pool=FakeBrowserPool, measure=lambda *a, **k: self.fake_measure(*a, **k),
                      baseline=lambda args, binary: {RUNNER_IP},
                      assess=lambda measured: measured.get("contention") or {"contended": False})

    def run_flow(self, kernel, extra=(), speed=True):
        """以指定入口 (mihomo / sing-box) 运行完整流程，返回 (退出码, 报告, 导出的配置内容)。"""
        flags = ["--tests", "ip", "--profile", "local", *(["--speed-test"] if speed else []), *extra]
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            stack.enter_context(patch("builtins.print"))
            stack.enter_context(patch("engine.render.find_singbox_bin", return_value=None))  # 导出时不跑内核校验
            report = Path(temp) / "report.json"
            if kernel == "mihomo":
                module = importlib.import_module("probe_services")
                stack.enter_context(patch.object(module, "load_proxies", return_value=[dict(p) for p in self.NODES]))
                stack.enter_context(patch.object(module, "find_mihomo_bin", return_value="kernel"))
                stack.enter_context(patch.object(module, "resolve_physical_interface", return_value=None))
                stack.enter_context(patch.object(module, "MihomoKernel",
                                                 lambda binary, iface: FakeKernel(self, "mihomo", lambda p: p)))
                output = Path(temp) / "out.yaml"
                code = module.main(["--input", "dummy", "--output", str(output), "--report", str(report), *flags],
                                   probes=self.probes())
                exported = {"yaml": output.read_text(encoding="utf-8")} if output.exists() else {}
            else:
                module = importlib.import_module("probe_singbox")
                source = Path(temp) / "in.json"
                source.write_text(json.dumps({"outbounds": [to_singbox(p) for p in self.NODES]}, ensure_ascii=False),
                                  encoding="utf-8")
                stack.enter_context(patch.object(module, "find_singbox_bin", return_value="sing-box"))
                stack.enter_context(patch.object(module, "find_mihomo_bin", return_value="kernel"))
                stack.enter_context(patch.object(module, "start_physical_relay", return_value=None))
                stack.enter_context(patch.object(module, "SingboxKernel",
                                                 lambda binary, relay: FakeKernel(self, "sing-box",
                                                                                  lambda p: p["_singbox_outbound"])))
                output = Path(temp) / "out.json"
                code = module.main(["--input", str(source), "--output", str(output), "--report", str(report), *flags],
                                   probes=self.probes())
                exported = ({"json": json.loads(output.read_text(encoding="utf-8")),
                             "yaml": output.with_suffix(".yaml").read_text(encoding="utf-8")} if output.exists() else {})
            return code, json.loads(report.read_text(encoding="utf-8")), exported


class TestEndToEndFlow(FlowHarness):
    def check_full_flow(self, kernel):
        code, report, exported = self.run_flow(kernel)
        self.assertEqual(code, 0)
        self.assertEqual(report["kernel"], kernel)
        by_name = {r["orig_name"]: r for r in report["results"]}
        dropped = {e["name"]: e["reason"] for e in report["eliminated"]}

        # 假节点: 直连与经前置都不通 -> 淘汰；慢节点 -> 测速淘汰
        self.assertIn("均不可达", dropped["🇭🇰 香港_9"])
        self.assertIn("低于淘汰线", dropped["🇯🇵 日本_2"])
        # 直连不通、经前置测通的节点判为落地，且经前置完成服务检测与测速
        landing = by_name["🇺🇸 美国_1_Lnd"]
        self.assertEqual((landing["path"], landing["is_landing"]), ("front", True))
        self.assertIsNotNone(landing["speed_result"])
        self.assertIn(("speed", "us1", "jp1"), self.events)
        self.assertEqual(landing["speed_front_node"], "🇯🇵 日本_1")
        # 受干扰的慢结果不直接淘汰，链路空闲时重测达标
        sg = by_name["🇸🇬 新加坡_1"]
        self.assertTrue(sg["is_key"])
        self.assertIn("quiet_retest", sg["speed_result"])
        self.assertTrue(by_name["🇯🇵 日本_1"]["is_key"])
        # 首轮直连不通、低并发复测通过的节点按直连处理，不判落地
        kr = by_name["🇰🇷 韩国_1"]
        self.assertEqual((kr["path"], kr["is_landing"]), ("direct", False))
        self.assertFalse(kr["liveness"]["first_round"]["alive"])
        self.assertIn("lines_done", report["timeline_seconds"])
        # 统一导出: 落地节点在配置中经前置组链式出网
        self.assertIn("dialer-proxy: 🛡️ Front前置", exported["yaml"])
        return report, exported

    def test_full_flow_mihomo(self):
        self.check_full_flow("mihomo")

    def test_full_flow_singbox_matches_mihomo(self):
        report, exported = self.check_full_flow("sing-box")
        outbounds = {o["tag"]: o for o in exported["json"]["outbounds"]}
        landing = next(o for tag, o in outbounds.items() if tag.endswith("_Lnd"))
        self.assertEqual(landing["detour"], "🛡️ Front前置")
        self.assertNotIn("detour", next(o for tag, o in outbounds.items() if "Key日本" in tag))
        self.setUp()
        mihomo_report, _ = self.check_full_flow("mihomo")

        def verdicts(rep):
            return sorted((r["orig_name"], r["final_name"], r["path"], r["is_key"]) for r in rep["results"])
        self.assertEqual(verdicts(report), verdicts(mihomo_report))
        self.assertEqual({e["name"] for e in report["eliminated"]}, {e["name"] for e in mihomo_report["eliminated"]})

    def test_cloud_profile_skips_chain_liveness(self):
        for kernel in ("mihomo", "sing-box"):
            with self.subTest(kernel=kernel):
                self.setUp()
                code, report, _ = self.run_flow(kernel, ["--profile", "ci"])
                dropped = {e["name"]: e["reason"] for e in report["eliminated"]}
                self.assertIn("云端", dropped["🇺🇸 美国_1_Lnd"])
                self.assertNotIn(("speed", "us1", "jp1"), self.events)

    def test_checkpoint_resume_reuses_finished_nodes(self):
        for kernel in ("mihomo", "sing-box"):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as temp:
                self.setUp()
                checkpoint = str(Path(temp) / "ckpt.json")
                _, first, _ = self.run_flow(kernel, ["--checkpoint", checkpoint])
                self.setUp()
                code, second, _ = self.run_flow(kernel, ["--checkpoint", checkpoint])
                self.assertEqual(code, 0)
                self.assertEqual((self.events, self.alive_calls), ([], 0))
                self.assertEqual(sorted(r["orig_name"] for r in first["results"]),
                                 sorted(r["orig_name"] for r in second["results"]))
                self.assertEqual({e["name"] for e in first["eliminated"]}, {e["name"] for e in second["eliminated"]})

    def test_checkpoint_from_other_kernel_is_not_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = str(Path(temp) / "ckpt.json")
            self.run_flow("mihomo", ["--checkpoint", checkpoint])
            self.setUp()
            self.run_flow("sing-box", ["--checkpoint", checkpoint])
        self.assertGreater(self.alive_calls, 0)
        self.assertIn(("speed", "jp1", None), self.events)

    def test_checkpoint_enabled_by_default_and_can_be_disabled(self):
        from engine.report import default_checkpoint_path
        args_default = importlib.import_module("argparse").Namespace(
            checkpoint=None, no_checkpoint=False, output="out_a.yaml", merge_into=None
        )
        ckpt_path = default_checkpoint_path(args_default, "mihomo")
        self.assertIsNotNone(ckpt_path)
        self.assertTrue(ckpt_path.endswith(".json"))
        args_disabled = importlib.import_module("argparse").Namespace(
            checkpoint=None, no_checkpoint=True, output="out_a.yaml", merge_into=None
        )
        self.assertIsNone(default_checkpoint_path(args_disabled, "mihomo"))


# 落地节点多前置备用: 三个快的直连节点均可作前置，落地节点只能经前置连通
FRONTED_NODES = [
    {"name": "🇯🇵 日本_1", "type": "trojan", "server": "jp1", "port": 443},
    {"name": "🇸🇬 新加坡_1", "type": "trojan", "server": "sg1", "port": 443},
    {"name": "🇭🇰 香港_1", "type": "trojan", "server": "hk1", "port": 443},
    {"name": "🇺🇸 美国_1_Lnd", "type": "trojan", "server": "us1", "port": 443, "dialer-proxy": "🛡️ Front前置"},
]
FRONTED_SPEED = {
    "jp1": [{"verdict": "qualified", "stable_mbps": 30.0, "floor_mbps": 25.0}],
    "sg1": [{"verdict": "qualified", "stable_mbps": 25.0, "floor_mbps": 20.0}],
    "hk1": [{"verdict": "qualified", "stable_mbps": 20.0, "floor_mbps": 15.0}],
}


class TestLandingFrontFallback(FlowHarness):
    """某个前置到落地节点不通时换下一个前置 (最多 3 个)，不因单个前置不兼容而误删落地节点。两条流水线行为一致。"""
    NODES = FRONTED_NODES
    SPEED_PLAN = FRONTED_SPEED

    def is_alive(self, server, front, attempt):
        if server != "us1":
            return True
        if front is None:
            return False
        if front != "jp1":
            time.sleep(0.3)  # 经日本_1 的测活先返回，首个服务检测前置即为日本_1
        return True

    def run_both(self, check, **kwargs):
        for kernel in ("mihomo", "sing-box"):
            with self.subTest(kernel=kernel):
                self.setUp()
                code, report, _ = self.run_flow(kernel, **kwargs)
                self.assertEqual(code, 0)
                check(report)

    @staticmethod
    def landing(report):
        return {r["orig_name"]: r for r in report["results"]}.get("🇺🇸 美国_1_Lnd")

    @staticmethod
    def drop_reason(report):
        return {e["name"]: e["reason"] for e in report["eliminated"]}.get("🇺🇸 美国_1_Lnd")

    def test_service_switches_front_when_first_front_cannot_reach_node(self):
        self.exit_for = lambda server, front: None if (server, front) == ("us1", "jp1") else EXIT_IP[server]

        def check(report):
            row = self.landing(report)
            self.assertIsNotNone(row, report["eliminated"])
            self.assertEqual((row["front_node"], row["exit_ip"]), ("🇸🇬 新加坡_1", EXIT_IP["us1"]))
            self.assertEqual([(a["stage"], a["front"]) for a in row["front_attempts"]], [("service", "🇯🇵 日本_1")])
        self.run_both(check, speed=False)

    def test_speed_switches_front_when_front_yields_no_samples(self):
        self.SPEED_PLAN = {**FRONTED_SPEED, ("us1", "jp1"): [UNREACHABLE, UNREACHABLE],
                           ("us1", "sg1"): [{"verdict": "qualified", "stable_mbps": 18.0, "floor_mbps": 12.0}]}

        def check(report):
            row = self.landing(report)
            self.assertIsNotNone(row, report["eliminated"])
            self.assertEqual(row["speed_front_node"], "🇸🇬 新加坡_1")
            self.assertEqual(row["speed_result"]["stable_mbps"], 18.0)
            self.assertEqual([(a["stage"], a["front"]) for a in row["front_attempts"]], [("speed", "🇯🇵 日本_1")])
            self.assertLess(self.events.index(("speed", "us1", "jp1")), self.events.index(("speed", "us1", "sg1")))
            self.assertNotIn(("speed", "us1", "hk1"), self.events)
            self.assertEqual([f["orig_name"] for f in report["landing_speed_fronts"]],
                             ["🇯🇵 日本_1", "🇸🇬 新加坡_1", "🇭🇰 香港_1"])
        self.run_both(check)

    def test_unreachable_through_all_fronts_including_key_is_eliminated(self):
        self.SPEED_PLAN = {**FRONTED_SPEED, **{("us1", f): [UNREACHABLE, UNREACHABLE] for f in ("jp1", "sg1", "hk1")}}

        def check(report):
            self.assertIsNone(self.landing(report))
            self.assertIn("均取不到测速样本", self.drop_reason(report))
            self.assertEqual(sum(1 for e in self.events if e[1] == "us1"), 6)  # 3 个前置，各含一次无样本重测
        self.run_both(check)

    def test_unreachable_through_non_key_fronts_is_only_noted(self):
        keep = {"verdict": "keep", "stable_mbps": 8.0, "floor_mbps": 6.5}
        self.SPEED_PLAN = {"jp1": [keep, keep], "sg1": [keep, keep], "hk1": [keep, keep],
                           **{("us1", f): [UNREACHABLE, UNREACHABLE] for f in ("jp1", "sg1", "hk1")}}

        def check(report):
            row = self.landing(report)
            self.assertIsNotNone(row, report["eliminated"])
            self.assertIn("前置均未入选 Key", row["speed_note"])
            self.assertTrue(any(r["is_front_fallback"] for r in report["results"]))
        self.run_both(check)

    def test_slow_landing_behind_key_front_is_eliminated(self):
        self.SPEED_PLAN = {**FRONTED_SPEED, "us1": [{"verdict": "drop", "stable_mbps": 2.0, "floor_mbps": 1.0}]}

        def check(report):
            self.assertIsNone(self.landing(report))
            self.assertIn("低于淘汰线", self.drop_reason(report))
        self.run_both(check)

    def test_landing_exit_equal_to_front_exit_is_rejected(self):
        self.exit_for = lambda server, front: EXIT_IP["jp1"] if server == "us1" else EXIT_IP[server]

        def check(report):
            self.assertIn("出口与前置节点或本机出口重合", self.drop_reason(report))
        self.run_both(check, speed=False)


class TestLandingSpeedParallel(FlowHarness):
    """链路容量足够时落地测速经不同前置多路并行；前置排名在直连服务检测全部完成后才进行。"""
    NODES = FRONTED_NODES[:3] + [
        FRONTED_NODES[3],
        {"name": "🇺🇸 美国_2_Lnd", "type": "trojan", "server": "us2", "port": 443, "dialer-proxy": "🛡️ Front前置"},
        {"name": "🇺🇸 美国_3_Lnd", "type": "trojan", "server": "us3", "port": 443, "dialer-proxy": "🛡️ Front前置"},
    ]
    FAST = {"verdict": "qualified", "stable_mbps": 18.0, "floor_mbps": 12.0}
    SPEED_PLAN = {**FRONTED_SPEED, "us1": [FAST], "us2": [FAST], "us3": [FAST]}

    def is_alive(self, server, front, attempt):
        # 落地只能经 jp1 测活，服务检测都经 jp1 转发；测速可经任一前置
        return server in ("jp1", "sg1", "hk1") or (server.startswith("us") and front == "jp1")

    def fake_services(self, proxies, google_region, dims):
        with self.lock:
            self.events.append(("service", *self.owner(proxies["http"]), time.monotonic()))
        # 落地服务检测较慢：排名前置时仍在进行，jp1 应被排除在测速轮换之外
        time.sleep(0.3 if self.owner(proxies["http"])[1] is not None else 0.05)
        return {}

    def fake_measure(self, proxy_url, targets=None, **options):
        server, front = self.owner(proxy_url)
        started = time.monotonic()
        if front is not None:
            time.sleep(0.2)
        measured = super().fake_measure(proxy_url, targets, **options)
        with self.lock:
            self.spans.append((server, front, started, time.monotonic(), options.get("rate_limit_mbps")))
        return measured

    def run_with_capacity(self, kernel, capacity):
        from engine.speed import TrafficMonitor
        self.spans = []
        with patch.dict(EXIT_IP, {"us2": "1.0.0.8", "us3": "1.0.0.9"}), patch.dict(CC, {"us2": "US", "us3": "US"}), \
                patch.object(TrafficMonitor, "available", new=property(lambda s: capacity is not None)), \
                patch.object(TrafficMonitor, "capacity_mbps", lambda s, floor=0.0: capacity):
            return self.run_flow(kernel)

    def landing_spans(self):
        return sorted((s for s in self.spans if s[1] is not None), key=lambda s: s[2])

    def test_landing_speed_runs_two_lanes_through_different_fronts(self):
        for kernel in ("mihomo", "sing-box"):
            with self.subTest(kernel=kernel):
                self.setUp()
                code, report, _ = self.run_with_capacity(kernel, 54.5)
                self.assertEqual(code, 0)
                self.assertEqual(report["pipeline"]["landing_speed_workers"], 2)
                spans = self.landing_spans()
                self.assertEqual(len(spans), 3)
                # 至少两次落地测速时间重叠，且重叠的两次经不同前置；单路上限为落地上限
                overlaps = [(a, b) for i, a in enumerate(spans) for b in spans[i + 1:] if b[2] < a[3]]
                self.assertTrue(overlaps, spans)
                self.assertTrue(all(a[1] != b[1] for a, b in overlaps), overlaps)
                # 落地服务检测仍经 jp1 时，测速首选前置在 sg1 / hk1 之间轮换，不占用 jp1
                self.assertEqual({s[1] for s in spans}, {"sg1", "hk1"})
                self.assertEqual({s[4] for s in spans}, {20.0})
                # 直连测速仍按直连上限
                self.assertEqual({s[4] for s in self.spans if s[1] is None}, {40.0})
                landed = {r["orig_name"]: r for r in report["results"] if r["is_landing"]}
                self.assertEqual(len(landed), 3)
                self.assertTrue(all(r["speed_final"] for r in landed.values()))

    def test_landing_speed_stays_serial_when_capacity_unknown(self):
        for kernel in ("mihomo", "sing-box"):
            with self.subTest(kernel=kernel):
                self.setUp()
                code, report, _ = self.run_with_capacity(kernel, None)
                self.assertEqual(code, 0)
                self.assertEqual(report["pipeline"]["landing_speed_workers"], 1)
                spans = self.landing_spans()
                for prev, nxt in zip(spans, spans[1:]):
                    self.assertLessEqual(prev[3], nxt[2])

    def test_landing_fronts_ranked_after_direct_services_finish(self):
        code, report, _ = self.run_with_capacity("mihomo", 54.5)
        self.assertEqual(code, 0)
        direct_services = [e[3] for e in self.events if e[0] == "service" and e[2] is None and e[1] in ("jp1", "sg1", "hk1")]
        self.assertEqual(len(direct_services), 3)
        first_landing = self.landing_spans()[0][2]
        self.assertLess(max(direct_services), first_landing)
        timeline = report["timeline_seconds"]
        self.assertLessEqual(timeline["direct_speed_done"], timeline["direct_service_done"])
        self.assertIn("service_line_done", timeline)


class TestFlowResilience(FlowHarness):
    """实跑发现的前置依赖与不完整结果不能假成功，两种内核使用同一验收。"""
    FAST = {"verdict": "qualified", "stable_mbps": 20.0, "floor_mbps": 15.0}

    def each_kernel(self):
        for kernel in ("mihomo", "sing-box"):
            self.setUp()
            yield kernel

    def test_landing_is_not_exported_when_its_only_capable_front_is_dropped(self):
        self.NODES = [NODES[0], FRONTED_NODES[-1], dict(NODES[4], type="http")]
        self.SPEED_PLAN = {"jp1": [{"verdict": "drop", "stable_mbps": 2.0, "floor_mbps": 1.0}],
                           "sg1": [self.FAST]}
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 0)
                self.assertEqual([r["orig_name"] for r in report["results"]], ["🇸🇬 新加坡_1"])
                dropped = {e["name"]: e for e in report["eliminated"]}
                self.assertIn("无已验证且保留", dropped["🇺🇸 美国_1_Lnd"]["reason"])
                self.assertIn("无法为落地节点测速", dropped["🇺🇸 美国_1_Lnd"]["speed_note"])
                self.assertNotIn("美国_1_Lnd", exported["yaml"])

    def test_landing_waits_for_only_front_quiet_retest(self):
        self.NODES = [NODES[0], FRONTED_NODES[-1]]
        self.SPEED_PLAN = {"jp1": [{"verdict": "drop", "stable_mbps": 3.0, "floor_mbps": 1.0,
                                    "contention": {"contended": True}}, self.FAST], "us1": [self.FAST]}
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, _ = self.run_flow(kernel)
                self.assertEqual(code, 0)
                rows = {r["orig_name"]: r for r in report["results"]}
                self.assertIn("quiet_retest", rows["🇯🇵 日本_1"]["speed_result"])
                self.assertTrue(rows["🇺🇸 美国_1_Lnd"]["speed_final"])
                self.assertEqual(rows["🇺🇸 美国_1_Lnd"]["speed_front_node"], "🇯🇵 日本_1")

    def test_landing_waits_for_front_exit_evidence(self):
        self.NODES = [NODES[0], FRONTED_NODES[-1]]
        self.SPEED_PLAN = {"jp1": [self.FAST], "us1": [self.FAST]}
        original_egress = self.fake_egress

        def slow_egress(proxies, **kwargs):
            if self.owner(proxies["http"])[0] == "jp1":
                time.sleep(0.15)
            return original_egress(proxies, **kwargs)
        self.fake_egress = slow_egress
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, _ = self.run_flow(kernel)
                self.assertEqual(code, 0)
                landing = next(r for r in report["results"] if r["is_landing"])
                self.assertTrue(landing["speed_final"])
                self.assertEqual(landing["speed_front_node"], "🇯🇵 日本_1")

    def test_unmarked_front_only_node_never_becomes_key(self):
        self.NODES = [NODES[0], {k: v for k, v in dict(FRONTED_NODES[-1], name="🏳️ 未知_1").items()
                                if k != "dialer-proxy"}]
        self.SPEED_PLAN = {"jp1": [self.FAST], "us1": [dict(self.FAST, stable_mbps=40.0)]}
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 0)
                landing = next(r for r in report["results"] if r["orig_name"] == "🏳️ 未知_1")
                self.assertEqual((landing["path"], landing["is_landing"], landing["is_key"]), ("front", True, False))
                self.assertNotIn("Key", landing["final_name"])
                import yaml
                groups = {g["name"]: g for g in yaml.safe_load(exported["yaml"])["proxy-groups"]}
                self.assertNotIn(landing["final_name"], groups["🛡️ Front前置"]["proxies"])
                if "json" in exported:
                    groups = {g["tag"]: g for g in exported["json"]["outbounds"]}
                    self.assertNotIn(landing["final_name"], groups["🛡️ Front前置"]["outbounds"])

    def test_all_dead_run_writes_report_without_export(self):
        self.NODES = [NODES[3]]
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 1)
                self.assertEqual(exported, {})
                self.assertEqual((report["qualified_count"], report["eliminated_count"]), (0, 1))
                self.assertFalse(report["eliminated"][0]["alive"])

    def test_failed_speed_task_cannot_be_exported_as_qualified(self):
        self.NODES = [NODES[0]]

        def fail_measure(*args, **kwargs):
            raise RuntimeError("measurement failed")
        self.fake_measure = fail_measure
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 1)
                self.assertEqual(exported, {})
                self.assertIn("测速失败", report["eliminated"][0]["reason"])

    def test_unhandled_worker_exception_cannot_silently_pass(self):
        self.NODES = [NODES[0]]
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel), \
                    patch("engine.speed.measure_with_retry", side_effect=RuntimeError("unexpected worker error")):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 1)
                self.assertEqual(exported, {})
                self.assertIn("检测任务未完成", report["eliminated"][0]["reason"])

    def test_service_report_keeps_browser_and_api_evidence(self):
        self.NODES = [NODES[0]]
        self.SPEED_PLAN = {"jp1": [self.FAST]}
        youtube = {"status": "failed", "reason": "browser_egress_unverified", "samples": [], "passed_count": 0}
        shield = {name: {"status": "passed"} for name in ("cloudflare", "chatgpt", "claude", "gemini")}
        ai = {"ai_supported": True, "details": {"openai": True, "claude": True, "gemini": True},
              "observations": {"openai": {"status": 200}}, "summary": {"score": "3/5"}}
        for kernel in self.each_kernel():
            self.services_result = {"ai": ai, "media": {"media_supported": False, "details": {}}, "shield": shield}
            with self.subTest(kernel=kernel), patch.object(FakeBrowserPool, "result", {"youtube": youtube, "shield": shield}):
                code, report, _ = self.run_flow(kernel, extra=["--tests", "all"])
                self.assertEqual(code, 0)
                row = report["results"][0]
                self.assertEqual(row["youtube_details"], youtube)
                self.assertEqual(row["shield_details"], shield)
                self.assertEqual(row["ai_observations"], ai["observations"])
                self.assertFalse(row["youtube_passed"])
                self.assertTrue(report["test_dimensions"]["browser_shield"])
                self.assertEqual(report["pipeline"]["service_workers"], budget()["browsers"])
                self.assertEqual(report["pipeline"]["speed_workers"], 1)

    def test_declared_landing_waits_for_direct_recheck_and_strips_lnd_when_direct_passes(self):
        self.NODES = [
            NODES[0],
            {"name": "🇭🇰 Fast香港_8_Lnd", "type": "vless", "server": "hk1", "port": 443, "dialer-proxy": "🛡️ Front前置"},
        ]
        self.SPEED_PLAN = {"jp1": [self.FAST], "hk1": [self.FAST]}

        def is_alive(server, front, attempt):
            if server == "hk1":
                if front is not None:
                    return True  # 第二轮前置更快返回
                time.sleep(0.08)
                return attempt > 1  # 首轮失败，第二轮慢速直连复测成功
            return True
        self.is_alive = is_alive

        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, exported = self.run_flow(kernel)
                self.assertEqual(code, 0)
                hk = next(r for r in report["results"] if r["orig_name"] == "🇭🇰 Fast香港_8_Lnd")
                self.assertEqual((hk["path"], hk["is_landing"]), ("direct", False))
                self.assertNotIn("_Lnd", hk["final_name"])
                self.assertNotIn("dialer-proxy: 🛡️ Front前置", exported["yaml"])

    def test_direct_key_candidate_failing_final_recheck_loses_key(self):
        self.NODES = [NODES[0], dict(NODES[4], server="sg1")]
        self.SPEED_PLAN = {"jp1": [self.FAST], "sg1": [self.FAST]}

        self.is_alive = lambda server, front, attempt: True
        # 初测采样连通、测速后最终直连复核采样失败
        self.sample_alive = lambda server, front, n: not (server == "jp1" and n >= 2)

        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel):
                code, report, _ = self.run_flow(kernel)
                self.assertEqual(code, 0)
                by_name = {r["orig_name"]: r for r in report["results"]}
                self.assertFalse(by_name["🇯🇵 日本_1"]["is_key"])
                self.assertIn("不稳定", by_name["🇯🇵 日本_1"]["key_reason"])
                self.assertTrue(by_name["🇸🇬 新加坡_1"]["is_key"])

    def test_checkpoint_resume_strips_stale_dialer_proxy_from_direct_node(self):
        self.NODES = [
            NODES[0],
            {"name": "🇭🇰 香港_2_Lnd", "type": "trojan", "server": "hk1", "port": 443, "dialer-proxy": "🛡️ Front前置"},
        ]
        self.SPEED_PLAN = {"jp1": [self.FAST], "hk1": [self.FAST]}
        self.is_alive = lambda server, front, attempt: True
        for kernel in self.each_kernel():
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as temp:
                ckpt = str(Path(temp) / "ckpt.json")
                self.run_flow(kernel, ["--checkpoint", ckpt])
                self.setUp()
                code, report, exported = self.run_flow(kernel, ["--checkpoint", ckpt])
                self.assertEqual(code, 0)
                hk = next(r for r in report["results"] if r["orig_name"] == "🇭🇰 香港_2_Lnd")
                self.assertEqual((hk["path"], hk["is_landing"]), ("direct", False))
                self.assertNotIn("dialer-proxy: 🛡️ Front前置", exported["yaml"])


class TestStagedLiveness(FlowHarness):
    """分级测活：死节点只花一次门禁 + 一次复测；出口未验证不进入服务与测速；Key 复核合并样本。"""
    FAST = {"verdict": "qualified", "stable_mbps": 20.0, "floor_mbps": 15.0}

    def test_dead_node_costs_one_gate_and_one_recheck(self):
        self.NODES = [NODES[0], NODES[3]]
        self.SPEED_PLAN = {"jp1": [self.FAST]}
        code, report, _ = self.run_flow("mihomo")
        self.assertEqual(code, 0)
        self.assertEqual(self.gates[("198.51.100.1", None)], 2)
        self.assertNotIn(("198.51.100.1", None), self.samples)
        self.assertEqual(self.gates[("198.51.100.1", "jp1")], 1)  # 经前置也只门禁一次

    def test_services_and_speed_skip_when_egress_unverified(self):
        self.NODES = [NODES[0], NODES[4]]
        self.SPEED_PLAN = {"jp1": [self.FAST], "sg1": [self.FAST]}
        self.exit_for = lambda server, front: None if server == "sg1" else EXIT_IP[server]
        code, report, _ = self.run_flow("mihomo")
        dropped = {e["name"]: e["reason"] for e in report["eliminated"]}
        self.assertIn("未验证到公网出口", dropped["🇸🇬 新加坡_1"])
        self.assertNotIn(("speed", "sg1", None), self.events)

    def test_key_recheck_pools_loss(self):
        self.NODES = [NODES[0]]
        self.SPEED_PLAN = {"jp1": [self.FAST]}
        original = self.fake_sample

        def one_loss_on_recheck(url, samples=10, **kwargs):
            res = original(url, samples=samples, **kwargs)
            if self.samples[self.owner(url)] == 2:
                res.loss_count, res.loss_rate = 2, 20.0  # 复核 10 次丢 2 次
            return res
        self.fake_sample = one_loss_on_recheck
        code, report, _ = self.run_flow("mihomo")
        row = report["results"][0]
        self.assertEqual(row["loss_rate"], 10.0)  # 20 个样本丢 2 个，而不是取两轮最大值 20%
        self.assertTrue(row["is_key"])

    def test_old_checkpoint_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            ckpt = Path(temp) / "ckpt.json"
            ckpt.write_text(json.dumps({"version": 3, "kernel": "mihomo", "fingerprint": "x", "rows": {}}), encoding="utf-8")
            self.NODES = [NODES[0]]
            self.SPEED_PLAN = {"jp1": [self.FAST]}
            code, report, _ = self.run_flow("mihomo", ["--checkpoint", str(ckpt)])
            self.assertEqual(code, 0)
            self.assertGreater(self.alive_calls, 0)


if __name__ == "__main__":
    unittest.main()
