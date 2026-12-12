# -*- coding: utf-8 -*-
"""内核适配：端口避让、网卡探测失败即停、监听配置 (前置链、物理直连中继)、真实内核启动与被拒节点隔离。"""
import os
import sys
import threading
import time
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.speed import TrafficMonitor
from contextlib import contextmanager
from unittest.mock import patch

from engine import kernels
from engine.kernels import (BLACKLIST_PORTS, MihomoKernel, SingboxKernel, _listener_config, _mihomo_config,
                            _singbox_listener_config, apply_physical_relay, clear_physical_interface_cache,
                            detect_physical_interface, find_singbox_bin, get_free_port, resolve_physical_interface)


class TestAdapters(unittest.TestCase):
    def test_node_views(self):
        proxy = {"name": "a", "type": "ss", "_singbox_outbound": {"type": "shadowsocks", "tag": "a"}}
        self.assertIs(MihomoKernel.node(proxy), proxy)
        self.assertEqual(SingboxKernel.node(proxy), {"type": "shadowsocks", "tag": "a"})


class TestSafetyAndIsolation(unittest.TestCase):
    """测试端口黑名单避让与物理网卡探测安全机制"""

    def test_port_avoids_blacklist(self):
        for _ in range(20):
            port = get_free_port()
            self.assertNotIn(port, BLACKLIST_PORTS)

    def test_detect_physical_interface_non_throwing(self):
        # 无论系统环境如何，该方法绝不应抛出未捕获异常
        iface = detect_physical_interface()
        if iface:
            self.assertIsInstance(iface, str)

    def test_resolve_physical_interface_fails_closed_when_tun_active(self):
        from unittest.mock import patch
        clear_physical_interface_cache()
        with patch("engine.kernels.sys.platform", "win32"), \
                patch("engine.kernels.detect_physical_interface", return_value=None), \
                patch("engine.kernels.detect_active_tun", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "活跃 TUN"):
                resolve_physical_interface(None)
            self.assertEqual(resolve_physical_interface("WLAN"), "WLAN")

    def test_mihomo_config_uses_redir_host_and_strips_node_interface_name(self):
        cfg = _mihomo_config([], [], "WLAN")
        self.assertEqual(cfg["interface-name"], "WLAN")
        self.assertEqual(cfg["dns"]["enhanced-mode"], "redir-host")
        self.assertIn("proxy-server-nameserver", cfg["dns"])
        for entry in cfg["dns"]["proxy-server-nameserver"] + cfg["dns"]["nameserver"]:
            self.assertNotIn("doh.pub", entry)
            self.assertNotIn("dns.alidns.com", entry)
        lcfg, _ = _listener_config(
            [(0, {"name": "a", "type": "ss", "server": "1.1.1.1", "port": 443, "interface-name": "BadIf", "routing-mark": 1}, None)],
            "WLAN",
        )
        self.assertNotIn("interface-name", lcfg["proxies"][0])
        self.assertNotIn("routing-mark", lcfg["proxies"][0])

    def test_kernel_env_caps_gomaxprocs_without_raising_user_limit(self):
        with patch.object(kernels.resources, "kernel_gomaxprocs", return_value=3):
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(kernels._kernel_env()["GOMAXPROCS"], "3")
            with patch.dict(os.environ, {"GOMAXPROCS": "16"}, clear=True):
                self.assertEqual(kernels._kernel_env()["GOMAXPROCS"], "3")
            with patch.dict(os.environ, {"GOMAXPROCS": "2"}, clear=True):
                self.assertEqual(kernels._kernel_env()["GOMAXPROCS"], "2")


TROJAN = {"type": "trojan", "tag": "jp", "server": "jp.example.com", "server_port": 443, "password": "x",
          "tls": {"enabled": True, "server_name": "jp.example.com"}, "detour": "stale-group"}
FRONT = {"type": "vless", "tag": "front", "server": "front.example.com", "server_port": 443,
         "uuid": "00000000-0000-0000-0000-000000000001", "tls": {"enabled": True, "server_name": "front.example.com"}}
