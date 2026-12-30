# -*- coding: utf-8 -*-
"""engine.youtube 单元测试：结构化 playabilityStatus 分类、流式早停解析、动态发现、UA 生成、多样本预检。"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine import youtube as ymod


def _make_watch_html(player_response, prefix_bytes=128 * 1024, suffix_bytes=64 * 1024):
    pad_head = "<!--" + ("x" * prefix_bytes) + "-->"
    pad_tail = "<!--" + ("y" * suffix_bytes) + "-->"
    return f"<html><body>{pad_head}<script>var ytInitialPlayerResponse = {json.dumps(player_response)};</script>{pad_tail}</body></html>"


class TestPlayerResponseClassifier(unittest.TestCase):
    def test_ok_with_adaptive_or_sabr_passes(self):
        pr = {
            "playabilityStatus": {"status": "OK"},
            "streamingData": {"adaptiveFormats": [{"itag": 18}], "serverAbrStreamingUrl": "https://sabr.example"},
        }
        res = ymod.classify_player_response(pr)
        self.assertEqual(res["status"], "passed")
        self.assertTrue(res["playable"])
        self.assertTrue(res["has_sabr"])
        self.assertEqual(res["format_count"], 1)

    def test_ok_without_streams_fails(self):
        res = ymod.classify_player_response({"playabilityStatus": {"status": "OK"}, "streamingData": {}})
        self.assertEqual(res["status"], "no_streams")
        self.assertFalse(res["playable"])

    def test_login_required_language_independent(self):
        # 无论英文、中文、日文或无 reason，LOGIN_REQUIRED 一律不可免登播放
        for reason, expected in (
            ("Sign in to confirm you’re not a bot", "bot_required"),
            ("登录以确认你不是自动程序", "bot_required"),
            ("Sign in to confirm your age", "sign_in_required"),
            ("", "sign_in_required"),
            ("ログインしてボットでないことを確認してください", "sign_in_required"),
        ):
            with self.subTest(reason=reason):
                pr = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": reason}}
                res = ymod.classify_player_response(pr)
                self.assertFalse(res["playable"])
                self.assertEqual(res["status"], expected)
                self.assertEqual(res["playability_status"], "LOGIN_REQUIRED")

    def test_other_non_playable_statuses(self):
        for status, expected in (
            ("UNPLAYABLE", "unplayable"),
            ("ERROR", "unplayable"),
            ("AGE_CHECK_REQUIRED", "sign_in_required"),
            ("LIVE_STREAM_OFFLINE", "unplayable"),
        ):
            res = ymod.classify_player_response({"playabilityStatus": {"status": status, "reason": "r"}})
            self.assertEqual(res["status"], expected)
            self.assertFalse(res["playable"])

    def test_http_redirects_and_missing_payload(self):
        self.assertEqual(ymod.classify_player_response(None, http_status=429)["status"], "rate_limited")
        self.assertEqual(
            ymod.classify_player_response(None, http_status=200, final_url="https://www.google.com/sorry/index")["status"],
            "rate_limited",
        )
        self.assertEqual(
            ymod.classify_player_response(None, http_status=200, final_url="https://accounts.google.com/ServiceLogin")["status"],
            "sign_in_required",
        )
        self.assertEqual(
            ymod.classify_player_response(None, http_status=200, final_url="https://consent.youtube.com/m")["status"],
            "consent_required",
        )
        self.assertEqual(ymod.classify_player_response(None, http_status=200)["status"], "unknown")
        self.assertEqual(ymod.classify_player_response(None, http_status=403)["status"], "blocked")


class TestJsonExtractionAndStreaming(unittest.TestCase):
    def test_extract_handles_nested_braces_and_semicolons(self):
        pr = {
            "playabilityStatus": {"status": "OK", "reason": "a;b}c"},
            "streamingData": {"formats": [{"url": "https://v.example?x=1;y=2"}]},
        }
        html = _make_watch_html(pr, prefix_bytes=1024, suffix_bytes=256)
        self.assertEqual(ymod.extract_json_after_marker(html), pr)

    def test_stream_parser_reads_beyond_16kb_and_stops_early(self):
        pr = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}
        html = _make_watch_html(pr, prefix_bytes=900 * 1024, suffix_bytes=500 * 1024).encode("utf-8")
        consumed = 0

        def chunks():
            nonlocal consumed
            step = 32 * 1024
            for i in range(0, len(html), step):
                part = html[i:i + step]
                consumed += len(part)
                yield part

        parsed = ymod._read_player_response_stream(chunks(), max_bytes=2 * 1024 * 1024)
        self.assertEqual(parsed, pr)
        self.assertGreater(consumed, 850 * 1024)
        self.assertLess(consumed, len(html))  # 证明已提前早停，未下载剩余尾部


class TestDynamicDiscoveryAndUA(unittest.TestCase):
    def test_parse_rss_skips_shorts(self):
        xml = """
        <feed>
          <entry><yt:videoId>AAAAAAAAAAA</yt:videoId><link href="https://www.youtube.com/shorts/AAAAAAAAAAA"/></entry>
          <entry><yt:videoId>BBBBBBBBBBB</yt:videoId><link href="https://www.youtube.com/watch?v=BBBBBBBBBBB"/></entry>
          <entry><yt:videoId>CCCCCCCCCCC</yt:videoId><link href="https://www.youtube.com/watch?v=CCCCCCCCCCC"/></entry>
        </feed>
        """
        self.assertEqual(ymod.parse_rss_video_ids(xml), ["BBBBBBBBBBB", "CCCCCCCCCCC"])

    def test_parse_search_filters_live_and_shorts(self):
        data = {
            "contents": [
                {"videoRenderer": {"videoId": "LIVE1234567"}},  # 无时长 = 直播
                {"videoRenderer": {"videoId": "SHORT123456", "lengthText": {"simpleText": "0:08"}}},
                {"videoRenderer": {"videoId": "GOOD1234567", "lengthText": {"simpleText": "3:45"}}},
                {"videoRenderer": {"videoId": "GOOD7654321", "lengthText": {"simpleText": "10:12"}}},
            ]
        }
        html = f"<script>var ytInitialData = {json.dumps(data)};</script>"
        self.assertEqual(ymod.parse_search_video_ids(html), ["GOOD1234567", "GOOD7654321"])

    def test_build_browser_ua_follows_chromium_version(self):
        self.assertIn("Chrome/145.0.0.0", ymod.build_browser_ua("145.0.7123.45"))
        self.assertNotIn("Headless", ymod.build_browser_ua("145.0.7123.45"))

    def test_env_override_videos(self):
        with patch.dict(os.environ, {"YOUTUBE_PROBE_VIDEOS": "VID00000001,VID00000002,bad"}):
            self.assertEqual(ymod.resolve_probe_videos(count=3, discover=False), ["VID00000001", "VID00000002"])


class TestHttpProbeEndToEnd(unittest.TestCase):
    def _serve(self, mapping):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                vid = self.path.split("v=")[-1].split("&")[0]
                pr = mapping.get(vid)
                body = _make_watch_html(pr, prefix_bytes=40 * 1024, suffix_bytes=10 * 1024).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}/watch?v={{video_id}}"

    def test_flaky_second_video_bot_wall_fails_strict_probe(self):
        ok_pr = {"playabilityStatus": {"status": "OK"}, "streamingData": {"adaptiveFormats": [{"itag": 18}]}}
        bot_pr = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}
        srv, tpl = self._serve({"VID00000001": ok_pr, "VID00000002": bot_pr})
        try:
            cfg = ymod.YouTubeProbeConfig(watch_url_template=tpl, http_required_passes=2)
            with patch.object(ymod, "is_curl_cffi_available", return_value=False):
                res = ymod.probe_youtube_anonymous(None, videos=["VID00000001", "VID00000002"], config=cfg, discover=False)
            self.assertEqual(res["status"], "bot_required")
            self.assertEqual(res["passed_count"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_two_ok_videos_pass(self):
        ok_pr = {"playabilityStatus": {"status": "OK"}, "streamingData": {"adaptiveFormats": [{"itag": 18}]}}
        srv, tpl = self._serve({"VID00000001": ok_pr, "VID00000002": ok_pr})
        try:
            cfg = ymod.YouTubeProbeConfig(watch_url_template=tpl, http_required_passes=2)
            with patch.object(ymod, "is_curl_cffi_available", return_value=False):
                res = ymod.probe_youtube_anonymous(None, videos=["VID00000001", "VID00000002"], config=cfg, discover=False)
            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["passed_count"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
