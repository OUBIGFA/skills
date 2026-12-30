# -*- coding: utf-8 -*-
"""服务探针：AI 六平台、流媒体判据、WAF 五站与 Sentinel 难度分级、免盾汇总。"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from core.tls_fingerprint import StreamingResponse
from engine.services import (HF_LFS_MAGIC_ZIP, classify_disney, classify_huggingface_api,
                             classify_huggingface_binary_download, classify_huggingface_git_download,
                             classify_huggingface_lfs_head, classify_huggingface_web,
                             classify_huggingface_xet_reconstruction, classify_huggingface_xet_token,
                             classify_netflix, classify_sentinel, evaluate_waf_shield, parse_hf_link_header,
                             probe_all_ai, probe_cf_strict_trace, probe_claude, probe_gemini, probe_google_youtube,
                             probe_groq, probe_grok, probe_huggingface, probe_openai, probe_openai_sentinel,
                             probe_reddit_fastly, shield_passed, shield_summary)


class TestAIProbe(unittest.TestCase):

    def test_gemini_detection(self):
        # 1. 正常解锁 (透传 reason)
        res = probe_gemini({"gemini_available": True, "gemini_reason": "supported_region_page_ok", "is_sent_to_china": False})
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["reason"], "supported_region_page_ok")

        # 2. 地区不支持
        res_unsupp = probe_gemini({"gemini_available": False, "gemini_reason": "unsupported_region", "is_sent_to_china": False})
        self.assertEqual(res_unsupp["status"], "blocked")
        self.assertEqual(res_unsupp["reason"], "unsupported_region")

        # 3. 送中标记剥离
        res_cn = probe_gemini({"gemini_available": True, "is_sent_to_china": True})
        self.assertEqual(res_cn["status"], "blocked")
        self.assertEqual(res_cn["reason"], "google_region_cn")

    @patch("engine.services.requests.Session")
    def test_groq_passed(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        # console 200, chat 200, api 401
        r_console = MagicMock(status_code=200, text="<html>GroqCloud</html>", headers={})
        r_chat = MagicMock(status_code=200, text="<html>GroqChat</html>", headers={})
        r_api = MagicMock(status_code=401, text='{"error":{"message":"Invalid API Key"}}', headers={})
        session.get.side_effect = [r_console, r_chat, r_api]

        res = probe_groq(None)
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["reason"], "expected_response")

    @patch("engine.services.requests.Session")
    def test_groq_blocked_access_denied(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        # console 403 Access denied
        r_console = MagicMock(status_code=403, text='{"error":{"message":"Access denied. Please check your network settings."}}', headers={})
        session.get.return_value = r_console

        res = probe_groq(None)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "access_denied_403")

    @patch("engine.services.requests.Session")
    def test_groq_blocked_cf_challenge(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        r_console = MagicMock(status_code=403, text="<html>Just a moment...</html>", headers={"cf-mitigated": "challenge"})
        session.get.return_value = r_console

        res = probe_groq(None)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "cloudflare_challenge")

    @patch("engine.services.requests.Session")
    def test_groq_timeout(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.get.side_effect = requests.exceptions.ConnectTimeout("Connection timed out")

        res = probe_groq(None)
        self.assertEqual(res["status"], "blocked")
        self.assertIn("timeout", res["reason"])

    @patch("engine.services.requests.Session")
    def test_huggingface_blocked_cf(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        r_web = MagicMock(status_code=403, text="<html>Attention Required! Cloudflare</html>", headers={"cf-mitigated": "challenge"})
        session.get.return_value = r_web

        res = probe_huggingface(None)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "web_http_403")
        self.assertFalse(res["download_verified"])

    @patch("engine.services.requests.Session")
    def test_huggingface_connection_error(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.get.side_effect = requests.exceptions.ConnectionError("Connection reset by peer")

        res = probe_huggingface(None)
        self.assertEqual(res["status"], "blocked")
        self.assertIn("connection_error", res["reason"])
        self.assertFalse(res["download_verified"])

    @patch("engine.services.requests.Session")
    def test_grok_passed(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        r_web = MagicMock(status_code=200, text="<html><link href='https://cdn.grok.com' /></html>", headers={})
        r_api = MagicMock(status_code=401, text='{"error":"No credentials presented."}', headers={})
        session.get.side_effect = [r_web, r_api]

        res = probe_grok(None)
        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["reason"], "expected_response")

    @patch("engine.services.requests.Session")
    def test_grok_blocked_region(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session

        r_web = MagicMock(status_code=200, text="<html>Not available in your country</html>", headers={})
        session.get.return_value = r_web

        res = probe_grok(None)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["reason"], "region_unsupported")

    @patch("engine.services.requests.Session")
    def test_grok_timeout(self, mock_session_cls):
        session = MagicMock()
        mock_session_cls.return_value = session
        session.get.side_effect = requests.exceptions.ReadTimeout("Read timed out")

        res = probe_grok(None)
        self.assertEqual(res["status"], "blocked")
        self.assertIn("timeout", res["reason"])

    @patch("engine.services.probe_grok")
    @patch("engine.services.probe_huggingface")
    @patch("engine.services.probe_groq")
    @patch("engine.services.probe_claude")
    @patch("engine.services.probe_openai")
    def test_probe_all_ai_all_passed(self, m_openai, m_claude, m_groq, m_hf, m_grok):
        m_openai.return_value = {"status": "passed", "reason": "ok"}
        m_claude.return_value = {"status": "passed", "reason": "ok"}
        m_groq.return_value = {"status": "passed", "reason": "ok"}
        m_hf.return_value = {"status": "passed", "reason": "ok"}
        m_grok.return_value = {"status": "passed", "reason": "ok"}

        geo_info = {"gemini_available": True, "is_sent_to_china": False}
        res = probe_all_ai(None, google_region_info=geo_info)

        self.assertTrue(res["ai_supported"])
        self.assertEqual(res["summary"]["score"], "5/5")
        self.assertEqual(res["summary"]["passed"], 5)
        self.assertEqual(len(res["summary"]["failed_services"]), 0)
        self.assertEqual(res["summary"]["all_passed"], 6)

    @patch("engine.services.probe_grok")
    @patch("engine.services.probe_huggingface")
    @patch("engine.services.probe_groq")
    @patch("engine.services.probe_claude")
    @patch("engine.services.probe_openai")
    def test_probe_all_ai_groq_failed_still_passes_ai(self, m_openai, m_claude, m_groq, m_hf, m_grok):
        # 核心5平台全部通过，Groq 未通过：按照新规则，依然判定为 AI 全解锁 (ai_supported=True, score 5/5)
        m_openai.return_value = {"status": "passed", "reason": "ok"}
        m_claude.return_value = {"status": "passed", "reason": "ok"}
        m_groq.return_value = {"status": "blocked", "reason": "access_denied_403"}
        m_hf.return_value = {"status": "passed", "reason": "ok"}
        m_grok.return_value = {"status": "passed", "reason": "ok"}

        geo_info = {"gemini_available": True, "is_sent_to_china": False}
        res = probe_all_ai(None, google_region_info=geo_info)

        self.assertTrue(res["ai_supported"])
        self.assertTrue(res["summary"]["ai_core_passed"])
        self.assertFalse(res["summary"]["groq_passed"])
        self.assertEqual(res["summary"]["score"], "5/5")
        self.assertEqual(res["summary"]["all_passed"], 5)
        self.assertEqual(res["summary"]["all_total"], 6)

    @patch("engine.services.probe_grok")
    @patch("engine.services.probe_huggingface")
    @patch("engine.services.probe_groq")
    @patch("engine.services.probe_claude")
    @patch("engine.services.probe_openai")
    def test_probe_all_ai_core_failed_disqualifies(self, m_openai, m_claude, m_groq, m_hf, m_grok):
        # 核心5平台之一（如 Grok）失败：ai_supported 必须为 False
        m_openai.return_value = {"status": "passed", "reason": "ok"}
        m_claude.return_value = {"status": "passed", "reason": "ok"}
        m_groq.return_value = {"status": "passed", "reason": "ok"}
        m_hf.return_value = {"status": "passed", "reason": "ok"}
        m_grok.return_value = {"status": "blocked", "reason": "timeout"}

        geo_info = {"gemini_available": True, "is_sent_to_china": False}
        res = probe_all_ai(None, google_region_info=geo_info)

        self.assertFalse(res["ai_supported"])
        self.assertFalse(res["summary"]["ai_core_passed"])

class TestWAFShieldProbe(unittest.TestCase):
    @patch("engine.services.request_streaming")
    def test_openai_sentinel_full_power(self, mock_stream):
        mock_stream.return_value = StreamingResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body_bytes=b'{"proofofwork": {"difficulty": "0fffff"}}',
            engine="curl_cffi:chrome131"
        )
        res = probe_openai_sentinel()
        self.assertEqual(res["level"], "PASS")
        self.assertEqual(res["score"], 20)
        self.assertFalse(res["degraded"])

    @patch("engine.services.request_streaming")
    def test_openai_sentinel_degraded_heavy(self, mock_stream):
        mock_stream.return_value = StreamingResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body_bytes=b'{"proofofwork": {"difficulty": "000005"}}',
            engine="curl_cffi:chrome131"
        )
        res = probe_openai_sentinel()
        self.assertEqual(res["level"], "DEGRADED_HEAVY")
        self.assertEqual(res["score"], 6)
        self.assertTrue(res["degraded"])

    @patch("engine.services.request_streaming")
    def test_openai_sentinel_cf_mitigated(self, mock_stream):
        mock_stream.return_value = StreamingResponse(
            status_code=403,
            headers={"cf-mitigated": "challenge"},
            body_bytes=b"",
            engine="curl_cffi:chrome131",
            short_circuited=True
        )
        res = probe_openai_sentinel()
        self.assertEqual(res["level"], "BLOCKED")
        self.assertEqual(res["score"], 0)
        self.assertTrue(res["degraded"])

    @patch("engine.youtube.probe_youtube_anonymous")
    @patch("engine.services.request_streaming")
    def test_google_youtube_levels(self, mock_stream, mock_yt):
        # 模拟 Google 200，YouTube 结构化预检 passed
        mock_stream.return_value = StreamingResponse(200, {}, b"Google Search IP", "curl_cffi")
        mock_yt.return_value = {"status": "passed", "reason": "all_player_responses_ok", "playability_status": "OK"}
        res = probe_google_youtube()
        self.assertEqual(res["level"], "PASS")
        self.assertEqual(res["score"], 20)
        self.assertEqual(res["youtube_playability_status"], "OK")

        # YouTube 结构化预检命中 LOGIN_REQUIRED 时必须降为 SOFT_WALL (不能再因 16KB 截断误给 20 分)
        mock_yt.return_value = {
            "status": "bot_required", "reason": "Sign in to confirm you're not a bot",
            "playability_status": "LOGIN_REQUIRED",
        }
        res_bot = probe_google_youtube()
        self.assertEqual(res_bot["level"], "SOFT_WALL")
        self.assertEqual(res_bot["score"], 6)
        self.assertTrue(res_bot["youtube_bot_wall"])

    @patch("engine.services.request_streaming")
    def test_reddit_fastly_blocked(self, mock_stream):
        mock_stream.return_value = StreamingResponse(
            403, {}, b"Blocked by network security", "curl_cffi"
        )
        res = probe_reddit_fastly()
        self.assertEqual(res["level"], "BLOCKED")
        self.assertEqual(res["score"], 0)
        self.assertTrue(res["network_blocked"])

    @patch("engine.services.request_streaming")
    def test_cf_strict_trace_warp_wrapped(self, mock_stream):
        # 模拟 trace 返回 warp=on，且严格站通过
        mock_stream.side_effect = [
            StreamingResponse(200, {}, b"warp=on\nloc=US\n", "curl_cffi"),
            StreamingResponse(200, {}, b"Cloudflare Page Normal", "curl_cffi")
        ]
        res = probe_cf_strict_trace()
        self.assertEqual(res["level"], "DEGRADED")
        self.assertEqual(res["score"], 12)
        self.assertTrue(res.get("is_warp_wrapped"))

    @patch("engine.services.probe_cf_strict_trace")
    @patch("engine.services.probe_tiktok_social")
    @patch("engine.services.probe_reddit_fastly")
    @patch("engine.services.probe_google_youtube")
    @patch("engine.services.probe_openai_sentinel")
    def test_evaluate_waf_shield_aggregation(self, p_ai, p_gy, p_red, p_tik, p_cf):
        p_ai.return_value = {"level": "PASS", "score": 20, "degraded": False}
        p_gy.return_value = {"level": "PASS", "score": 20}
        p_red.return_value = {"level": "PASS", "score": 20}
        p_tik.return_value = {"level": "PASS", "score": 20}
        p_cf.return_value = {"level": "PASS", "score": 20, "warp": "off"}

        res = evaluate_waf_shield()
        self.assertEqual(res["waf_shield_score"], 100)
        self.assertEqual(res["waf_grade"], "S")
        self.assertEqual(res["pass_count"], 5)
        self.assertTrue(res["sparkle_badge"])
        self.assertTrue(res["ai_full_power"])
        self.assertFalse(res["is_warp_wrapped"])
        self.assertFalse(res["any_cf_mitigated"])

    @patch("engine.services.probe_cf_strict_trace")
    @patch("engine.services.probe_tiktok_social")
    @patch("engine.services.probe_reddit_fastly")
    @patch("engine.services.probe_google_youtube")
    @patch("engine.services.probe_openai_sentinel")
    def test_evaluate_waf_shield_sparkle_granted_despite_cf_mitigated(self, p_ai, p_gy, p_red, p_tik, p_cf):
        # 模拟 4 站满分 (80分)，第 5 站虽然有 cf_mitigated 触发且有部分得分 (如总分达到 86 分且 4 站 PASS)
        p_ai.return_value = {"level": "PASS", "score": 25, "degraded": False}
        p_gy.return_value = {"level": "PASS", "score": 20}
        p_red.return_value = {"level": "PASS", "score": 20}
        p_tik.return_value = {"level": "PASS", "score": 20}
        p_cf.return_value = {"level": "BLOCKED", "score": 5, "cf_mitigated": True, "warp": "off"}

        res = evaluate_waf_shield()
        self.assertEqual(res["waf_shield_score"], 90)
        self.assertEqual(res["pass_count"], 4)
        self.assertTrue(res["any_cf_mitigated"])
        # ✨️ 条件移除了无 cf-mitigated 的限制，因此仍然获得 sparkle_badge
        self.assertTrue(res["sparkle_badge"])


class TestMediaAndSentinel(unittest.TestCase):
    def test_netflix_redirect_then_200_passes(self):
        res = classify_netflix([(200, "https://www.netflix.com/jp-en/title/81280792", "<html>LEGO</html>")])
        self.assertEqual(res["status"], "passed")

    def test_netflix_oh_no_both_originals_only(self):
        page = "<h1>Oh no! This title is not available</h1>"
        res = classify_netflix([(200, "https://www.netflix.com/title/81280792", page),
                                (200, "https://www.netflix.com/title/70143836", page)])
        self.assertEqual(res["status"], "originals_only")

    def test_netflix_second_title_enough(self):
        res = classify_netflix([(200, "https://www.netflix.com/title/81280792", "Oh no!"),
                                (200, "https://www.netflix.com/us/title/70143836", "Breaking Bad")])
        self.assertEqual(res["status"], "passed")

    def test_netflix_403_blocked_and_login_redirect_fails(self):
        self.assertEqual(classify_netflix([(403, "u", ""), (403, "u", "")])["status"], "blocked")
        self.assertEqual(classify_netflix([(200, "https://www.netflix.com/login", "")])["status"], "failed")

    def test_disney_redirects(self):
        self.assertEqual(classify_disney(200, "https://www.disneyplus.com/", "x")["status"], "passed")
        self.assertEqual(classify_disney(200, "https://www.disneyplus.com/unavailable", "")["status"], "blocked")
        self.assertEqual(classify_disney(200, "https://preview.disneyplus.com/", "")["status"], "blocked")
        self.assertEqual(classify_disney(403, "https://www.disneyplus.com/", "")["status"], "blocked")

    def test_gemini_requires_marker(self):
        self.assertEqual(probe_gemini({"gemini_available": None, "country_code": "HK"})["status"], "unknown")
        self.assertEqual(probe_gemini(None)["status"], "unknown")

    def test_sentinel_levels(self):
        # 0x07a120 = 500000 >= 0x0ffff → 满血；0x0000ff = 255 → 轻度受限
        self.assertEqual(classify_sentinel(200, False, '{"proofofwork":{"required":true,"difficulty":"07a120"}}')["level"],
                         "PASS")
        self.assertEqual(classify_sentinel(200, False, '{"proofofwork":{"required":true,"difficulty":"0000ff"}}')["level"],
                         "DEGRADED_LIGHT")
        self.assertEqual(classify_sentinel(200, False, '{"persona":"chatgpt-noauth"}')["level"], "PASS")
        self.assertEqual(classify_sentinel(200, False, '{"truncated')["level"], "UNKNOWN")
        self.assertEqual(classify_sentinel(401, False, '{"detail":"Unauthorized"}')["level"], "BLOCKED")

    def test_sentinel_parses_difficulty_beyond_16kb(self):
        payload = json.dumps({"token": "x" * 90000, "proofofwork": {"required": True, "difficulty": "07a120"}}).encode()
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen["device"] = self.headers.get("oai-device-id")
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            res = probe_openai_sentinel(None, timeout=5, url=f"http://127.0.0.1:{server.server_address[1]}/s")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual((res["level"], res["pow_difficulty"]), ("PASS", "07a120"))
        self.assertTrue(seen["device"])

    @patch("engine.services.request_streaming", side_effect=OSError("down"))
    def test_trace_failure_leaves_warp_unknown(self, _):
        self.assertIsNone(probe_cf_strict_trace()["warp"])

    def test_shield_summary(self):
        res = {"waf_evaluation": {"waf_shield_score": 90, "pass_count": 4, "is_warp_wrapped": False,
                                  "probes": {"openai_sentinel": {"level": "PASS"}}},
               "waf_shield_score": 90, "cloudflare": {"status": "passed", "method": "browser"},
               "claude": {"status": "passed", "method": "browser"}}
        s = shield_summary(res)
        self.assertEqual((s["passed"], s["waf_score"], s["pass_count"], s["sentinel_level"], s["warp"]),
                         (True, 90, 4, "PASS", False))



class TestRedditProbe(unittest.TestCase):
    def test_classify_reddit(self):
        from engine.services import classify_reddit
        self.assertEqual(classify_reddit(200, "<html>reddit</html>")["level"], "PASS")
        self.assertEqual(classify_reddit(403, "")["level"], "BLOCKED")
        self.assertEqual(classify_reddit(200, "You've been blocked by network security.")["level"], "BLOCKED")
        self.assertEqual(classify_reddit(302, "", "https://www.reddit.com/login/")["level"], "SOFT_WALL")


class TestHuggingFaceProbe(unittest.TestCase):
    VALID_XET_HASH = "a" * 64

    def test_parse_link_header(self):
        header = (
            '</api/models/repo/xet-read-token/abc>; rel="xet-auth", '
            '<https://cas-server.xethub.hf.co/v1/reconstructions/123>; rel=xet-reconstruction-info'
        )
        links = parse_hf_link_header(header, base_url="https://huggingface.co/repo/resolve/main/model.bin")
        self.assertEqual(links["xet-auth"], "https://huggingface.co/api/models/repo/xet-read-token/abc")
        self.assertEqual(links["xet-reconstruction-info"], "https://cas-server.xethub.hf.co/v1/reconstructions/123")

    def test_classifiers(self):
        self.assertEqual(classify_huggingface_web(200, {}, "<html>Hugging Face</html>")["status"], "passed")
        self.assertEqual(classify_huggingface_web(429, {}, "too many")["status"], "blocked")
        self.assertEqual(classify_huggingface_web(200, {}, "Making sure you're not a bot - Anubis")["status"], "blocked")

        self.assertEqual(classify_huggingface_api(200, {}, '[{"id":"gpt2"}]')["status"], "passed")
        self.assertEqual(classify_huggingface_api(200, {}, "[]")["status"], "failed")

        self.assertEqual(classify_huggingface_git_download(
            200, {"Content-Type": "application/json"}, '{"model_type":"gpt2"}'
        )["status"], "passed")
        self.assertEqual(classify_huggingface_git_download(
            200, {"Content-Type": "text/html"}, "<html>blocked</html>"
        )["status"], "blocked")

        head = classify_huggingface_lfs_head(
            302,
            {
                "Location": "/cdn/bin",
                "X-Repo-Commit": "deadbeef",
                "X-Linked-Size": "8192",
                "X-Xet-Hash": self.VALID_XET_HASH,
                "Link": '</auth>; rel="xet-auth"',
            },
            request_url="https://hf.local/repo/resolve/main/pytorch_model.bin",
        )
        self.assertEqual(head["status"], "passed")
        self.assertEqual(head["download_url"], "https://hf.local/cdn/bin")
        self.assertEqual(head["linked_size"], 8192)
        self.assertEqual(head["xet_hash"], self.VALID_XET_HASH)
        self.assertEqual(head["xet_auth_url"], "https://hf.local/auth")
        self.assertEqual(classify_huggingface_lfs_head(302, {})["status"], "failed")

        ok_bin = classify_huggingface_binary_download(
            206,
            {"Content-Type": "application/octet-stream", "Content-Range": "bytes 0-4095/8192"},
            HF_LFS_MAGIC_ZIP + b"\x00" * 4092,
            stage="lfs",
            range_start=0,
            expected_size=8192,
            expected_magic=HF_LFS_MAGIC_ZIP,
            url="https://us.aws.cdn.hf.co/bin",
        )
        self.assertEqual(ok_bin["status"], "passed")
        self.assertEqual(ok_bin["host"], "us.aws.cdn.hf.co")

        self.assertEqual(classify_huggingface_binary_download(
            200, {"Content-Type": "text/html"}, b"<!doctype html><html>blocked</html>"
        )["status"], "blocked")
        self.assertEqual(classify_huggingface_binary_download(
            206, {"Content-Range": "bytes 0-100/999"}, HF_LFS_MAGIC_ZIP + b"\x00" * 2048,
            expected_size=8192, expected_magic=HF_LFS_MAGIC_ZIP,
        )["reason"], "lfs_content_range_mismatch")
        self.assertEqual(classify_huggingface_binary_download(
            206, {}, b"NOTZIP" + b"\x00" * 2048, expected_magic=HF_LFS_MAGIC_ZIP,
        )["reason"], "lfs_magic_mismatch")
        self.assertEqual(classify_huggingface_binary_download(206, {}, b"PK\x03\x04short")["reason"], "lfs_short_body_9")

        self.assertEqual(classify_huggingface_xet_token(
            200, {}, '{"casUrl":"https://cas.local","accessToken":"tok"}'
        )["status"], "passed")
        self.assertEqual(classify_huggingface_xet_token(200, {}, '{"casUrl":""}')["status"], "failed")

        recon = classify_huggingface_xet_reconstruction(
            200, {},
            json.dumps({"terms": [{"hash": "x"}], "fetch_info": {"x": [{"url": "https://cdn.local/xorb", "url_range": {"start": 100, "end": 2000}}]}})
        )
        self.assertEqual((recon["status"], recon["range_start"], recon["range_end"]), ("passed", 100, 2000))
        self.assertEqual(classify_huggingface_xet_reconstruction(200, {}, '{"terms":[]}')["status"], "failed")

    def _run_with_mock_hub(self, scenario):
        seen = {"xorb_auth": None, "xorb_range": None, "recon_auth": None}
        xet_hash = self.VALID_XET_HASH

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                if self.path.endswith("/pytorch_model.bin"):
                    self.send_response(302)
                    self.send_header("Location", f"{base_url}/cdn/pytorch_model.bin")
                    self.send_header("X-Repo-Commit", "commit123")
                    self.send_header("X-Linked-Size", "8192")
                    if scenario.get("with_xet", True):
                        self.send_header("X-Xet-Hash", xet_hash)
                        self.send_header(
                            "Link",
                            f'<{base_url}/api/models/hf-internal-testing/tiny-random-gpt2/xet-read-token/commit123>; rel="xet-auth", '
                            f'<{base_url}/v1/reconstructions/{xet_hash}>; rel="xet-reconstruction-info"',
                        )
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self):
                if self.path == "/":
                    body = b"<html><title>Hugging Face</title></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/models?limit=1":
                    body = b'[{"id":"hf-internal-testing/tiny-random-gpt2"}]'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.endswith("/resolve/main/config.json"):
                    if scenario.get("git_status") == 403:
                        self.send_response(403)
                        self.end_headers()
                        return
                    self.send_response(307)
                    self.send_header("Location", "/api/resolve-cache/config.json")
                    self.end_headers()
                elif self.path == "/api/resolve-cache/config.json":
                    body = b'{"model_type":"gpt2","vocab_size":50257,"activation_function":"gelu_new"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/cdn/pytorch_model.bin":
                    if scenario.get("lfs_status") == 403:
                        self.send_response(403)
                        self.end_headers()
                        return
                    if scenario.get("lfs_html"):
                        body = b"<!doctype html><html>Access Denied</html>"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    body = HF_LFS_MAGIC_ZIP + b"\x00" * 4092
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Range", "bytes 0-4095/8192")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.endswith("/xet-read-token/commit123"):
                    body = json.dumps({"casUrl": base_url, "accessToken": "tok-123"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == f"/v1/reconstructions/{xet_hash}":
                    seen["recon_auth"] = self.headers.get("Authorization")
                    if scenario.get("xet_recon_status") == 403:
                        self.send_response(403)
                        self.end_headers()
                        return
                    body = json.dumps({
                        "terms": [{"hash": "b" * 64, "unpacked_length": 4096}],
                        "fetch_info": {"b" * 64: [{"url": f"{base_url}/xorbs/chunk1", "url_range": {"start": 100, "end": 2047}}]},
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/xorbs/chunk1":
                    seen["xorb_auth"] = self.headers.get("Authorization")
                    seen["xorb_range"] = self.headers.get("Range")
                    if scenario.get("xorb_status") == 403:
                        self.send_response(403)
                        self.end_headers()
                        return
                    body = b"\x01" * 1024
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Range", "bytes 100-1123/4096")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            res = probe_huggingface(None, timeout=(2.0, 4.0), endpoint=base_url)
        finally:
            server.shutdown()
            server.server_close()
        return res, seen

    def test_e2e_full_access_and_xet_download_passed(self):
        res, seen = self._run_with_mock_hub({"with_xet": True})
        self.assertEqual(res["status"], "passed")
        self.assertTrue(res["download_verified"])
        self.assertEqual(res["checks"]["git_file"]["status"], "passed")
        self.assertEqual(res["checks"]["lfs_download"]["status"], "passed")
        self.assertEqual(res["checks"]["xet_cas"]["status"], "passed")
        self.assertEqual(seen["recon_auth"], "Bearer tok-123")
        self.assertIsNone(seen["xorb_auth"])
        self.assertEqual(seen["xorb_range"], "bytes=100-1123")

    def test_e2e_non_xet_legacy_lfs_passed(self):
        res, _ = self._run_with_mock_hub({"with_xet": False})
        self.assertEqual(res["status"], "passed")
        self.assertTrue(res["download_verified"])
        self.assertEqual(res["checks"]["xet_cas"]["status"], "skipped")

    def test_e2e_web_ok_but_lfs_cdn_blocked_fails(self):
        res, _ = self._run_with_mock_hub({"lfs_status": 403})
        self.assertEqual(res["status"], "blocked")
        self.assertFalse(res["download_verified"])
        self.assertEqual(res["reason"], "lfs_http_403")

        res_html, _ = self._run_with_mock_hub({"lfs_html": True})
        self.assertEqual(res_html["status"], "blocked")
        self.assertFalse(res_html["download_verified"])

    def test_e2e_xet_blocked_fails(self):
        res_rec, _ = self._run_with_mock_hub({"xet_recon_status": 403})
        self.assertEqual(res_rec["status"], "blocked")
        self.assertFalse(res_rec["download_verified"])

        res_xorb, _ = self._run_with_mock_hub({"xorb_status": 403})
        self.assertEqual(res_xorb["status"], "blocked")
        self.assertFalse(res_xorb["download_verified"])

    def test_e2e_git_download_blocked_fails(self):
        res, _ = self._run_with_mock_hub({"git_status": 403})
        self.assertEqual(res["status"], "blocked")
        self.assertFalse(res["download_verified"])


if __name__ == "__main__":
    unittest.main()