# sing-box 严格解码配置，未知字段在启动时即被拒绝 (常见于新版客户端导出的私有扩展字段)
REJECTED = {"type": "vless", "tag": "bad", "server": "bad.example.com", "server_port": 443,
            "uuid": "00000000-0000-0000-0000-000000000002", "private_extension": 1}


class TestPhysicalRelay(unittest.TestCase):
    def test_only_outbounds_leaving_the_machine_use_relay(self):
        outs = [{"type": "trojan", "tag": "node-0", "server": "1.1.1.1"},
                {"type": "vless", "tag": "front-anchor", "server": "2.2.2.2"},
                {"type": "socks", "tag": "node-1", "server": "landing.test", "detour": "front-anchor"},
                {"type": "socks", "tag": "client", "server": "127.0.0.1", "server_port": 3067}]
        apply_physical_relay(outs, ("127.0.0.1", 40001))
        detours = {o["tag"]: o.get("detour") for o in outs}
        self.assertEqual(detours["node-0"], "physical-relay")
        self.assertEqual(detours["front-anchor"], "physical-relay")
        self.assertEqual(detours["node-1"], "front-anchor")
        self.assertIsNone(detours["client"])
        self.assertEqual(outs[-1], {"type": "socks", "tag": "physical-relay", "server": "127.0.0.1",
                                    "server_port": 40001})

    def test_no_relay_leaves_outbounds_untouched(self):
        outs = [{"type": "trojan", "tag": "node-0", "server": "1.1.1.1"}]
        apply_physical_relay(outs, None)
        self.assertEqual(outs, [{"type": "trojan", "tag": "node-0", "server": "1.1.1.1"}])


class TestListenerConfig(unittest.TestCase):
    def test_each_node_gets_own_inbound_and_chains_share_one_front(self):
        keys = ["jp", ("us", 0), ("sg", 0)]
        config, ports = _singbox_listener_config([(keys[0], TROJAN, None), (keys[1], dict(TROJAN, tag="us"), FRONT),
                                          (keys[2], dict(TROJAN, tag="sg"), FRONT)])
        outs = {o["tag"]: o for o in config["outbounds"]}
        fronts = [tag for tag in outs if tag.startswith("front_")]
        self.assertEqual(len(fronts), 1)
        # 直连节点剥离输入里残留的 detour；经前置的节点 detour 指向同一个前置出站
        self.assertNotIn("detour", outs["node_0"])
        self.assertEqual((outs["node_1"]["detour"], outs["node_2"]["detour"]), (fronts[0], fronts[0]))
        self.assertEqual(TROJAN["detour"], "stale-group")  # 不改动调用方的节点配置
        rules = {rule["inbound"][0]: rule["outbound"] for rule in config["route"]["rules"]}
        for idx, key in enumerate(keys):
            inbound = config["inbounds"][idx]
            self.assertEqual((inbound["listen"], inbound["listen_port"]), ("127.0.0.1", ports[key]))
            self.assertEqual(rules[inbound["tag"]], f"node_{idx}")
        self.assertEqual(len(set(ports.values())), len(keys))

    def test_relay_carries_nodes_and_fronts_but_not_chained_nodes(self):
        config, _ = _singbox_listener_config([("jp", TROJAN, None), ("us", dict(TROJAN, tag="us"), FRONT)],
                                     relay=("127.0.0.1", 40001))
        detours = {o["tag"]: o.get("detour") for o in config["outbounds"]}
        self.assertEqual(detours["node_0"], "physical-relay")
        self.assertEqual(detours["front_0"], "physical-relay")
        self.assertEqual(detours["node_1"], "front_0")


