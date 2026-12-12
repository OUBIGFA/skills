# -*- coding: utf-8 -*-
"""统一判定层：实测优先、🏠 单一来源、✨️/❇️ 条件、Key 资格与评分。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.naming import format_name, parse_name
from engine.verdict import (Evidence, Options, apply_speed_badges, decide, is_front_capable, is_key_protocol_allowed,
                            key_eligibility, key_score, residential_tier)

AI_ALL = {"openai": True, "claude": True, "gemini": True, "huggingface": True, "grok": True, "groq": True}
GOOD_SHIELD = {"passed": True, "waf_score": 90, "pass_count": 4, "sentinel_level": "PASS", "warp": False,
               "cf_mitigated": False}
SPEED_OK = {"status": "complete", "verdict": "qualified", "stable_mbps": 24.0, "floor_mbps": 15.0}


def ev(**kw):
    base = dict(proxy={"name": "n", "type": "trojan", "server": "a.example", "port": 443}, cc="JP",
                geo={"egress_stable": True, "is_pool": False, "google_cc": "JP", "poison_tag": None},
                path="direct", exit_ip="203.0.113.1", loss_rate=0.0, delay=60.0, ai=dict(AI_ALL), youtube=True,
                shield=dict(GOOD_SHIELD), media={"nf": False, "dp": False},
                reputation={"status": "observed", "score": 90, "residential_level": "Level 4: Datacenter"},
                speed=dict(SPEED_OK), speed_qualified=True)
    base.update(kw)
    return Evidence(**base)


class TestDecide(unittest.TestCase):
    def test_full_sparkle(self):
        b = decide(ev(), None, Options())
        self.assertTrue(b.sparkle and b.ai and b.high_quality)

    def test_sparkle_requires_waf(self):
        self.assertFalse(decide(ev(shield={**GOOD_SHIELD, "waf_score": 80}), None, Options()).sparkle)
        self.assertFalse(decide(ev(shield={**GOOD_SHIELD, "pass_count": 3}), None, Options()).sparkle)
        self.assertFalse(decide(ev(ai={**AI_ALL, "groq": False}), None, Options()).sparkle)

    def test_sentinel_heavy_strips_ai(self):
        b = decide(ev(shield={**GOOD_SHIELD, "sentinel_level": "DEGRADED_HEAVY"}), None, Options())
        self.assertFalse(b.ai)
        self.assertFalse(b.sparkle)

    def test_sparkle_loss_uses_option(self):
        self.assertTrue(decide(ev(loss_rate=15.0), None, Options()).sparkle)
        self.assertFalse(decide(ev(loss_rate=15.0), None, Options(key_max_loss_rate=10.0)).sparkle)

    def test_huggingface_failure_strips_sparkle_and_ai(self):
        prior = parse_name("🇯🇵 ✨️❇️日本_1")
        b = decide(ev(ai={**AI_ALL, "huggingface": False}), prior, Options())
        self.assertFalse(b.ai)
        self.assertFalse(b.sparkle)

    def test_unstable_egress_blocks_ai(self):
        self.assertFalse(decide(ev(geo={"egress_stable": False, "is_pool": False}), None, Options()).ai)

    def test_measured_overrides_stale_name(self):
        prior = parse_name("🇲🇽 🏠❇️Key墨西哥_3_GOAI_NF[⚡WARP]")
        e = ev(cc="MX", geo={"egress_stable": True, "is_pool": False, "google_cc": "MX"}, media={"nf": False, "dp": True},
               reputation={"status": "observed", "score": 50, "residential_level": "Level 4: Datacenter"})
        b = decide(e, prior, Options())
        self.assertFalse(b.goai or b.warp or b.residential or b.key or b.landing or b.nf)
        self.assertTrue(b.dp and b.ai)

    def test_untested_dimension_inherits_prior(self):
        prior = parse_name("🇯🇵 ✨️♥️❇️日本_1_NF_D+[⚡WARP]")
        b = decide(ev(media=None, ai=None, youtube=None, shield=None, reputation=None), prior, Options())
        self.assertTrue(b.nf and b.dp and b.ai and b.warp)
        self.assertFalse(b.sparkle)  # WARP 剥离 ✨️
        b2 = decide(ev(media={"nf": False, "dp": True}), prior, Options())
        self.assertFalse(b2.nf)

    def test_untested_youtube_keeps_prior_sparkle_only_if_rest_passes(self):
        prior = parse_name("🇯🇵 ✨️❇️日本_1")
        self.assertTrue(decide(ev(youtube=None), prior, Options()).sparkle)
        self.assertFalse(decide(ev(youtube=None), parse_name("🇯🇵 ❇️日本_1"), Options()).sparkle)
        self.assertFalse(decide(ev(youtube=None, shield={**GOOD_SHIELD, "passed": False}), prior, Options()).sparkle)

    def test_poison_strips(self):
        b = decide(ev(geo={"egress_stable": True, "is_pool": False, "google_cc": "CN", "poison_tag": "_⚠️CN"}),
                   None, Options())
        self.assertEqual(b.poison, "CN")
        self.assertFalse(b.ai or b.high_quality or b.sparkle)

    def test_warp_keeps_ai_and_usai(self):
        b = decide(ev(cc="US", geo={"egress_stable": True, "is_pool": False, "google_cc": "US"},
                      shield={**GOOD_SHIELD, "warp": True}), None, Options())
        self.assertTrue(b.warp and b.ai and b.usai)
        self.assertFalse(b.sparkle or b.high_quality)

    def test_goai_rules(self):
        geo_us = {"egress_stable": True, "is_pool": False, "google_cc": "US"}
        self.assertTrue(decide(ev(cc="MX", geo=geo_us), None, Options()).goai)
        self.assertTrue(decide(ev(cc="US", geo=geo_us), None, Options()).usai)
        self.assertFalse(decide(ev(cc="MX", geo=geo_us, ai={**AI_ALL, "claude": False}), None, Options()).goai)

    def test_landing_from_path(self):
        self.assertTrue(decide(ev(path="front"), None, Options()).landing)
        self.assertFalse(decide(ev(), parse_name("🇯🇵 日本_2_Lnd"), Options()).landing)

    def test_yt_badge_only_without_sparkle(self):
        # 有 ✨️ 时不加 _YT
        b_sparkle = decide(ev(youtube=True), None, Options())
        self.assertTrue(b_sparkle.sparkle)
        self.assertFalse(b_sparkle.yt)
        # 无 ✨️ 但能匿名播放 YouTube 时加 _YT
        b_no_sparkle = decide(ev(youtube=True, shield={**GOOD_SHIELD, "waf_score": 50}), None, Options())
        self.assertFalse(b_no_sparkle.sparkle)
        self.assertTrue(b_no_sparkle.yt)
        # 不能播放 YouTube 时不加 _YT
        b_no_yt = decide(ev(youtube=False, shield={**GOOD_SHIELD, "waf_score": 50}), None, Options())
        self.assertFalse(b_no_yt.yt)
        # 未测 YouTube 时，原名带 _YT 或失去 ✨️ 时继承 _YT
        self.assertTrue(decide(ev(youtube=None, shield={**GOOD_SHIELD, "waf_score": 50}),
                               parse_name("🇯🇵 ❇️日本_1_YT"), Options()).yt)
        self.assertTrue(decide(ev(youtube=None, shield={**GOOD_SHIELD, "waf_score": 50}),
                               parse_name("🇯🇵 ✨️❇️日本_1"), Options()).yt)
        self.assertFalse(decide(ev(youtube=False, shield={**GOOD_SHIELD, "waf_score": 50}),
                                parse_name("🇯🇵 ❇️日本_1_YT"), Options()).yt)


class TestResidential(unittest.TestCase):
    def test_tiers(self):
        rep = lambda lvl, sc: {"status": "observed", "score": sc, "residential_level": lvl}
        self.assertEqual(residential_tier(ev(reputation=rep("Level 1: True Residential", 90))), (True, False, True))
        self.assertEqual(residential_tier(ev(reputation=rep("Level 1: True Residential", 60))), (False, True, False))
        self.assertEqual(residential_tier(ev(reputation=rep("Level 2: Commercial Dual-ISP", 90))), (False, True, True))
        self.assertEqual(residential_tier(ev(reputation=rep("Level 3: Residential Proxy", 99))), (False, False, False))
        unobserved = {"status": "unknown", "score": None, "residential_level": "Level 1: True Residential"}
        self.assertEqual(residential_tier(ev(reputation=unobserved)), (False, True, False))
        cf = {**GOOD_SHIELD, "cf_mitigated": True}
        self.assertEqual(residential_tier(ev(reputation=rep("Level 1: True Residential", 90), shield=cf)),
                         (False, True, False))

    def test_network_layer_detection_ignores_upstream_labels(self):
        # 上游自标“HiNet家宽”但实测机房：无 🏠/_ISP，信誉达标给 ♥️；无自标但实测中华电信动态 PTR：🏠
        dc = ev(proxy={"name": "台湾_HiNet原生家宽_01", "type": "vless", "tls": True}, cc="TW",
                ip_info={"asn": "AS14061", "isp": "DigitalOcean, LLC",
                         "flags": {"datacenter": True, "hosting": True, "isp": False, "residential": False}},
                reputation={"score": 90, "status": "observed"})
        self.assertEqual(residential_tier(dc), (False, False, True))
        home = ev(cc="TW", ip_info={"asn": "AS3462", "isp": "Chunghwa Telecom Co., Ltd.",
                                    "ptr": "114-32-10-1.dynamic-ip.hinet.net",
                                    "flags": {"datacenter": False, "hosting": False, "isp": True, "residential": True}},
                  reputation={"score": 90, "status": "observed"})
        self.assertEqual(residential_tier(home), (True, False, True))

    def test_cf_mitigated_strips_heart_not_sparkle(self):
        b = decide(ev(shield={**GOOD_SHIELD, "cf_mitigated": True}), None, Options())
        self.assertTrue(b.sparkle)
        self.assertFalse(b.high_quality)

    def test_iplc_suppresses_isp(self):
        self.assertEqual(residential_tier(ev(iplc=True, reputation={"status": "observed", "score": 60,
                                                                    "residential_level": "Level 1: True Residential"})),
                         (False, False, False))

    def test_residential_single_source(self):
        home = ev(reputation={"status": "observed", "score": 90, "residential_level": "Level 1: True Residential"})
        b = decide(home, None, Options())
        self.assertTrue(b.residential)
        ok, reason = key_eligibility(home, b, Options())
        self.assertFalse(ok)
        self.assertIn("家宽", reason)
        isp = ev(reputation={"status": "unknown", "score": None, "residential_level": "Level 1: True Residential"})
        b2 = decide(isp, None, Options())
        self.assertTrue(b2.isp and not b2.residential)
        self.assertTrue(key_eligibility(isp, b2, Options())[0])


class TestKey(unittest.TestCase):
    def test_protocols(self):
        for t in ("http", "https", "socks", "socks5"):
            self.assertFalse(is_key_protocol_allowed({"type": t}))
        self.assertFalse(is_key_protocol_allowed({"type": "vless"}))
        self.assertTrue(is_key_protocol_allowed({"type": "vless", "network": "ws"}))
        self.assertTrue(is_key_protocol_allowed({"type": "vless", "tls": True}))

    def test_eligibility_reasons(self):
        o = Options()
        cases = {
            "落地": ev(path="front"), "协议": ev(proxy={"type": "socks5", "server": "s"}),
            "WARP": ev(shield={**GOOD_SHIELD, "warp": True}), "丢包": ev(loss_rate=25.0),
            "测速": ev(speed_qualified=False), "复核": ev(direct_unstable=True), "出口": ev(exit_ip=None),
        }
        for word, e in cases.items():
            ok, reason = key_eligibility(e, decide(e, None, o), o)
            self.assertFalse(ok, word)
            self.assertIn(word, reason)
        e = ev(geo={"egress_stable": True, "is_pool": False, "google_cc": "CN", "poison_tag": "_⚠️CN"})
        self.assertTrue(key_eligibility(e, decide(e, None, o), o)[0])

    def test_score_prefers_core_region_and_clean(self):
        hk = key_score(ev(cc="HK"), Options())
        de = key_score(ev(cc="DE"), Options())
        poisoned = key_score(ev(cc="HK", geo={"poison_tag": "_⚠️CN"}), Options())
        self.assertAlmostEqual(hk - de, 8.0, places=1)
        self.assertAlmostEqual(hk - poisoned, 2.0, places=1)

    def test_apply_speed_badges(self):
        b = decide(ev(), None, Options())
        apply_speed_badges(b, eligible=True, speed_qualified=True)
        self.assertTrue(b.key and not b.fast)
        b2 = decide(ev(path="front"), None, Options())
        apply_speed_badges(b2, eligible=False, speed_qualified=True)
        self.assertTrue(b2.fast and not b2.key)
        self.assertIn("Fast", format_name(b2))

    def test_speed_tier_prefixes_are_exclusive_and_cover_every_direct_node(self):
        o = Options()
        http = ev(proxy={"name": "n", "type": "http", "server": "h", "port": 80})
        cases = {
            "Key": (ev(), True, True, True),                    # 直连达标合格
            "Go": (http, False, True, False),                    # 直连达标但协议不能作前置
            "Mid-slow": (ev(), True, False, True),               # 直连测速未达标
            "Mid-warp": (ev(shield={**GOOD_SHIELD, "warp": True}), False, True, True),
            "Mid-home": (ev(reputation={"status": "observed", "score": 90,
                                        "residential_level": "Level 1: True Residential"}), False, True, True),
            "Mid-http-slow": (http, False, False, False),        # 协议不合格且测速未达标：只能是 Mid
            "Fast": (ev(path="front"), False, True, True),       # 落地达标
        }
        got = {}
        for name, (e, eligible, qualified, proto_ok) in cases.items():
            b = decide(e, None, o)
            apply_speed_badges(b, eligible, qualified, proto_ok)
            got[name] = [t for t in ("key", "fast", "go", "mid") if getattr(b, t)]
        self.assertEqual(got, {"Key": ["key"], "Go": ["go"], "Mid-slow": ["mid"], "Mid-warp": ["mid"],
                               "Mid-home": ["mid"], "Mid-http-slow": ["mid"], "Fast": ["fast"]})
        b = decide(http, None, o)
        apply_speed_badges(b, False, True, False)
        b.slot = 3
        self.assertEqual(format_name(b), "🇯🇵 ✨️♥️❇️Go日本_3")

    def test_front_capable(self):
        self.assertTrue(is_front_capable({"type": "trojan"}))
        self.assertFalse(is_front_capable({"type": "trojan", "dialer-proxy": "x"}))
        self.assertFalse(is_front_capable({"type": "trojan", "_is_landing": True}))
        self.assertFalse(is_front_capable({"type": "trojan"}, residential=True))


if __name__ == "__main__":
    unittest.main()
