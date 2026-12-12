# -*- coding: utf-8 -*-
"""测活：门禁单次探测、预期响应校验、丢包统计、新建/复用连接分开计时、样本合并与前置挑选。"""
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.liveness import (Target, gate, gate_any, merge, pick_chain_fronts, rank_chain_fronts, rotate_first_front,
                             sample)


class Endpoint(BaseHTTPRequestHandler):
    """每个实例服务一条 TCP 连接：首个请求延迟 0.2 s 模拟跨境握手开销。"""
    protocol_version = "HTTP/1.1"
    counter = {"flaky": 0}

    def do_GET(self):
        first = not getattr(self, "_served", False)
        self._served = True
        if first and not self.path.startswith("/hang"):
            time.sleep(0.2)
        if self.path.startswith("/hang"):
            time.sleep(3)
        if self.path.startswith("/flaky"):
            Endpoint.counter["flaky"] += 1
            if Endpoint.counter["flaky"] % 4 == 0:
                self.close_connection = True
                self.connection.close()  # 不回应即断开 = 一次丢包
                return
        status, body = {"/204": (204, b""), "/200": (200, b"portal"), "/apple": (200, b"<HTML>Success</HTML>"),
                        "/apple-bad": (200, b"<HTML>Login</HTML>"), "/flaky": (204, b"")}.get(
            self.path.split("?")[0], (204, b""))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LivenessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def t(self, path, status=204, marker=None):
        return Target(self.base + path, status, marker)

    def test_200_on_204_endpoint_is_failure(self):
        self.assertFalse(gate(None, self.t("/200")).ok)
        self.assertTrue(gate(None, self.t("/204")).ok)

    def test_apple_requires_success_body(self):
        self.assertTrue(gate(None, self.t("/apple", 200, "Success")).ok)
        res = gate(None, self.t("/apple-bad", 200, "Success"))
        self.assertFalse(res.ok)
        self.assertIn("marker", res.error)

    def test_gate_timeout_fast(self):
        started = time.monotonic()
        res = gate(None, self.t("/hang"), timeout=0.5)
        self.assertFalse(res.ok)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_loss_counts_and_rate(self):
        Endpoint.counter["flaky"] = 0
        res = sample(None, samples=8, targets=(self.t("/flaky"),), pause=0)
        self.assertEqual((res.total, res.loss_count), (8, 2))
        self.assertAlmostEqual(res.loss_rate, 25.0)
        self.assertTrue(res.alive)

    def test_all_wrong_status_is_dead(self):
        res = sample(None, samples=6, targets=(self.t("/200"),), pause=0)
        self.assertFalse(res.alive)
        self.assertEqual(res.loss_rate, 100.0)
        self.assertLess(res.total, 6)  # 起始连续失败熔断

    def test_jitter_ignores_handshake(self):
        res = sample(None, samples=8, targets=(self.t("/204"), self.t("/apple", 200, "Success")), pause=0)
        self.assertGreaterEqual(res.handshake_ms, 180)
        self.assertLess(res.delay_ms, 100)
        self.assertLess(res.jitter_ms, 100)
        self.assertEqual(res.loss_count, 0)

    def test_merge_pools_samples(self):
        a = sample(None, samples=10, targets=(self.t("/204"),), pause=0)
        Endpoint.counter["flaky"] = 2  # 计数 3..12，第 4、8、12 次断开 = 3 次丢包
        b = sample(None, samples=10, targets=(self.t("/flaky"),), pause=0)
        self.assertEqual(b.loss_count, 3)
        merged = merge(a, b)
        self.assertEqual((merged.total, merged.loss_count), (20, 3))
        self.assertAlmostEqual(merged.loss_rate, 15.0)
        self.assertTrue(merged.alive)

    def test_gate_any_returns_first_alive(self):
        key, results = gate_any({"bad": (None, self.t("/200")), "good": (None, self.t("/204"))}, timeout=2)
        self.assertEqual(key, "good")
        self.assertFalse(results.get("bad", gate(None, self.t("/200"))).ok)
        self.assertEqual(gate_any({}, timeout=1), (None, {}))


class FrontPickTest(unittest.TestCase):
    def row(self, idx, server, loss=0.0, delay=50.0, **proxy):
        return {"idx": idx, "proxy": {"type": "trojan", "server": server, "port": 443, **proxy},
                "liveness": {"loss_rate": loss, "delay_ms": delay}}

    def test_rank_and_dedupe_hosts(self):
        rows = [self.row(0, "a", loss=10), self.row(1, "b", delay=200), self.row(2, "b", delay=20),
                self.row(3, "c", type="socks5"), self.row(4, "d", **{"dialer-proxy": "x"}), self.row(5, "e")]
        picked = rank_chain_fronts(rows, {"type": "trojan"})
        self.assertEqual([r["idx"] for r in picked], [2, 5, 0])

    def test_rotate_first_front_spreads_among_preferred(self):
        a, b, c = {"n": "a", "fast": True}, {"n": "b", "fast": False}, {"n": "c", "fast": True}
        plan = [a, b, c]
        fast = lambda f: f["fast"]
        self.assertEqual([f["n"] for f in rotate_first_front(plan, 0, fast)], ["a", "b", "c"])
        self.assertEqual([f["n"] for f in rotate_first_front(plan, 1, fast)], ["c", "a", "b"])
        self.assertEqual([f["n"] for f in rotate_first_front(plan, 2, fast)], ["a", "b", "c"])
        # 满足条件的不足 2 个时不轮换，备用前置一个不少
        self.assertEqual(rotate_first_front(plan, 1, lambda f: f is b), plan)

    def test_udp_landing_prefers_udp_front(self):
        rows = [self.row(0, "a"), self.row(1, "b", udp=True)]
        self.assertEqual([r["idx"] for r in pick_chain_fronts(rows, {"type": "hysteria2"}, limit=2)], [1, 0])


if __name__ == "__main__":
    unittest.main()