class LocalTarget(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class TestRealKernel(unittest.TestCase):
    """用技能自带 sing-box 内核实际启动测试监听 (无内核时跳过)。"""

    @classmethod
    def setUpClass(cls):
        cls.binary = find_singbox_bin()
        if not cls.binary:
            raise unittest.SkipTest("未找到 sing-box 内核")

    def test_rejected_node_is_isolated_and_others_serve_traffic(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalTarget)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        target = f"http://127.0.0.1:{server.server_address[1]}/generate_204"
        direct = {"type": "direct", "tag": "direct"}
        entries = [("a", direct, None), ("bad", REJECTED, None), ("b", direct, None), (("jp", 0), TROJAN, FRONT)]
        monitor = TrafficMonitor()
        try:
            with ExitStack() as stack:
                stack.callback(monitor.stop)
                # 中继地址无需真实监听：启动阶段只校验配置与出站依赖 (detour 链)
                ports, failed = SingboxKernel(self.binary, relay=("127.0.0.1", 9)).start(
                    stack, entries, monitor=monitor, shard_size=8)
                self.assertEqual(sorted(map(str, ports)), sorted(map(str, ["a", "b", ("jp", 0)])))
                self.assertIn("sing-box 启动失败", failed["bad"])
                self.assertIn("private_extension", failed["bad"])
                proxy = f"http://127.0.0.1:{ports['a']}"
                session = requests.Session()
                session.trust_env = False
                self.assertEqual(session.get(target, proxies={"http": proxy}, timeout=5).status_code, 204)
                deadline = time.monotonic() + 5
                while not monitor.available and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(monitor.available, "未收到 sing-box Clash API 的 /traffic 流量样本")
        finally:
            server.shutdown()
            server.server_close()


class TestNodeGroupIsolation(unittest.TestCase):
    def test_rejected_node_is_isolated_without_failing_the_group(self):
        started = []

        @contextmanager
        def fake_run(binary, config, ports, monitor=None):
            names = {p["name"]: p for p in config["proxies"]}
            if any(p.get("server") == "bad" for p in names.values()):
                raise kernels.KernelStartError("Parse config error")
            started.append(len(ports))
            yield

        entries = [(i, {"name": f"n{i}", "type": "ss", "server": "bad" if i == 5 else "ok", "port": 1}, None)
                   for i in range(8)]
        with patch.object(kernels, "_run_mihomo", fake_run), \
                patch.object(kernels, "find_mihomo_bin", return_value="kernel"), \
                patch.object(kernels, "detect_physical_interface", return_value=None), ExitStack() as stack:
            ports, failed = kernels.start_node_group(stack, entries, shard_size=8)
        self.assertEqual(sorted(failed), [5])
        self.assertEqual(sorted(ports), [0, 1, 2, 3, 4, 6, 7])
        self.assertEqual(sum(started), 7)

    def test_chain_entries_load_each_front_once(self):
        front = {"name": "f", "type": "vless", "server": "f", "port": 443}
        entries = [(("a", 0), {"name": "a", "type": "tuic", "server": "a", "port": 1}, front),
                   (("b", 0), {"name": "b", "type": "tuic", "server": "b", "port": 1}, front)]
        config, ports = kernels._listener_config(entries, None)
        fronts = [p for p in config["proxies"] if p["name"].startswith("front_")]
        self.assertEqual(len(fronts), 1)
        self.assertTrue(all(p.get("dialer-proxy") == fronts[0]["name"]
                            for p in config["proxies"] if p["name"].startswith("node_")))
        self.assertEqual(len(set(ports.values())), 2)

    def test_real_mihomo_isolates_rejected_node(self):
        binary = kernels.find_mihomo_bin()
        if not binary:
            self.skipTest("未找到 mihomo 内核")
        entries = [("a", {"name": "a", "type": "direct"}, None),
                   ("bad", {"name": "bad", "type": "no-such-type", "server": "x", "port": 1}, None),
                   ("b", {"name": "b", "type": "direct"}, None)]
        monitor = TrafficMonitor()
        with ExitStack() as stack:
            stack.callback(monitor.stop)
            ports, failed = kernels.start_node_group(stack, entries, mihomo_bin=binary, monitor=monitor,
                                                           shard_size=8)
            self.assertEqual(sorted(ports), ["a", "b"])
            self.assertIn("unsupport proxy type", failed["bad"])
            self.assertTrue(all(kernels.wait_port_open(port, timeout=1) for port in ports.values()))


if __name__ == "__main__":
    unittest.main()
