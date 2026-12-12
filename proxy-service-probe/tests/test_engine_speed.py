# -*- coding: utf-8 -*-
"""持续下载测速 (内存流式、稳态窗口判定、防突发、带宽上限、目标回退、贴近门槛重测) 与运行环境 Profile 的行为测试。

测速用例经真实 HTTP 代理路径执行：本地服务同时充当代理，requests 以绝对 URI 向它发起 GET，
由服务端按场景控制下发速率。为缩短用时，网络用例把观测窗口缩小到秒级 (判定逻辑与默认参数相同)。
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(BASE_DIR), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from engine import speed as speed_probe
from engine.speed import TrafficMonitor, assess_contention, measure_with_retry
from engine.speed import (default_criteria, measure_download_sustained, measure_node_speed,
                              measure_with_retry, apply_speed_result, speed_qualified, steady_stats,
                              steady_verdict)
from engine.speed import PROFILES, apply_profile, detect_profile, landing_parallelism, validate_speed_options
from engine import kernels as mihomo_runner

CHUNK = 16 * 1024
MBPS = 125_000  # bytes/s

# 用户节点 "美国_11" 的真实逐秒曲线 (直连新建连接，YouTube 实测可流畅播放 4K、连接速度约 15 Mbps)
US11_DIRECT = [1.311, 2.49, 2.49, 3.801, 4.981, 2.053, 6.966, 8.845, 7.826, 8.738,
               8.607, 12.146, 7.602, 10.093, 10.617, 6.27, 15.37, 19.386, 10.486, 15.991]


def measure_row(proxy_url, options, targets=None):
    """与流水线测速任务相同: 单节点完整测速 (贴近门槛重测一次)，结论写回 row。"""
    row = {}
    measured, _ = measure_with_retry(proxy_url, options, targets)
    apply_speed_result(row, measured, options["criteria"])
    return row


def _rate_schedule(path):
    """按路径返回 (秒 -> 下发速率 bytes/s) 的场景；None 表示不限速。"""
    if path.endswith("/steady"):
        return lambda t: 16 * MBPS                             # 16 Mbps 稳定
    if path.endswith("/burst"):
        return lambda t: None if t < 1.5 else 2 * MBPS         # 先突发，1.5 秒后限到 2 Mbps
    if path.endswith("/slow"):
        return lambda t: 2 * MBPS                              # 2 Mbps
    return lambda t: None                                      # 不限速


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/html"):
            body = b"<html>captive portal</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        schedule = _rate_schedule(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        started = time.monotonic()
        payload = b"\0" * CHUNK
        try:
            while time.monotonic() - started < 15:
                self.wfile.write(payload)
                rate = schedule(time.monotonic() - started)
                if rate:
                    time.sleep(CHUNK / rate)
        except (ConnectionError, OSError):
            pass


# 缩小的观测参数：至少 4 秒、最多 6 秒、稳态窗口取最后 3 秒
FAST_CRITERIA = {"window_seconds": 3, "min_observe_seconds": 4, "max_observe_seconds": 6,
                 "min_stable_mbps": 12.0, "min_floor_mbps": 6.0, "drop_below_mbps": 6.0}


class TestSustainedDownload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.proxy = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def measure(self, path, **options):
        options.setdefault("criteria", FAST_CRITERIA)
        options.setdefault("rate_limit_mbps", 0)
        return measure_download_sustained(f"http://speed.test{path}", self.proxy, **options)

    def test_steady_node_qualifies_after_min_observe(self):
        result = self.measure("/steady")
        self.assertEqual((result["status"], result["verdict"]), ("complete", "qualified"), result)
        self.assertTrue(speed_qualified(result))
        self.assertAlmostEqual(result["stable_mbps"], 16.0, delta=3.0)
        self.assertEqual(result["observed_seconds"], 4)
        self.assertIsNotNone(result["ttfb_ms"])

    def test_burst_then_throttle_is_dropped(self):
        # 开头突发的秒数不在稳态窗口内：限速后的 2 Mbps 决定结论
        result = self.measure("/burst")
        self.assertEqual(result["verdict"], "drop", result)
        self.assertFalse(speed_qualified(result))
        self.assertGreater(result["peak_mbps"], 50)
        self.assertLess(result["stable_mbps"], 4)

    def test_rate_cap_bounds_measurement_and_marks_capped(self):
        result = self.measure("/fast", rate_limit_mbps=20.0)
        self.assertEqual(result["verdict"], "qualified", result)
        self.assertLessEqual(result["stable_mbps"], 21.0)
        self.assertTrue(result["capped"])

    def test_html_target_falls_back_to_next_target(self):
        base = "http://speed.test"
        result = measure_node_speed(self.proxy, [f"{base}/html", f"{base}/steady"],
                                    criteria=FAST_CRITERIA, rate_limit_mbps=0)
        self.assertEqual(result["target"], f"{base}/steady")
        self.assertEqual(result["failed_targets"][0]["status"], "invalid_response")

    def test_slow_target_is_final_without_target_shopping(self):
        # 已开始传输的慢目标即为定论，不换下一个目标凑高速
        base = "http://speed.test"
        result = measure_node_speed(self.proxy, [f"{base}/slow", f"{base}/fast"],
                                    criteria=FAST_CRITERIA, rate_limit_mbps=0)
        self.assertEqual(result["target"], f"{base}/slow")
        self.assertEqual(result["verdict"], "drop")
        self.assertNotIn("failed_targets", result)

    def test_rows_stage_marks_drop_and_qualified(self):
        options = {"rate_limit_mbps": 0, "criteria": FAST_CRITERIA}
        rows = [measure_row(self.proxy, options, targets=["http://speed.test/steady"]),
                measure_row(self.proxy, options, targets=["http://speed.test/slow"])]
        self.assertTrue(rows[0]["is_fast"])
        self.assertIsNone(rows[0]["speed_drop"])
        self.assertFalse(rows[1]["is_fast"])
        self.assertIn("低于淘汰线", rows[1]["speed_drop"])


class TestSteadyVerdict(unittest.TestCase):
    criteria = default_criteria()

    def first_verdict(self, rates):
        for n in range(1, len(rates) + 1):
            decided = steady_verdict(rates[:n], self.criteria)
            if decided:
                return n, decided[0]
        return None

    def test_real_slow_ramp_node_qualifies(self):
        # 用户实测可流畅播放 4K 的节点：新建连接 19 秒才爬到稳态，应判 Key/Fast 级
        self.assertEqual(self.first_verdict(US11_DIRECT), (19, "qualified"))

    def test_fast_node_decided_at_min_observe(self):
        self.assertEqual(self.first_verdict([5, 12, 15, 16, 16, 15, 16, 17, 16, 15]), (10, "qualified"))

    def test_burst_then_throttle_dropped(self):
        n, verdict = self.first_verdict([40] * 7 + [3] * 13)
        self.assertEqual(verdict, "drop")
        self.assertLess(n, 20)

    def test_gradual_throttle_is_not_accepted_early(self):
        # 用户节点 "美国_4" 实测曲线：40 -> 11 Mbps 逐秒下滑 (慢慢限速型)，不能在第 10 秒就判达标
        declining = [6.77, 34.014, 39.572, 40.434, 40.13, 32.232, 26.298, 21.669, 14.242, 11.27]
        self.assertIsNone(steady_verdict(declining, self.criteria))
        n, verdict = self.first_verdict(declining + [9.0] * 10)
        self.assertEqual(verdict, "keep")
        self.assertLessEqual(n, 20)

    def test_clearly_slow_node_dropped_early(self):
        self.assertEqual(self.first_verdict([2.0] * 20), (10, "drop"))

    def test_near_threshold_node_is_observed_to_the_end(self):
        # 贴近淘汰线 (5 Mbps，未低于其 75%)：不提前删除，观测到上限再定
        self.assertEqual(self.first_verdict([5.0] * 20), (20, "drop"))
        self.assertEqual(self.first_verdict([9.0] * 20), (20, "keep"))

    def test_isolated_spike_cannot_lift_steady_speed(self):
        stable, _ = steady_stats([10] * 10 + [10, 10, 10, 10, 10, 40])
        self.assertLess(stable, 12)
        self.assertEqual(steady_verdict([10] * 15 + [40], self.criteria), None)

    def test_single_dip_tolerated_sustained_dip_rejected(self):
        one_dip = [15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 15, 3, 15, 15, 15, 15]
        stable, floor = steady_stats(one_dip)
        self.assertGreaterEqual(floor, 6)
        two_dip = [15] * 10 + [15, 3, 3, 15, 15, 15]
        stable, floor = steady_stats(two_dip)
        self.assertLess(floor, 6)

    def test_qualified_requires_complete_status(self):
        good = {"status": "complete", "stable_mbps": 15.0, "floor_mbps": 9.0}
        self.assertTrue(speed_qualified(good))
        self.assertFalse(speed_qualified({**good, "status": "stalled"}))
        self.assertFalse(speed_qualified({**good, "floor_mbps": 4.0}))
        self.assertFalse(speed_qualified({**good, "stable_mbps": 10.0}))


class TestRetryNearThreshold(unittest.TestCase):
    def run_rows(self, outcomes):
        calls = iter(outcomes)
        with patch.object(speed_probe, "measure_node_speed", side_effect=lambda *a, **k: dict(next(calls))):
            return measure_row("http://p", {"rate_limit_mbps": 0, "criteria": default_criteria()})

    def test_near_miss_is_remeasured_and_best_kept(self):
        near = {"status": "complete", "verdict": "drop", "stable_mbps": 5.9, "floor_mbps": 5.3}
        good = {"status": "complete", "verdict": "qualified", "stable_mbps": 13.0, "floor_mbps": 8.0}
        row = self.run_rows([near, good])
        self.assertTrue(row["is_fast"])
        self.assertIsNone(row["speed_drop"])
        self.assertEqual([a["verdict"] for a in row["speed_result"]["attempts"]], ["drop", "qualified"])

    def test_clearly_slow_is_not_remeasured(self):
        slow = {"status": "complete", "verdict": "drop", "stable_mbps": 1.0, "floor_mbps": 0.5}
        row = self.run_rows([slow])
        self.assertNotIn("attempts", row["speed_result"])
        self.assertIsNotNone(row["speed_drop"])

    def test_qualified_is_not_remeasured(self):
        good = {"status": "complete", "verdict": "qualified", "stable_mbps": 20.0, "floor_mbps": 15.0}
        row = self.run_rows([good])
        self.assertNotIn("attempts", row["speed_result"])


class TestRunProfile(unittest.TestCase):
    def args(self, **overrides):
        values = {"profile": "auto", "rate_limit_mbps": None, "speed_concurrency": None, "min_speed_mbps": 12.0,
                  "speed_duration": 20.0, "drop_below_mbps": 6.0}
        values.update(overrides)
        return Namespace(**values)

    def test_auto_detects_github_actions(self):
        self.assertEqual(detect_profile({"GITHUB_ACTIONS": "true"}), "ci")
        self.assertEqual(detect_profile({"CI": "true"}), "ci")
        self.assertEqual(detect_profile({}), "local")

    def test_profile_fills_only_unset_values(self):
        args = self.args(speed_concurrency=3)
        name, _ = apply_profile(args, environ={"GITHUB_ACTIONS": "true"})
        self.assertEqual(name, "ci")
        self.assertEqual(args.rate_limit_mbps, PROFILES["ci"]["rate_limit_mbps"])
        self.assertEqual(args.speed_concurrency, 3)

        local = self.args(profile="local")
        apply_profile(local, environ={"GITHUB_ACTIONS": "true"})
        self.assertEqual(local.speed_concurrency, 1)

    def test_profile_caps_are_above_default_threshold(self):
        for name, settings in PROFILES.items():
            self.assertGreater(settings["rate_limit_mbps"], default_criteria()["min_stable_mbps"], name)
            self.assertGreater(settings["landing_rate_limit_mbps"], default_criteria()["min_stable_mbps"], name)

    def test_local_landing_lanes_do_not_exceed_direct_bandwidth(self):
        local = PROFILES["local"]
        self.assertLessEqual(local["landing_rate_limit_mbps"] * local["landing_concurrency"], local["rate_limit_mbps"])

    def test_profile_fills_landing_settings(self):
        args = self.args(profile="local", landing_rate_limit_mbps=None, landing_concurrency=None)
        apply_profile(args)
        self.assertEqual((args.landing_rate_limit_mbps, args.landing_concurrency), (20.0, 2))

    def test_landing_parallelism_follows_measured_capacity(self):
        self.assertEqual(landing_parallelism(54.5, 20.0, 2), 2)   # 上一轮实测 54.5 Mbps -> 2 路
        self.assertEqual(landing_parallelism(40.0, 20.0, 2), 1)   # 40 × 0.8 = 32，只容得下 1 路
        self.assertEqual(landing_parallelism(200.0, 20.0, 2), 2)  # 不超过上限
        self.assertEqual(landing_parallelism(None, 20.0, 2), 1)   # 容量未知 -> 串行
        self.assertEqual(landing_parallelism(0.0, 20.0, 2), 1)

    def test_invalid_speed_options_are_rejected(self):
        ok = dict(rate_limit_mbps=40.0, speed_concurrency=1)
        self.assertIsNone(validate_speed_options(self.args(**ok)))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "rate_limit_mbps": 10.0})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "rate_limit_mbps": 0})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "rate_limit_mbps": 500})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "speed_duration": 6.0})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "drop_below_mbps": 20.0})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "landing_rate_limit_mbps": 8.0})))
        self.assertIsNotNone(validate_speed_options(self.args(**{**ok, "landing_concurrency": 0})))
        self.assertIsNone(validate_speed_options(self.args(**{**ok, "landing_rate_limit_mbps": 20.0,
                                                              "landing_concurrency": 2})))


class TestKernelLookup(unittest.TestCase):
    def test_bundled_kernel_found_from_any_working_directory(self):
        bundled = os.path.join(mihomo_runner.SKILL_CORE_DIR, "mihomo.exe" if sys.platform == "win32" else "mihomo")
        if not os.path.isfile(bundled):
            self.skipTest("本平台未附带 mihomo 内核")
        environ = {k: v for k, v in os.environ.items() if k != "MIHOMO_BIN"}
        with tempfile.TemporaryDirectory() as cwd, patch.dict(os.environ, environ, clear=True), \
                patch.object(mihomo_runner.shutil, "which", return_value=None):
            previous = os.getcwd()
            os.chdir(cwd)
            try:
                self.assertEqual(mihomo_runner.find_mihomo_bin(), os.path.abspath(bundled))
            finally:
                os.chdir(previous)


class TestTrafficMonitor(unittest.TestCase):
    def monitor_with(self, per_second_mbps, start=100.0):
        monitor = TrafficMonitor()
        for i, mbps in enumerate(per_second_mbps):
            monitor.add_sample(start + i + 1, mbps * 125_000)
        return monitor

    def test_buckets_align_with_seconds(self):
        monitor = self.monitor_with([10, 20, 30])
        self.assertAlmostEqual(monitor.total_mbps(101, 102), 20.0)
        self.assertAlmostEqual(monitor.total_mbps(100.5, 101.5), 15.0)
        self.assertIsNone(monitor.total_mbps(200, 201))
        self.assertAlmostEqual(monitor.capacity_mbps(), 25.0)

    def measured(self, rates, start=100.0):
        return {"sample_mbps": rates, "started_monotonic": start}

    def test_saturated_link_with_heavy_background_is_contended(self):
        # 测速 5 Mbps + 服务检测 50 Mbps，链路容量约 58
        monitor = self.monitor_with([58] * 4 + [55] * 8)
        result = assess_contention(self.measured([5.0] * 12), monitor, capacity_floor=40)
        self.assertTrue(result["contended"])
        self.assertGreater(result["background_mbps"], 40)

    def test_slow_node_with_light_background_is_not_contended(self):
        monitor = self.monitor_with([58, 58] + [8] * 10)   # 此前观测到容量 58，本次测速期间总计仅 8
        result = assess_contention(self.measured([3.0] * 10, start=102.0), monitor, capacity_floor=40)
        self.assertFalse(result["contended"])

    def test_missing_traffic_falls_back_to_service_activity(self):
        busy = assess_contention(self.measured([3.0] * 10), TrafficMonitor(), 40, service_busy=lambda s, e: True)
        idle = assess_contention(self.measured([3.0] * 10), TrafficMonitor(), 40, service_busy=lambda s, e: False)
        self.assertEqual((busy["method"], busy["contended"]), ("activity", True))
        self.assertFalse(idle["contended"])


class TestDeferredSpeed(unittest.TestCase):
    OPTIONS = {"rate_limit_mbps": 40, "criteria": default_criteria()}

    def results(self, *measurements):
        calls = iter(measurements)
        return patch("engine.speed.measure_node_speed", side_effect=lambda *a, **k: dict(next(calls)))

    def test_contended_non_qualified_result_is_deferred_without_immediate_retry(self):
        keep = {"verdict": "keep", "status": "complete", "stable_mbps": 11.0, "floor_mbps": 7.0}
        with self.results(keep) as fake:
            measured, deferred = measure_with_retry("http://p", self.OPTIONS, assess=lambda m: {"contended": True})
        self.assertTrue(deferred)
        self.assertEqual(fake.call_count, 1)
        self.assertTrue(measured["contention"]["contended"])

    def test_contended_but_qualified_result_is_accepted(self):
        good = {"verdict": "qualified", "status": "complete", "stable_mbps": 20.0, "floor_mbps": 15.0}
        with self.results(good):
            measured, deferred = measure_with_retry("http://p", self.OPTIONS, assess=lambda m: {"contended": True})
        self.assertFalse(deferred)
        self.assertEqual(measured["verdict"], "qualified")

    def test_clean_near_threshold_result_still_retries_once(self):
        near = {"verdict": "keep", "status": "complete", "stable_mbps": 11.0, "floor_mbps": 7.0}
        good = {"verdict": "qualified", "status": "complete", "stable_mbps": 14.0, "floor_mbps": 9.0}
        with self.results(near, good) as fake:
            measured, deferred = measure_with_retry("http://p", self.OPTIONS, assess=lambda m: {"contended": False})
        self.assertFalse(deferred)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(measured["verdict"], "qualified")




class TestTargetRateLimit(unittest.TestCase):
    def test_rate_limited_targets_keep_node_without_dropping(self):
        def fake(url, proxy_url, **options):
            status = 429 if "dl.google" in url else None
            return {"status": "invalid_response" if status else "transfer_error", "error": "x", "bytes_received": 0,
                    "http_status": status, "verdict": "drop", "stable_mbps": None}
        with patch("engine.speed.measure_download_sustained", side_effect=fake):
            measured = speed_probe.measure_node_speed("http://127.0.0.1:1")
        self.assertEqual((measured["status"], measured["verdict"]), ("target_rate_limited", "keep"))
        self.assertIsNone(speed_probe.speed_drop_reason(measured))
        self.assertFalse(speed_probe.speed_qualified(measured))


if __name__ == "__main__":
    unittest.main()
