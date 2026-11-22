#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技能自检与单元测试脚本。"""
import os
import sys
import unittest

# 将 scripts 目录加入 sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(BASE_DIR), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from core.parsers import parse_node_uri, parse_singbox_outbound, load_proxies
from core.egress_geo import alpha3_to_alpha2, country_name_zh, flag_emoji
from core.tagger import SlotAllocator, format_node_name, tag_and_rename_nodes
from core.renderer import load_template, build_proxy_groups, render_clash_config


class TestProxyServiceProbe(unittest.TestCase):

    def test_geo_helpers(self):
        self.assertEqual(alpha3_to_alpha2("USA"), "US")
        self.assertEqual(alpha3_to_alpha2("HKG"), "HK")
        self.assertEqual(alpha3_to_alpha2("JPN"), "JP")
        self.assertEqual(country_name_zh("US"), "美国")
        self.assertEqual(country_name_zh("HK"), "香港")
        self.assertEqual(country_name_zh("JP"), "日本")
        self.assertEqual(flag_emoji("US"), "🇺🇸")
        self.assertEqual(flag_emoji("JP"), "🇯🇵")

    def test_node_parsers(self):
        # 1. Trojan URI
        uri_trojan = "trojan://test-pwd@1.2.3.4:443?sni=example.com#TestTrojan"
        p = parse_node_uri(uri_trojan)
        self.assertIsNotNone(p)
        self.assertEqual(p["type"], "trojan")
        self.assertEqual(p["server"], "1.2.3.4")
        self.assertEqual(p["port"], 443)
        self.assertEqual(p["password"], "test-pwd")
        self.assertEqual(p["sni"], "example.com")

        # 2. VLESS Reality URI
        uri_vless = "vless://01234567-89ab-cdef-0123-456789abcdef@5.6.7.8:443?security=reality&sni=target.com&fp=chrome&pbk=pubkey123&sid=shortid123#TestVless"
        p_vl = parse_node_uri(uri_vless)
        self.assertIsNotNone(p_vl)
        self.assertEqual(p_vl["type"], "vless")
        self.assertEqual(p_vl["client-fingerprint"], "chrome")
        self.assertEqual(p_vl["reality-opts"]["public-key"], "pubkey123")

        # 3. sing-box outbound
        sb_outbound = {
            "type": "hysteria2",
            "tag": "TestHy2",
            "server": "9.8.7.6",
            "server_port": 8443,
            "password": "hy2-secret",
            "tls": {"enabled": True, "server_name": "hy2.example.com"}
        }
        p_sb = parse_singbox_outbound(sb_outbound)
        self.assertIsNotNone(p_sb)
        self.assertEqual(p_sb["type"], "hysteria2")
        self.assertEqual(p_sb["sni"], "hy2.example.com")

    def test_singbox_list_headers_and_scalar_lists_convert_without_mutation(self):
        import copy
        outbound = {"type": "vless", "tag": "ws", "server": "example.com", "server_port": 443,
                    "uuid": "00000000-0000-0000-0000-000000000001",
                    "tls": {"enabled": True, "alpn": "h2"},
                    "transport": {"type": "ws", "path": "/ws", "max_early_data": 2048,
                                  "headers": {"Host": ["cdn.example.com"], "X-Empty": [], "X-Test": "ok"}}}
        original = copy.deepcopy(outbound)
        converted = parse_singbox_outbound(outbound)
        self.assertEqual(converted["alpn"], ["h2"])
        self.assertEqual(converted["ws-opts"]["headers"], {"Host": "cdn.example.com", "X-Test": "ok"})
        self.assertNotIn("early-data-header-name", converted["ws-opts"])
        self.assertEqual(outbound, original)
        outbound["transport"] = {"type": "http", "host": "h2.example.com", "path": "/"}
        self.assertEqual(parse_singbox_outbound(outbound)["h2-opts"]["host"], ["h2.example.com"])
        outbound["transport"] = {"type": "httpupgrade", "host": "upgrade.example.com",
                                  "headers": {"X-Test": ["one", "two"]}}
        upgraded = parse_singbox_outbound(outbound)["ws-opts"]
        self.assertEqual(upgraded["headers"], {"Host": "upgrade.example.com", "X-Test": "one"})
        self.assertTrue(upgraded["v2ray-http-upgrade"])
        http = parse_singbox_outbound({"type": "http", "tag": "http", "server": "example.com", "server_port": 443,
                                      "headers": {"X-Test": ["one", "two"]}})
        self.assertEqual(http["headers"], {"X-Test": "one"})

    def test_china_sorts_after_unlisted_regions_in_both_export_formats(self):
        from core.renderer import sort_nodes_by_region_and_landing
        for field in ("name", "tag", "final_name"):
            for resort in (False, True):
                with self.subTest(field=field, resort=resort):
                    names = ["🇨🇳 中国_1", "🏳️ 未知_1", "🇬🇱 格陵兰_1", "🇭🇰 香港_1"]
                    rows = [{field: name} for name in names]
                    ordered = sort_nodes_by_region_and_landing(rows, resort=resort)
                    self.assertEqual([r[field] for r in ordered], [names[3], names[2], names[0], names[1]])
                    # 首节点落地保护不能把中国或未知搬到其它地区前面。
                    rows = [{field: "🇭🇰 香港_1_Lnd"}, {field: "🇨🇳 中国_1"}, {field: "🏳️ 未知_1"}]
                    ordered = sort_nodes_by_region_and_landing(rows, resort=resort)
                    self.assertEqual([r[field] for r in ordered], [r[field] for r in rows])

    def test_tagger_and_naming(self):
        # 综合全通美国落地
        name_usai = format_node_name(
            cc="US", slot=1, ai_supported=True, comprehensive_sparkle=True,
            is_landing=True, is_usai=True, media_details={"nf": True, "dp": True}
        )
        self.assertEqual(name_usai, "🇺🇸 ✨️❇️美国_1_USAI_NF_D+")

        # 优质日本直连跳板
        name_jp = format_node_name(
            cc="JP", slot=2, ai_supported=True, comprehensive_sparkle=True,
            media_details={"nf": True}
        )
        self.assertEqual(name_jp, "🇯🇵 ✨️❇️日本_2_NF")

        # 批量打标与排序测试
        results = [
            {
                "proxy": {"name": "raw_us_node", "type": "ss", "server": "1.1.1.1", "port": 8388},
                "cc": "US",
                "is_landing": True,
                "ai_supported": True,
                "youtube_passed": True,
                "shield_passed": True,
                "media_details": {"nf": True}
            },
            {
                "proxy": {"name": "raw_hk", "type": "vless", "server": "2.2.2.2", "port": 443},
                "cc": "HK",
                "ai_supported": False,
                "youtube_passed": False,
                "shield_passed": False
            }
        ]
        tag_and_rename_nodes(results)
        # 香港应排在美国前面
        self.assertEqual(results[0]["cc"], "HK")
        self.assertIn("香港_1", results[0]["final_name"])
        self.assertEqual(results[1]["cc"], "US")
        self.assertIn("✨️❇️美国_1_USAI_NF", results[1]["final_name"])

    def test_iplc_suffix_preservation_and_first_ordering(self):
        from core.renderer import renumber_node_tag, sort_nodes_by_region_and_landing

        # 1. format_node_name 校验：_IPLC 永远排在所有后缀第一位
        n1 = format_node_name(cc="JP", slot=1, is_iplc=True)
        self.assertEqual(n1, "🇯🇵 日本_1_IPLC")

        n2 = format_node_name(cc="HK", slot=2, is_iplc=True, media_details={"nf": True})
        self.assertEqual(n2, "🇭🇰 香港_2_IPLC_NF")

        n3 = format_node_name(
            cc="US", slot=1, is_iplc=True, is_landing=True, is_usai=True,
            media_details={"nf": True, "dp": True}
        )
        self.assertEqual(n3, "🇺🇸 美国_1_IPLC_USAI_NF_D+")

        n4 = format_node_name(
            cc="JP", slot=3, is_iplc=True, is_landing=True, is_chromego=True
        )
        self.assertEqual(n4, "🇯🇵 日本_3_IPLC_Lnd_ChromeGo")

        n5 = format_node_name(
            cc="SG", slot=1, is_iplc=True, poison_tag="_⚠️CN"
        )
        self.assertEqual(n5, "🇸🇬 新加坡_1_IPLC_⚠️CN")

        # 2. tag_and_rename_nodes 批量测试：自动识别 IPLC / 专线 标识并排在后缀第一位
        batch = [
            {
                "proxy": {"name": "🇸🇬新加坡专线02|BGP|流媒体", "type": "ss", "server": "1.1.1.1", "port": 8388},
                "cc": "SG",
                "media_details": {"nf": True}
            },
            {
                "proxy": {"name": "🇯🇵 日本 IPLC 01", "type": "vless", "server": "2.2.2.2", "port": 443},
                "cc": "JP",
                "is_landing": True,
                "media_details": {"nf": True, "dp": True}
            },
            {
                "raw_node": {"tag": "深港IPLC-01", "type": "trojan", "server": "3.3.3.3", "server_port": 443},
                "cc": "HK",
                "ai_supported": True
            },
            {
                "proxy": {"name": "普通直连节点", "type": "vless", "server": "4.4.4.4", "port": 443},
                "cc": "HK",
                "media_details": {"nf": True}
            }
        ]
        tag_and_rename_nodes(batch)

        by_cc = {r["cc"]: r for r in batch if r["cc"] != "HK"}
        hk_nodes = [r for r in batch if r["cc"] == "HK"]

        sg_node = by_cc["SG"]
        self.assertTrue(sg_node["is_iplc"])
        self.assertEqual(sg_node["final_name"], "🇸🇬 新加坡_1_IPLC_NF")

        jp_node = by_cc["JP"]
        self.assertTrue(jp_node["is_iplc"])
        self.assertEqual(jp_node["final_name"], "🇯🇵 日本_1_IPLC_Lnd_NF_D+")

        hk_iplc = next(r for r in hk_nodes if r["is_iplc"])
        self.assertEqual(hk_iplc["final_name"], "🇭🇰 ❇️香港_1_IPLC")

        hk_normal = next(r for r in hk_nodes if not r["is_iplc"])
        self.assertEqual(hk_normal["final_name"], "🇭🇰 香港_2_NF")

        # 3. renumber_node_tag 与 resort 校验：IPLC 依然排在所有后缀的第一位
        renamed1 = renumber_node_tag("🇭🇰 ❇️香港_1_IPLC_NF", 5)
        self.assertEqual(renamed1, "🇭🇰 ❇️香港_5_IPLC_NF")

        renamed_legacy = renumber_node_tag("🇭🇰 ❇️香港_1_NF_IPLC", 5)
        self.assertEqual(renamed_legacy, "🇭🇰 ❇️香港_5_IPLC_NF")

        # 重排序 resort=True 下保持 IPLC 后缀与第一顺位
        resorted = sort_nodes_by_region_and_landing(batch, resort=True)
        resorted_sg = next(r for r in resorted if r["cc"] == "SG")
        self.assertEqual(resorted_sg["final_name"], "🇸🇬 新加坡_1_IPLC_NF")

    def test_residential_prefix_and_line_priority(self):
        from core.renderer import renumber_node_tag, sort_nodes_by_region_and_landing

        # 1. format_node_name 校验：🏠 作为优质家宽前置徽章，排在 ♥️ 之后、Key/Fast 之前，且不带 _ISP 后缀
        n1 = format_node_name(cc="TW", slot=1, is_residential=True)
        self.assertEqual(n1, "🇹🇼 🏠台湾_1")

        n2 = format_node_name(cc="HK", slot=2, is_residential=True, media_details={"dp": True})
        self.assertEqual(n2, "🇭🇰 🏠香港_2_D+")

        n3 = format_node_name(cc="TW", slot=3, is_iplc=True, is_residential=True)
        self.assertEqual(n3, "🇹🇼 🏠台湾_3_IPLC")

        # 2. renumber_node_tag 清除旧的 HiNet家宽/双ISP 等上游自标杂质；未经实测确认家宽时不盲目晋升 🏠，经实测确认 (is_residential=True) 时赋予 🏠
        renamed1 = renumber_node_tag("🇹🇼 ✨️Fast台湾_HiNet家宽_15", 3)
        self.assertEqual(renamed1, "🇹🇼 ✨️Fast台湾_3")
        renamed1_verified = renumber_node_tag("🇹🇼 ✨️Fast台湾_HiNet家宽_15", 3, is_residential=True)
        self.assertEqual(renamed1_verified, "🇹🇼 ✨️🏠Fast台湾_3")

        renamed2 = renumber_node_tag("🇲🇽 ✨️Fast墨西哥_Seller双ISP_9", 4)
        self.assertEqual(renamed2, "🇲🇽 ✨️Fast墨西哥_4")
        renamed2_verified = renumber_node_tag("🇲🇽 ✨️Fast墨西哥_Seller双ISP_9", 4, is_residential=True)
        self.assertEqual(renamed2_verified, "🇲🇽 ✨️🏠Fast墨西哥_4")

        renamed3 = renumber_node_tag("🇭🇰 🏠Fast香港_双ISP家宽_5", 2)
        self.assertEqual(renamed3, "🇭🇰 🏠Fast香港_2")

        # 3. 家宽节点与专线节点共享线路优先级 (line_prio)，在能力相同情况下均优先于普通机房节点，且家宽不作落地沉底
        batch = [
            {"proxy": {"name": "普通机房节点", "type": "vless", "server": "1.1.1.1", "port": 443}, "cc": "US", "is_fast": True},
            {"proxy": {"name": "美国专线IPLC", "type": "vless", "server": "2.2.2.2", "port": 443}, "cc": "US", "is_fast": True, "is_iplc": True},
            {"proxy": {"name": "美国原生双ISP家宽", "type": "vless", "server": "3.3.3.3", "port": 443}, "cc": "US", "is_fast": True, "is_residential": True},
        ]
        tag_and_rename_nodes(batch, resort=True)
        # 前两个应为专线和家宽（均排在普通机房节点之前）
        names = [r["final_name"] for r in batch]
        self.assertIn("美国_3", names[2])  # 普通机房节点排在第 3
        self.assertTrue("IPLC" in names[0] or "🏠" in names[0])
        self.assertTrue("IPLC" in names[1] or "🏠" in names[1])
        # 且家宽节点不带 _Lnd，不是落地节点
        res_node = next(r for r in batch if "🏠" in r["final_name"])
        self.assertNotIn("_Lnd", res_node["final_name"])

    def test_residential_hq_exclusivity_and_requirement(self):
        # 1. format_node_name: 🏠 与 ♥️ 严格互斥，家宽满足高质量时仅显示 🏠，避免两者并存
        n_res_hq = format_node_name(cc="TW", slot=1, is_residential=True, is_high_quality=True)
        self.assertEqual(n_res_hq, "🇹🇼 🏠台湾_1")
        self.assertNotIn("♥️", n_res_hq)

        n_norm_hq = format_node_name(cc="TW", slot=2, is_residential=False, is_high_quality=True)
        self.assertEqual(n_norm_hq, "🇹🇼 ♥️台湾_2")
        self.assertNotIn("🏠", n_norm_hq)

        # 2. tag_and_rename_nodes 深度实测：
        # - 家宽且信誉 >= 80 -> 获得 🏠（且不带 ♥️）
        # - 家宽但信誉 < 80  -> 剥离 🏠，也不得 ♥️（降级为普通无标节点）
        # - 机房且信誉 >= 80 -> 获得 ♥️（不带 🏠）
        # - 机房且信誉 < 80  -> 无 ♥️ 无 🏠
        batch = [
            {
                "proxy": {"name": "优质家宽节点", "type": "vless", "server": "1.1.1.1", "port": 443},
                "cc": "TW", "is_residential": True,
                "ip_reputation": {"score": 88, "status": "observed"}
            },
            {
                "proxy": {"name": "低分家宽节点", "type": "vless", "server": "2.2.2.2", "port": 443},
                "cc": "TW", "is_residential": True,
                "ip_reputation": {"score": 45, "status": "observed"}
            },
            {
                "proxy": {"name": "优质机房节点", "type": "vless", "server": "3.3.3.3", "port": 443},
                "cc": "TW", "is_residential": False,
                "ip_reputation": {"score": 92, "status": "observed"}
            },
            {
                "proxy": {"name": "普通机房节点", "type": "vless", "server": "4.4.4.4", "port": 443},
                "cc": "TW", "is_residential": False,
                "ip_reputation": {"score": 30, "status": "observed"}
            },
        ]
        tag_and_rename_nodes(batch, resort=True)
        res_map = {r["proxy"]["server"]: r["final_name"] for r in batch}
        # 优质家宽 -> 🏠台湾_x (带 🏠, 不带 ♥️)
        self.assertIn("🏠", res_map["1.1.1.1"])
        self.assertNotIn("♥️", res_map["1.1.1.1"])
        # 低分家宽 -> 剥离 🏠，无 🏠 无 ♥️
        self.assertNotIn("🏠", res_map["2.2.2.2"])
        self.assertNotIn("♥️", res_map["2.2.2.2"])
        # 优质机房 -> 带 ♥️, 无 🏠
        self.assertIn("♥️", res_map["3.3.3.3"])
        self.assertNotIn("🏠", res_map["3.3.3.3"])
        # 普通机房 -> 无 🏠 无 ♥️
        self.assertNotIn("🏠", res_map["4.4.4.4"])
        self.assertNotIn("♥️", res_map["4.4.4.4"])
        # 排序顺位: 优质家宽享有线路优先 (line_prio=0)，排在普通机房之前
        self.assertEqual(res_map["1.1.1.1"], "🇹🇼 🏠台湾_1")
        # 低分家宽获得 _ISP 后缀，且享有线路优先 (line_prio=0)，排在优质机房 (line_prio=1) 之前
        self.assertEqual(res_map["2.2.2.2"], "🇹🇼 台湾_2_ISP")
        self.assertEqual(res_map["3.3.3.3"], "🇹🇼 ♥️台湾_3")
        self.assertEqual(res_map["4.4.4.4"], "🇹🇼 台湾_4")

    def test_low_score_residential_and_iplc_rules(self):
        from core.renderer import build_proxy_groups, renumber_node_tag
        # 1. 命名与冲突测试：又是家宽又是专线只保留专线
        n_res_only = format_node_name(cc="US", slot=1, has_res_suffix=True)
        self.assertEqual(n_res_only, "🇺🇸 美国_1_ISP")
        n_conflict = format_node_name(cc="US", slot=2, is_iplc=True, has_res_suffix=True)
        self.assertEqual(n_conflict, "🇺🇸 美国_2_IPLC")
        self.assertNotIn("ISP", n_conflict)
        self.assertNotIn("Res", n_conflict)
        self.assertNotIn("家宽", n_conflict)

        # 2. renumber_node_tag 冲突与后缀测试
        self.assertEqual(renumber_node_tag("🇺🇸 美国_1_ISP", 10, is_iplc=True), "🇺🇸 美国_10_IPLC")
        self.assertEqual(renumber_node_tag("🇺🇸 美国_1_ISP", 10), "🇺🇸 美国_10_ISP")

        # 3. 落地分组包含测试：🔒️ 落地节点 自动归集 🏠 和 _ISP
        dummy_proxies = [
            {"name": "🇺🇸 🏠美国_1", "type": "vless", "server": "1.1.1.1", "port": 443},
            {"name": "🇺🇸 美国_2_ISP", "type": "vless", "server": "2.2.2.2", "port": 443},
            {"name": "🇺🇸 美国_3_IPLC", "type": "vless", "server": "3.3.3.3", "port": 443},
            {"name": "🇺🇸 美国_4_Lnd", "type": "vless", "server": "4.4.4.4", "port": 443},
        ]
        groups = build_proxy_groups(dummy_proxies)
        landing_grp = next(g for g in groups if g["name"] == "🔒️ 落地节点")
        self.assertIn("🇺🇸 🏠美国_1", landing_grp["proxies"])
        self.assertIn("🇺🇸 美国_2_ISP", landing_grp["proxies"])
        self.assertIn("🇺🇸 美国_4_Lnd", landing_grp["proxies"])
        self.assertNotIn("🇺🇸 美国_3_IPLC", landing_grp["proxies"])

    def test_residential_non_sinking_and_prefix_sort_order(self):
        from core.renderer import sort_nodes_by_region_and_landing, renumber_node_tag
        from core.tagger import format_node_name

        # 1. 前缀拼装顺序校验: ✨️ > 🏠 > ❇️ > Key > Fast
        n_all = format_node_name(cc="US", slot=1, comprehensive_sparkle=True, is_residential=True,
                                 ai_supported=True, is_fast=True)
        self.assertEqual(n_all, "🇺🇸 ✨️🏠❇️Fast美国_1")

        n_home_ai = format_node_name(cc="US", slot=2, is_residential=True, ai_supported=True, is_fast=True)
        self.assertEqual(n_home_ai, "🇺🇸 🏠❇️Fast美国_2")

        # renumber_node_tag 逆序修正与标准化
        renamed = renumber_node_tag("🇺🇸 ✨️❇️🏠Fast美国_86_USAI_D+", 1)
        self.assertEqual(renamed, "🇺🇸 ✨️🏠❇️Fast美国_1_USAI_D+")

        renamed2 = renumber_node_tag("🇺🇸 ❇️🏠Fast美国_89_USAI_NF_D+", 2)
        self.assertEqual(renamed2, "🇺🇸 🏠❇️Fast美国_2_USAI_NF_D+")

        # 2. 带有 🏠 或 _ISP 的家宽节点不沉底测试
        # 即使带有 _Lnd / _USAI / dialer-proxy，也不下沉到机房落地尾部
        proxies = [
            {"name": "🇺🇸 Fast美国_1_NF_D+", "type": "vless", "server": "dc_fast"},
            {"name": "🇺🇸 美国_2_Lnd", "type": "vless", "server": "dc_landing"},
            {"name": "🇺🇸 ✨️❇️🏠Fast美国_3_USAI_D+", "type": "vless", "server": "res_sparkle_home", "is_residential": True},
            {"name": "🇺🇸 🏠Fast美国_4_Lnd_D+", "type": "vless", "server": "res_home", "is_residential": True},
            {"name": "🇺🇸 ❇️Fast美国_5_ISP_USAI_D+", "type": "vless", "server": "res_isp_ai", "has_res_suffix": True},
            {"name": "🇺🇸 Fast美国_6_ISP_Lnd_D+", "type": "vless", "server": "res_isp_fast_1", "has_res_suffix": True},
            {"name": "🇺🇸 Fast美国_7_ISP_Lnd", "type": "vless", "server": "res_isp_fast_2", "has_res_suffix": True},
        ]

        rendered = sort_nodes_by_region_and_landing(proxies, resort=True)
        names = [p["name"] for p in rendered]
        servers = [p["server"] for p in rendered]

        self.assertEqual(servers[0], "res_sparkle_home")
        self.assertEqual(servers[1], "res_home")
        self.assertEqual(servers[2], "res_isp_ai")
        self.assertEqual(servers[3], "res_isp_fast_1")
        self.assertEqual(servers[4], "res_isp_fast_2")
        self.assertEqual(servers[5], "dc_fast")
        self.assertEqual(servers[6], "dc_landing")

        self.assertEqual(names[0], "🇺🇸 ✨️🏠❇️Fast美国_1_USAI_D+")
        self.assertEqual(names[1], "🇺🇸 🏠Fast美国_2_Lnd_D+")
        self.assertEqual(names[2], "🇺🇸 ❇️Fast美国_3_ISP_USAI_D+")
        self.assertEqual(names[3], "🇺🇸 Fast美国_4_ISP_Lnd_D+")
        self.assertEqual(names[4], "🇺🇸 Fast美国_5_ISP_Lnd")
        self.assertEqual(names[5], "🇺🇸 Fast美国_6_NF_D+")
        self.assertEqual(names[6], "🇺🇸 美国_7_Lnd")

    def test_clean_proxy_dict_normalizes_flow_and_strips_internal_fields(self):
        from core.renderer import clean_proxy_dict
        p = {
            "name": "🇺🇸 ✨️🏠❇️Fast美国_1_USAI_D+",
            "type": "vless",
            "server": "38.95.76.93",
            "port": 443,
            "flow": "xtls-rprx-vision-udp443",
            "is_residential": True,
            "is_iplc": False,
            "has_res_suffix": False,
            "_private_key": "secret",
            "dialer-proxy": "🛡️ Front前置"
        }
        cleaned = clean_proxy_dict(p)
        self.assertEqual(cleaned["flow"], "xtls-rprx-vision")
        self.assertNotIn("is_residential", cleaned)
        self.assertNotIn("is_iplc", cleaned)
        self.assertNotIn("has_res_suffix", cleaned)
        self.assertNotIn("_private_key", cleaned)
        self.assertEqual(cleaned["dialer-proxy"], "🛡️ Front前置")

    def test_reputation_orders_same_country_same_capability(self):
        def row(name, score):
            return {
                "proxy": {"name": name, "type": "vless", "server": name, "port": 443},
                "cc": "JP", "ip_reputation": {"score": score, "status": "observed"},
                "ai_supported": False, "youtube_passed": False, "shield_passed": False,
            }
        results = [row("low", 20), row("high", 90)]
        tag_and_rename_nodes(results, resort=True)
        self.assertIn("日本_1", results[0]["final_name"])
        self.assertIn("日本_2", results[1]["final_name"])
        self.assertEqual(results[0]["ip_reputation"]["score"], 90)

    def test_tagged_names_match_exported_order(self):
        def row(name, key=False, sparkle=False):
            return {"proxy": {"name": name, "type": "vless", "server": name, "port": 443},
                    "cc": "JP", "is_key": key, "ai_supported": sparkle,
                    "youtube_passed": sparkle, "shield_passed": sparkle}
        for resort in (False, True):
            results = [row("key", key=True), row("sparkle", sparkle=True)]
            tag_and_rename_nodes(results, resort=resort)
            cfg = render_clash_config([dict(r["proxy"]) for r in results])
            self.assertEqual([r["final_name"] for r in results], [p["name"] for p in cfg["proxies"]])
            self.assertEqual([r["slot"] for r in results], [1, 2])
        self.assertIn("✨", results[0]["final_name"])

    def test_pipeline_keeps_original_slots_and_fills_new_nodes(self):
        def row(name, cc, **caps):
            return {"proxy": {"name": name, "type": "vless", "server": name, "port": 443},
                    "cc": cc, "ai_supported": caps.get("ai", False), "is_landing": caps.get("landing", False),
                    "ip_reputation": {"score": caps.get("score"), "status": "observed" if caps.get("score") else "unknown"}}
        results = [
            row("🇯🇵 日本_3", "JP"),                      # 原节点、属地与服务未变：名称原样保留
            row("🇯🇵 ❇️日本_5_Lnd", "JP", ai=True, landing=True),
            row("raw-new-a", "JP"), row("raw-new-b", "JP", score=95),  # 新节点从 1 补空号
            row("🇸🇬 新加坡_2", "JP"),                     # 属地变化视为新节点
            row("🇯🇵 日本_7", "JP", ai=True),              # 服务变化：徽章更新，编号保留
        ]
        tag_and_rename_nodes(results)
        names = [r["final_name"] for r in results]
        self.assertEqual(names, ["🇯🇵 日本_1", "🇯🇵 ♥️日本_2", "🇯🇵 日本_3", "🇯🇵 日本_4",
                                 "🇯🇵 ❇️日本_7", "🇯🇵 ❇️日本_5_Lnd"])
        self.assertEqual([r["proxy"]["server"] for r in results][:4],
                         ["raw-new-a", "raw-new-b", "🇯🇵 日本_3", "🇸🇬 新加坡_2"])
        cfg = render_clash_config([dict(r["proxy"]) for r in results])
        self.assertEqual([p["name"] for p in cfg["proxies"]], names)

    def test_poisoned_node_never_gets_reputation_badge(self):
        results = [{
            "proxy": {"name": "raw", "type": "vless", "server": "1.1.1.1", "port": 443},
            "cc": "SG", "ip_reputation": {"score": 95, "status": "observed"},
            "geo_decision": {"poison_tag": "_⚠️CN"},
        }]
        tag_and_rename_nodes(results)
        cfg = render_clash_config([dict(r["proxy"]) for r in results])
        self.assertNotIn("♥", results[0]["final_name"])
        self.assertNotIn("♥", cfg["proxies"][0]["name"])

    def test_reputation_ranks_only_within_same_tags_then_numbers(self):
        def proxy(name, score=None):
            rep = {"score": score, "status": "observed"} if score is not None else {"score": None, "status": "unknown"}
            return {"name": name, "type": "vless", "server": name, "port": 443, "_ip_reputation": rep}
        proxies = [
            proxy("🇯🇵 Fast日本_1", 60), proxy("🇯🇵 Fast日本_2"), proxy("🇯🇵 Fast日本_3", 92),
            proxy("🇯🇵 Key日本_4", 10), proxy("🇯🇵 Fast日本_5", 85),
        ]
        from core.renderer import sort_nodes_by_region_and_landing
        rendered = sort_nodes_by_region_and_landing(proxies, resort=True)
        names = [p["name"] for p in rendered]
        # Key 不被 ♥️ 的 Fast 越过；同为 Fast 时 ♥️/高分在前、未知最后；位置定好后再连续编号
        self.assertEqual(names, ["🇯🇵 Key日本_1", "🇯🇵 ♥️Fast日本_2", "🇯🇵 ♥️Fast日本_3",
                                 "🇯🇵 Fast日本_4", "🇯🇵 Fast日本_5"])
        self.assertEqual([p["server"] for p in rendered],
                         ["🇯🇵 Key日本_4", "🇯🇵 Fast日本_3", "🇯🇵 Fast日本_5",
                          "🇯🇵 Fast日本_1", "🇯🇵 Fast日本_2"])

    def test_resort_heart_never_crosses_media_tags(self):
        from core.renderer import sort_nodes_by_region_and_landing
        proxies = [
            {"name": "🇯🇵 ♥️日本_1", "type": "vless", "server": "hq", "port": 443,
             "_ip_reputation": {"score": 95, "status": "observed"}},
            {"name": "🇯🇵 日本_2_D+", "type": "vless", "server": "dp", "port": 443},
            {"name": "🇯🇵 日本_3_NF", "type": "vless", "server": "nf", "port": 443},
        ]
        rendered = sort_nodes_by_region_and_landing(proxies, resort=True)
        # _NF > _D+ 是标签层级，♥️ 只在标签完全相同时优先；位置定好后再从 1 编号
        self.assertEqual([p["server"] for p in rendered], ["nf", "dp", "hq"])
        self.assertEqual([p["name"] for p in rendered],
                         ["🇯🇵 日本_1_NF", "🇯🇵 日本_2_D+", "🇯🇵 ♥️日本_3"])

    def test_resort_keeps_heart_decided_by_tagger(self):
        # 浏览器复测沿用已有 ♥️（is_high_quality=True），重排序重编号时不能被信誉字段重新判掉
        results = [{"raw_node": {"tag": "🇯🇵 ♥️日本_2"}, "orig_name": "🇯🇵 ♥️日本_2", "cc": "JP",
                    "is_landing": False, "is_high_quality": True,
                    "ip_reputation": {"score": 70, "status": "observed"}}]
        tag_and_rename_nodes(results, resort=True)
        self.assertEqual(results[0]["final_name"], "🇯🇵 ♥️日本_1")

    def test_measured_direct_node_drops_stale_landing_suffix(self):
        results = [{"proxy": {"name": "🇯🇵 日本_2_Lnd", "type": "vless", "server": "a", "port": 443},
                    "cc": "JP", "is_landing": False}]
        tag_and_rename_nodes(results)
        self.assertEqual(results[0]["final_name"], "🇯🇵 日本_2")

    def test_clash_to_singbox_conversion_contracts(self):
        from core.clash_to_singbox import clash_to_singbox, convert_clash_proxies

        hy2 = clash_to_singbox({
            "name": "hy2-range", "type": "hysteria2", "server": "hy2.example",
            "ports": "443,8443-8450", "password": "secret", "sni": "hy2.example"
        })
        self.assertEqual(hy2["server_ports"], ["443:443", "8443:8450"])
        self.assertNotIn("server_port", hy2)

        reality = clash_to_singbox({
            "name": "reality", "type": "vless", "server": "reality.example", "port": 443,
            "uuid": "00000000-0000-0000-0000-000000000001", "tls": True,
            "servername": "www.example.com",
            "reality-opts": {"public-key": "public", "short-id": "abcd"}
        })
        self.assertEqual(reality["tls"]["utls"], {"enabled": True, "fingerprint": "chrome"})
        self.assertEqual(reality["tls"]["reality"]["public_key"], "public")

        wireguard = clash_to_singbox({
            "name": "wg", "type": "wireguard", "server": "wg.example", "port": 51820,
            "ip": "10.0.0.2/32", "private-key": "private", "public-key": "public",
            "allowed-ips": ["0.0.0.0/0"]
        })
        self.assertEqual(wireguard["type"], "wireguard")
        self.assertEqual(wireguard["peers"][0]["address"], "wg.example")

        converted = convert_clash_proxies([
            {"name": "ok", "type": "http", "server": "proxy.example", "port": 8080},
            {"name": "bad", "type": "snell", "server": "snell.example", "port": 443}
        ])
        self.assertEqual([node["tag"] for node in converted["nodes"]], ["ok"])
        self.assertEqual(converted["skipped"], [("bad", "sing-box 不支持协议 snell")])

    def test_wireguard_endpoint_round_trips_to_clash(self):
        from core.renderer import convert_singbox_to_clash_yaml
        import tempfile
        import yaml

        endpoint = {
            "type": "wireguard", "tag": "wg", "address": ["10.0.0.2/32"],
            "private_key": "private",
            "peers": [{"address": "wg.example", "port": 51820,
                        "public_key": "public", "allowed_ips": ["0.0.0.0/0"]}]
        }
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out.yaml")
            convert_singbox_to_clash_yaml({"outbounds": [], "endpoints": [endpoint]}, output)
            with open(output, "r", encoding="utf-8") as stream:
                config = yaml.safe_load(stream)
        self.assertEqual(config["proxies"][0]["type"], "wireguard")
        self.assertEqual(config["proxies"][0]["name"], "wg")

    def test_yaml_input_is_converted_to_dual_output(self):
        import json
        import tempfile
        import convert_dual
        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "in.yaml")
            output_json = os.path.join(tmp, "out.json")
            output_yaml = os.path.join(tmp, "out.yaml")
            with open(source, "w", encoding="utf-8") as stream:
                yaml.safe_dump({"proxies": [
                    {"name": "ok", "type": "trojan", "server": "proxy.example",
                     "port": 443, "password": "secret", "network": "ws",
                     "ws-opts": {"path": "/ws", "headers": {"Host": "front.example"}}},
                    {"name": "bad", "type": "snell", "server": "snell.example", "port": 443}
                ]}, stream, allow_unicode=True)
            result = convert_dual.convert_file_to_dual(source, output_json, output_yaml)
            with open(output_json, "r", encoding="utf-8") as stream:
                json_config = json.load(stream)
            with open(output_yaml, "r", encoding="utf-8") as stream:
                yaml_config = yaml.safe_load(stream)
            self.assertEqual(result["skipped"], [("bad", "sing-box 不支持协议 snell")])
            self.assertIn("ok", {o["tag"] for o in json_config["outbounds"]})
            self.assertEqual(yaml_config["proxies"][0]["ws-opts"]["headers"]["Host"], "front.example")
            self.assertEqual(yaml_config["proxies"][0]["ws-opts"]["path"], "/ws")
            self.assertEqual(len(yaml_config["proxies"]), 1)

    def test_json_input_keeps_port_ranges_and_endpoints(self):
        import json
        import tempfile
        import convert_dual
        import yaml

        source_config = {
            "outbounds": [{
                "type": "hysteria2", "tag": "🇯🇵 日本_1", "server": "hy2.example",
                "server_ports": ["443:443", "8443:8450"], "password": "secret",
                "tls": {"enabled": True, "server_name": "hy2.example"}
            }],
            "endpoints": [{
                "type": "wireguard", "tag": "🇯🇵 日本_2", "address": ["10.0.0.2/32"],
                "private_key": "private",
                "peers": [{"address": "wg.example", "port": 51820,
                            "public_key": "public", "allowed_ips": ["0.0.0.0/0"]}]
            }]
        }
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "in.json")
            output_json = os.path.join(tmp, "out.json")
            output_yaml = os.path.join(tmp, "out.yaml")
            with open(source, "w", encoding="utf-8") as stream:
                json.dump(source_config, stream)
            convert_dual.convert_file_to_dual(source, output_json, output_yaml)
            with open(output_json, "r", encoding="utf-8") as stream:
                result_json = json.load(stream)
            with open(output_yaml, "r", encoding="utf-8") as stream:
                result_yaml = yaml.safe_load(stream)
        hy2 = next(node for node in result_json["outbounds"] if node.get("tag") == "🇯🇵 日本_1")
        self.assertEqual(hy2["server_ports"], ["443:443", "8443:8450"])
        self.assertNotIn("server_port", hy2)
        self.assertEqual(result_json["endpoints"][0]["type"], "wireguard")
        self.assertIn("wireguard", {node["type"] for node in result_yaml["proxies"]})

    def test_singbox_export_chains_landing_through_front(self):
        from core.singbox_runner import make_standard_singbox_config
        nodes = [
            {"type": "trojan", "tag": "🇯🇵 Key日本_1", "server": "a.example", "server_port": 443,
             "password": "a", "detour": "missing-anchor"},
            {"type": "trojan", "tag": "🇺🇸 美国_1_Lnd", "server": "b.example", "server_port": 443,
             "password": "b", "detour": "missing-anchor"},
        ]
        cfg = make_standard_singbox_config(nodes, [n["tag"] for n in nodes], [])
        by_tag = {o["tag"]: o for o in cfg["outbounds"]}
        self.assertNotIn("detour", by_tag["🇯🇵 Key日本_1"])
        self.assertEqual(by_tag["🇺🇸 美国_1_Lnd"]["detour"], "🛡️ Front前置")
        self.assertNotIn("🇺🇸 美国_1_Lnd", by_tag["🛡️ Front前置"]["outbounds"])

    def test_convert_dual_rejects_yaml_instead_of_empty_json(self):
        import tempfile
        import convert_dual
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in.yaml")
            with open(src, "w", encoding="utf-8") as f:
                f.write("proxies: []\n")
            with self.assertRaises(ValueError):
                convert_dual.convert_file_to_dual(src, output_json=os.path.join(tmp, "out.json"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "out.json")))

            src_json = os.path.join(tmp, "in.json")
            with open(src_json, "w", encoding="utf-8") as f:
                f.write('{"outbounds": []}')
            # 默认输出名与输入同名时拒绝就地覆盖
            with self.assertRaises(ValueError):
                convert_dual.convert_file_to_dual(src_json)

    def test_shield_requires_complete_resolved_observations(self):
        from core.shield_probe import SHIELD_TARGETS, shield_passed
        # 验证 claude 目标 URL 已更新为 https://claude.ai/，anthropic 目标保留为 https://www.anthropic.com/
        claude_target = next(t for t in SHIELD_TARGETS if t["name"] == "claude")
        self.assertEqual(claude_target["url"], "https://claude.ai/")
        anthropic_target = next(t for t in SHIELD_TARGETS if t["name"] == "anthropic")
        self.assertEqual(anthropic_target["url"], "https://www.anthropic.com/")

        names = [t["name"] for t in SHIELD_TARGETS]
        # names 顺序: cloudflare, chatgpt, anthropic, gemini, claude

        def rows(*statuses):
            return {n: {"status": s} for n, s in zip(names, statuses)}

        # 1. 核心目标 (cloudflare 或 claude/anthropic) 过盾 + 至少另一站过盾 -> True
        self.assertTrue(shield_passed(rows("passed", "blocked", "blocked", "blocked", "passed")))       # cloudflare + claude 过盾
        self.assertTrue(shield_passed(rows("passed", "auto_passed", "blocked", "blocked", "blocked")))  # cloudflare + chatgpt 过盾
        self.assertTrue(shield_passed(rows("passed", "blocked", "passed", "blocked", "blocked")))       # cloudflare + anthropic 过盾
        self.assertTrue(shield_passed(rows("blocked", "blocked", "passed", "auto_passed", "blocked")))  # anthropic + gemini 过盾
        self.assertTrue(shield_passed(rows("passed", "passed", "passed", "passed", "passed")))          # 全过盾

        # 2. 仅有 1 站过盾 (哪怕是 claude 或 cloudflare) -> False (必须至少 2 站通过)
        self.assertFalse(shield_passed(rows("passed", "blocked", "blocked", "blocked", "blocked")))
        self.assertFalse(shield_passed(rows("blocked", "blocked", "blocked", "blocked", "passed")))
        self.assertFalse(shield_passed(rows("unknown", "challenge", "blocked", "unknown", "passed")))

        # 3. 核心盾标 (cloudflare, claude, anthropic) 均未过盾 -> False
        self.assertFalse(shield_passed(rows("blocked", "passed", "blocked", "passed", "blocked")))      # 仅 chatgpt + gemini，无核心盾标通过

        # 4. 未观测或空字典 -> False
        self.assertFalse(shield_passed(rows("unknown", "unknown", "unknown", "unknown", "unknown")))
        self.assertFalse(shield_passed({}))

    def test_renderer(self):
        template = load_template()
        self.assertIn("rules", template)
        self.assertIn("dns", template)

        mock_proxies = [
            {"name": "🇭🇰 香港_1", "type": "vless", "server": "1.1.1.1", "port": 443},
            {"name": "🇺🇸 ❇️✨️美国_1_USAI_NF_D+", "type": "vmess", "server": "2.2.2.2", "port": 443, "dialer-proxy": "🛡️ Front前置"},
            {"name": "🇸🇬 ❇️新加坡_1_Lnd", "type": "trojan", "server": "3.3.3.3", "port": 443}
        ]

        cfg = render_clash_config(mock_proxies)
        self.assertEqual(len(cfg["proxies"]), 3)

        # 验证落地节点自动绑定 dialer-proxy
        for p in cfg["proxies"]:
            if "_USAI" in p["name"] or "_Lnd" in p["name"]:
                self.assertEqual(p.get("dialer-proxy"), "🛡️ Front前置")
            else:
                self.assertNotIn("dialer-proxy", p)

        # 验证无 dialer-proxy / _Lnd 的直连 _USAI / _GOAI 重载渲染后保持直连不误注入 dialer-proxy
        direct_usai_cfg = render_clash_config([
            {"name": "🇺🇸 ❇️美国_1_USAI", "type": "vmess", "server": "2.2.2.2", "port": 443},
            {"name": "🇲🇽 ❇️墨西哥_1_GOAI", "type": "vmess", "server": "4.4.4.4", "port": 443},
        ])
        for p in direct_usai_cfg["proxies"]:
            self.assertNotIn("dialer-proxy", p)

        # 验证必需的核心策略组均已生成
        group_names = {g["name"] for g in cfg["proxy-groups"]}
        required = [
            "🛡️ Front前置", "⚡ Fast自动选择", "🌏️ 节点选择", "🚀 自动选择",
            "🔄 手动切换", "🔀 AI 服务", "🇺🇸 Google", "✅ 解锁USAI",
            "✅ 解锁 AI", "🎬 国际流媒体", "🎥 奈飞解锁", "✨ 解锁Disney+", "🔒️ 落地节点"
        ]
        for req in required:
            self.assertIn(req, group_names, f"缺少策略组: {req}")

    def test_singbox_format_and_sparkle(self):
        import probe_singbox
        name = probe_singbox.format_node_name(
            cc="US", slot=1, city="洛杉矶", ai_supported=True,
            comprehensive_sparkle=True, is_fast=True, is_landing=True,
            is_usai=True, media_details={"nf": True, "dp": True}
        )
        self.assertEqual(name, "🇺🇸 ✨️❇️Fast美国_洛杉矶_1_USAI_NF_D+")

    def test_convert_singbox_to_clash_yaml(self):
        from core.renderer import convert_singbox_to_clash_yaml
        import tempfile
        import yaml

        mock_sb = {
            "outbounds": [
                {
                    "type": "vless",
                    "tag": "🇺🇸 ❇️✨️美国_1_NF",
                    "server": "1.2.3.4",
                    "server_port": 443,
                    "uuid": "01234567-89ab-cdef-0123-456789abcdef"
                },
                {
                    "type": "vmess",
                    "tag": "🇭🇰 香港_1_Lnd",
                    "server": "5.6.7.8",
                    "server_port": 443,
                    "uuid": "01234567-89ab-cdef-0123-456789abcdef"
                }
            ]
        }

        with tempfile.NamedTemporaryFile(suffix=".yaml", delete=False) as tf:
            tmp_yaml = tf.name

        try:
            convert_singbox_to_clash_yaml(mock_sb, tmp_yaml)
            with open(tmp_yaml, "r", encoding="utf-8") as f:
                clash_cfg = yaml.safe_load(f)

            self.assertIn("proxies", clash_cfg)
            self.assertEqual(len(clash_cfg["proxies"]), 2)
            group_names = {g["name"] for g in clash_cfg["proxy-groups"]}
            self.assertIn("✨️ 综合全通", group_names)
            self.assertIn("🛡️ Front前置", group_names)
        finally:
            if os.path.exists(tmp_yaml):
                os.remove(tmp_yaml)

    def test_singbox_modern_dns_and_node_sorting(self):
        from core.singbox_runner import make_standard_singbox_config, export_singbox_json, find_singbox_bin
        import tempfile
        import json

        proxies = [
            {"tag": "🇭🇰 香港_1_Lnd", "type": "vless", "server": "1.1.1.1", "server_port": 443},
            {"tag": "🇺🇸 ❇️✨️美国_8_NF_D+", "type": "vmess", "server": "2.2.2.2", "server_port": 443},
            {"tag": "🇯🇵 日本_1_D+", "type": "trojan", "server": "3.3.3.3", "server_port": 443}
        ]
        results = [
            {"final_name": p["tag"], "raw_node": p, "is_landing": ("_Lnd" in p["tag"])}
            for p in proxies
        ]

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tmp_json = tf.name

        try:
            exp_res = export_singbox_json({}, results, tmp_json)
            if find_singbox_bin():
                self.assertTrue(exp_res["check_ok"])
            else:
                self.assertFalse(exp_res["check_ok"])
                self.assertIn("未检测到", exp_res["check_msg"])

            with open(tmp_json, "r", encoding="utf-8") as f:
                sb_cfg = json.load(f)

            # 1. 验证 DNS 结构完全符合 1.12+/1.14+ 强类型规范 (无 address 废弃语法，具备 type: https/udp/local，直连/本地无冗余 detour)
            dns_servers = sb_cfg["dns"]["servers"]
            types = {s["tag"]: s.get("type") for s in dns_servers}
            self.assertEqual(types["dns_proxy"], "https")
            self.assertEqual(types["dns_direct"], "udp")
            self.assertEqual(types["dns_local"], "local")
            self.assertNotIn("dns_block", types)
            for s in dns_servers:
                self.assertNotIn("address", s, f"DNS 服务器 {s['tag']} 不应包含废弃的 address 字段")
                if s["tag"] in ("dns_direct", "dns_local"):
                    self.assertNotIn("detour", s, f"DNS 服务器 {s['tag']} 不应指向空 direct 出站")

            # 2. 验证 inbounds[0] 不含废弃的 sniff 字段 (符合 1.13+ 规范)
            for ib in sb_cfg["inbounds"]:
                self.assertNotIn("sniff", ib, "inbounds 不应包含废弃的 sniff 字段")

            # 3. 验证 outbounds 不含废弃的 dns 特殊出站 (符合 1.13+ 规范，DNS 使用 hijack-dns 规则劫持)
            out_types = {o.get("type") for o in sb_cfg["outbounds"]}
            self.assertNotIn("dns", out_types, "outbounds 不应包含废弃的 dns 出站")

            # 3.1 验证策略组完全同步 Clash/Mihomo 17 个标准策略组
            group_tags = {o.get("tag") for o in sb_cfg["outbounds"] if o.get("type") in ("selector", "urltest")}
            expected_groups = [
                "🛡️ Front前置", "⚡ Fast自动选择", "🌏️ 节点选择", "🚀 自动选择", "🔄 手动切换",
                "✨️ 综合全通", "🔀 AI 服务", "🇺🇸 Google", "✅ 解锁 AI", "✅ 解锁USAI",
                "🇺🇸 美国节点", "🎬 国际流媒体", "🎥 奈飞解锁", "✨ 解锁Disney+",
                "🔒️ 落地节点", "⛔️ 拦截广告", "↪️ 漏网之鱼"
            ]
            for eg in expected_groups:
                self.assertIn(eg, group_tags, f"sing-box 配置应包含与 YAML 一致的策略组: {eg}")

            # 4. 验证 route.rules 包含 action: sniff 与 action: hijack-dns
            rule_actions = [r.get("action") for r in sb_cfg["route"]["rules"] if "action" in r]
            self.assertIn("sniff", rule_actions)
            self.assertIn("hijack-dns", rule_actions)

            # 5. 验证 1.14+ 现代 http_clients 替代旧版 download_detour
            self.assertIn("http_clients", sb_cfg)
            self.assertEqual(sb_cfg["route"]["default_http_client"], "direct-client")
            rule_sets = sb_cfg["route"]["rule_set"]
            for rs in rule_sets:
                self.assertNotIn("download_detour", rs, "1.14+ 规则集不应包含已废弃的 download_detour")
            self.assertEqual(sb_cfg["route"]["default_domain_resolver"], "dns_direct")

            # 6. 验证地区分组与落地节点规则：同地区落地排最后；若全节点首位地区仅有单个落地节点，则挪至下一个地区后面；
            #    导出不重排编号，名称原样保留（重编号只在打标阶段 resort=True 时发生）
            raw_outbounds = [o["tag"] for o in sb_cfg["outbounds"] if o["type"] not in ("selector", "urltest", "direct", "block", "dns")]
            self.assertEqual(raw_outbounds[0], "🇯🇵 日本_1_D+")
            self.assertEqual(raw_outbounds[1], "🇭🇰 香港_1_Lnd")
            self.assertEqual(raw_outbounds[2], "🇺🇸 ❇️✨️美国_8_NF_D+")
        finally:
            if os.path.exists(tmp_json):
                os.remove(tmp_json)

    def test_usai_direct_and_landing_sorting(self):
        """验证带有 USAI 后缀但实测直连的节点正常排序不沉底，仅真正需前置的落地节点才沉底并注入 dialer-proxy。"""
        from core.renderer import sort_nodes_by_region_and_landing, render_clash_config

        nodes = [
            {"name": "🇺🇸 ❇️Fast美国_1_NF_D+", "type": "vmess", "server": "1.1.1.1", "port": 443, "path": "direct", "is_landing": False},
            {"name": "🇺🇸 ❇️Fast美国_2_USAI_NF_D+", "type": "vmess", "server": "2.2.2.2", "port": 443, "path": "direct", "is_landing": False},
            {"name": "🇺🇸 ❇️Fast美国_3_USAI_NF_D+", "type": "vmess", "server": "3.3.3.3", "port": 443, "path": "front", "is_landing": True},
            {"name": "🇺🇸 美国_4_Lnd", "type": "vmess", "server": "4.4.4.4", "port": 443, "path": "front", "is_landing": True},
        ]

        sorted_nodes = sort_nodes_by_region_and_landing(nodes, resort=True)
        sorted_names = [n["name"] for n in sorted_nodes]

        # 1. 验证直连 USAI 节点在主排序池中正常排位，排在普通落地节点之前
        self.assertEqual(sorted_names[0], "🇺🇸 ❇️Fast美国_1_NF_D+")
        self.assertEqual(sorted_names[1], "🇺🇸 ❇️Fast美国_2_USAI_NF_D+")
        self.assertEqual(sorted_names[2], "🇺🇸 ❇️Fast美国_3_USAI_NF_D+")
        self.assertEqual(sorted_names[3], "🇺🇸 美国_4_Lnd")

        # 2. 验证渲染配置时，直连 USAI 节点不注入 dialer-proxy，仅真正落地节点注入
        cfg = render_clash_config(sorted_nodes)
        p_by_name = {p["name"]: p for p in cfg["proxies"]}

        self.assertNotIn("dialer-proxy", p_by_name["🇺🇸 ❇️Fast美国_1_NF_D+"])
        self.assertNotIn("dialer-proxy", p_by_name["🇺🇸 ❇️Fast美国_2_USAI_NF_D+"])
        self.assertEqual(p_by_name["🇺🇸 ❇️Fast美国_3_USAI_NF_D+"].get("dialer-proxy"), "🛡️ Front前置")
        self.assertEqual(p_by_name["🇺🇸 美国_4_Lnd"].get("dialer-proxy"), "🛡️ Front前置")

        # 3. 验证 USAI 策略组包含所有 USAI 节点 (直连与落地均可进 USAI 组)
        groups = {g["name"]: g for g in cfg["proxy-groups"]}
        usai_group = groups["✅ 解锁USAI"]["proxies"]
        self.assertIn("🇺🇸 ❇️Fast美国_2_USAI_NF_D+", usai_group)
        self.assertIn("🇺🇸 ❇️Fast美国_3_USAI_NF_D+", usai_group)

    def test_cf_mitigated_moved_from_sparkle_to_heart(self):
        """
        验证用户准则：
        1. ✨️ 移除无 cf-mitigated 的限制：当满足 AI五大全通 + Groq解锁 + YouTube免登 + WAF Shield >= 85 (4站直通)，
           即使存在 cf-mitigated 硬拦截，依然获得 ✨️。
        2. ♥️ 加上无 cf-mitigated 的限制：当存在 cf-mitigated 硬拦截时，即使信誉分 >= 80 也剥夺 ♥️；
           若为 Level 1 原生家宽，剥夺 🏠 并降级为 _ISP；
        3. 当不存在 cf-mitigated 且信誉分 >= 80 时，正常获得 ♥️（或 Level 1 获得 🏠）。
        """
        from core.tagger import tag_and_rename_nodes

        batch = [
            # 节点 1: 机房节点，高信誉 (85分)，全通能力，但触发了 cf-mitigated
            {
                "proxy": {"name": "机房全通带CF拦截", "type": "vless", "server": "1.1.1.1", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "groq_passed": True,
                "youtube_passed": True,
                "loss_rate": 0.0,
                "shield_details": {
                    "waf_shield_score": 88,
                    "sparkle_badge": True,
                    "any_cf_mitigated": True,
                    "waf_evaluation": {
                        "waf_shield_score": 88,
                        "any_cf_mitigated": True,
                        "probes": {
                            "cf_strict_trace": {"level": "BLOCKED", "cf_mitigated": True, "score": 8}
                        }
                    }
                },
                "ip_reputation": {"score": 85, "status": "observed"}
            },
            # 节点 2: Level 1 原生家宽，高信誉 (90分)，触发了 cf-mitigated
            {
                "proxy": {"name": "家宽带CF拦截", "type": "trojan", "server": "2.2.2.2", "port": 443},
                "cc": "TW",
                "residential_level": "Level 1: True Residential",
                "shield_details": {
                    "any_cf_mitigated": True
                },
                "ip_reputation": {"score": 90, "status": "observed"}
            },
            # 节点 3: 机房节点，高信誉 (85分)，无 CF 拦截，全通能力
            {
                "proxy": {"name": "机房全通无CF拦截", "type": "vless", "server": "3.3.3.3", "port": 443},
                "cc": "SG",
                "ai_supported": True,
                "groq_passed": True,
                "youtube_passed": True,
                "loss_rate": 0.0,
                "shield_details": {
                    "waf_shield_score": 95,
                    "sparkle_badge": True,
                    "any_cf_mitigated": False,
                    "waf_evaluation": {
                        "waf_shield_score": 95,
                        "any_cf_mitigated": False,
                        "probes": {
                            "cf_strict_trace": {"level": "PASS", "cf_mitigated": False, "score": 20}
                        }
                    }
                },
                "ip_reputation": {"score": 85, "status": "observed"}
            },
            # 节点 4: Level 1 原生家宽，高信誉 (90分)，无 CF 拦截
            {
                "proxy": {"name": "家宽无CF拦截", "type": "trojan", "server": "4.4.4.4", "port": 443},
                "cc": "JP",
                "residential_level": "Level 1: True Residential",
                "shield_details": {
                    "any_cf_mitigated": False
                },
                "ip_reputation": {"score": 90, "status": "observed"}
            }
        ]

        tag_and_rename_nodes(batch)
        by_cc = {r["cc"]: r for r in batch}

        # 节点 1 检验 (US): 带有 ✨️ 和 ❇️，但绝无 ♥️
        r1 = by_cc["US"]
        self.assertFalse(r1["is_high_quality"])
        self.assertTrue(r1["comprehensive_sparkle"])
        self.assertIn("✨️", r1["final_name"])
        self.assertNotIn("♥️", r1["final_name"])

        # 节点 2 检验 (TW): Level 1 家宽有 cf-mitigated -> is_high_quality 为 False，剥夺 🏠，降级为 _ISP
        r2 = by_cc["TW"]
        self.assertFalse(r2["is_high_quality"])
        self.assertFalse(r2["is_residential"])
        self.assertTrue(r2["has_res_suffix"])
        self.assertNotIn("🏠", r2["final_name"])
        self.assertIn("_ISP", r2["final_name"])

        # 节点 3 检验 (SG): 无 cf-mitigated，既有 ✨️ 又有 ♥️
        r3 = by_cc["SG"]
        self.assertTrue(r3["is_high_quality"])
        self.assertTrue(r3["comprehensive_sparkle"])
        self.assertIn("✨️", r3["final_name"])
        self.assertIn("♥️", r3["final_name"])

        # 节点 4 检验 (JP): 无 cf-mitigated，Level 1 正常获得 🏠
        r4 = by_cc["JP"]
        self.assertTrue(r4["is_high_quality"])
        self.assertTrue(r4["is_residential"])
        self.assertIn("🏠", r4["final_name"])
        self.assertNotIn("_ISP", r4["final_name"])

    def test_inconsistent_ip_region_ranks_lower_than_uniform_region_nodes(self):
        """
        所有IP地区判定中出现不一致性的，排序权重都要低一些：
        比如谷歌的IP区域跟其他的不一样是以谷歌为准的，但该节点的排序权重要在获得统一IP区域认定的节点之后
        （不论其服务测试能力如何，统一认定节点严格优先于存在分歧的节点）。
        """
        from core.egress_geo import is_ip_region_inconsistent
        from core.renderer import sort_nodes_by_region_and_landing
        from core.tagger import tag_and_rename_nodes

        # 1. 基础判断逻辑校验
        consistent_row = {
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False, "basis": "gemini_page"
            }
        }
        self.assertFalse(is_ip_region_inconsistent(consistent_row))

        # 谷歌判定为 US，但 GeoIP 判定为 JP（以谷歌为准兜底定国为 US）
        inconsistent_google_fallback = {
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "JP", "conflict": True,
                "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict",
                "is_inconsistent": True
            }
        }
        self.assertTrue(is_ip_region_inconsistent(inconsistent_google_fallback))

        # 2. 排序权重校验（resort=True 下不论服务测试能力如何，统一认定优先）
        # 节点 A: 获得统一认定，但能力较弱（仅 Fast，无全通，无 Key）
        node_uniform_fast = {
            "name": "🇺🇸 Fast美国_1",
            "server": "node_uniform_fast",
            "type": "vless",
            "is_fast": True,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False
            }
        }
        # 节点 B: 谷歌与数据库冲突（以谷歌为准），但服务测试能力极强（✨️ 综合全通 + Key 优质跳板 + ❇️ AI）
        node_inconsistent_sparkle_key = {
            "name": "🇺🇸 ✨️❇️Key美国_2",
            "server": "node_inconsistent_sparkle_key",
            "type": "vless",
            "_is_key": True,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "JP", "conflict": True,
                "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict"
            }
        }
        # 节点 C: 谷歌与数据库冲突（以谷歌为准），家宽 🏠 节点
        node_inconsistent_home = {
            "name": "🇺🇸 🏠美国_3",
            "server": "node_inconsistent_home",
            "type": "vless",
            "is_residential": True,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "KR", "conflict": True,
                "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict"
            }
        }
        # 节点 D: 获得统一认定，普通机房节点无任何能力标签
        node_uniform_plain = {
            "name": "🇺🇸 美国_4",
            "server": "node_uniform_plain",
            "type": "vless",
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False
            }
        }
        # 节点 E: 谷歌与数据库冲突（以谷歌为准），普通 Fast 节点
        node_inconsistent_fast = {
            "name": "🇺🇸 Fast美国_5",
            "server": "node_inconsistent_fast",
            "type": "vless",
            "is_fast": True,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "TW", "conflict": True,
                "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict"
            }
        }

        # 混合输入，检验重排序结果
        batch = [node_inconsistent_sparkle_key, node_inconsistent_home, node_uniform_plain, node_inconsistent_fast, node_uniform_fast]
        rendered = sort_nodes_by_region_and_landing(batch, resort=True)

        # 统一认定组：node_uniform_fast (Fast 优于 plain) > node_uniform_plain
        # 不一致组：node_inconsistent_sparkle_key (✨️Key 优于 🏠 优于 Fast) > node_inconsistent_home > node_inconsistent_fast
        # 统一认定组的所有节点必须排在不一致组的所有节点之前！
        server_order = [p["server"] for p in rendered]
        self.assertEqual(server_order, [
            "node_uniform_fast",
            "node_uniform_plain",
            "node_inconsistent_sparkle_key",
            "node_inconsistent_home",
            "node_inconsistent_fast"
        ])
        names = [p["name"] for p in rendered]
        self.assertEqual(names, [
            "🇺🇸 Fast美国_1",
            "🇺🇸 美国_2",
            "🇺🇸 ✨️❇️Key美国_3",
            "🇺🇸 🏠美国_4",
            "🇺🇸 Fast美国_5"
        ])

        # 3. 在 tag_and_rename_nodes 补空号场景下：统一认定的新节点优先分配较小空号
        r_inc = {
            "proxy": {"name": "raw_inc", "type": "vless", "server": "inc", "port": 443},
            "cc": "US",
            "ai_supported": True,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "HK", "conflict": True,
                "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict"
            }
        }
        r_uni = {
            "proxy": {"name": "raw_uni", "type": "vless", "server": "uni", "port": 443},
            "cc": "US",
            "ai_supported": False,
            "geo_decision": {
                "cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False
            }
        }
        # 将不一致节点放在前面输入，验证是否仍能正确把较小编号分配给统一认定节点
        results = [r_inc, r_uni]
        tag_and_rename_nodes(results, resort=False)
        self.assertEqual(r_uni["assigned_slot"], 1)
        self.assertEqual(r_inc["assigned_slot"], 2)
        self.assertIn("美国_1", r_uni["final_name"])
        self.assertIn("美国_2", r_inc["final_name"])
        # 最终归属美国且具备 AI 能力的分歧节点仍授予 _USAI（不替换为 _GOAI）
        self.assertIn("_USAI", r_inc["final_name"])
        self.assertNotIn("_GOAI", r_inc["final_name"])
        self.assertTrue(r_inc["is_usai"])
        self.assertFalse(r_inc["is_goai"])

    def test_usai_denied_and_goai_granted_for_inconsistent_google_us_nodes(self):
        """
        验证用户准则：
        1. IP 属地没有统一认定的都不能授予“USAI”后缀；
        2. 只有谷歌认定的美国 IP 一律授予“GOAI”后缀（替换之前的“USAI”）；
        3. 属地统一认定的美国 AI 节点正常授予“USAI”；
        4. 配置渲染时，GOAI 节点进【✅ 解锁 AI】策略组，不进【✅ 解锁USAI】策略组；
        5. 直连 GOAI 节点不沉底且不注入 dialer-proxy，落地 GOAI 节点沉底并注入 dialer-proxy。
        """
        from core.tagger import format_node_name, tag_and_rename_nodes
        from core.renderer import sort_nodes_by_region_and_landing, render_clash_config

        # 1. 命名格式函数 format_node_name 单元验证
        name_uniform = format_node_name(cc="US", slot=1, ai_supported=True, is_usai=True, is_goai=False)
        self.assertEqual(name_uniform, "🇺🇸 ❇️美国_1_USAI")

        name_goai_direct = format_node_name(cc="US", slot=2, ai_supported=True, is_usai=False, is_goai=True, is_landing=False)
        self.assertEqual(name_goai_direct, "🇺🇸 ❇️美国_2_GOAI")

        name_goai_landing = format_node_name(cc="US", slot=3, ai_supported=True, is_usai=False, is_goai=True, is_landing=True)
        self.assertEqual(name_goai_landing, "🇺🇸 ❇️美国_3_GOAI")

        name_non_ai_landing = format_node_name(cc="US", slot=4, ai_supported=False, is_usai=False, is_goai=False, is_landing=True)
        self.assertEqual(name_non_ai_landing, "🇺🇸 美国_4_Lnd")

        # 2. 批量流水线打标 tag_and_rename_nodes 验证
        batch = [
            # 统一认定美国 AI 节点
            {
                "proxy": {"name": "old_uniform_usai", "type": "vmess", "server": "1.1.1.1", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "geo_decision": {"cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False}
            },
            # 仅谷歌认定美国 AI 节点（存在属地分歧） -> 必须授予 GOAI，严禁授予 USAI
            {
                "proxy": {"name": "old_inconsistent_us", "type": "vmess", "server": "2.2.2.2", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "geo_decision": {
                    "cc": "US", "google_cc": "US", "geoip_cc": "HK", "conflict": True,
                    "basis": "google_fallback_gemini", "unknown_basis": "google_geoip_conflict"
                }
            },
            # 原名字带有 _USAI 的旧节点，但本次实测发现属地不一致 -> 必须替换为 _GOAI
            {
                "proxy": {"name": "🇺🇸 ❇️美国_9_USAI_NF", "type": "vmess", "server": "3.3.3.3", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "media_details": {"nf": True},
                "is_geo_inconsistent": True
            },
            # 误标 _GUI 的旧节点 -> 自动纠错规范化为 _GOAI
            {
                "proxy": {"name": "🇺🇸 ❇️美国_10_GUI", "type": "vmess", "server": "4.4.4.4", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "is_geo_inconsistent": True
            },
            # 属地不一致且 Google 认为美国，但无 AI 能力 -> 绝不给予 GOAI 亦不给予 USAI
            {
                "proxy": {"name": "old_inconsistent_no_ai", "type": "vmess", "server": "5.5.5.5", "port": 443},
                "cc": "US",
                "ai_supported": False,
                "geo_decision": {
                    "cc": "US", "google_cc": "US", "geoip_cc": "HK", "conflict": True
                }
            },
            # 属地不一致且有 AI 能力，但 Google 认定的不是美国 (Google=HK, GeoIP=US) -> 绝不给予 GOAI 亦不给予 USAI
            {
                "proxy": {"name": "old_inconsistent_google_hk", "type": "vmess", "server": "6.6.6.6", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "geo_decision": {
                    "cc": "US", "google_cc": "HK", "geoip_cc": "US", "conflict": True
                }
            }
        ]

        tag_and_rename_nodes(batch, resort=False)
        by_srv = {r["proxy"]["server"]: r for r in batch}
        uniform_node = by_srv["1.1.1.1"]
        inconsistent_node = by_srv["2.2.2.2"]
        replaced_node = by_srv["3.3.3.3"]
        gui_fixed_node = by_srv["4.4.4.4"]
        no_ai_node = by_srv["5.5.5.5"]
        google_hk_node = by_srv["6.6.6.6"]

        # 统一认定节点验证
        self.assertTrue(uniform_node["is_usai"])
        self.assertFalse(uniform_node["is_goai"])
        self.assertIn("_USAI", uniform_node["final_name"])
        self.assertNotIn("_GOAI", uniform_node["final_name"])

        # 最终归属美国且具备 AI 能力的分歧节点 -> 仍授予 _USAI，不用 _GOAI 替代
        self.assertTrue(inconsistent_node["is_usai"])
        self.assertFalse(inconsistent_node["is_goai"])
        self.assertIn("_USAI", inconsistent_node["final_name"])
        self.assertNotIn("_GOAI", inconsistent_node["final_name"])

        # 旧 _USAI 节点且最终归属美国 -> 保留 _USAI
        self.assertTrue(replaced_node["is_usai"])
        self.assertFalse(replaced_node["is_goai"])
        self.assertIn("_USAI", replaced_node["final_name"])
        self.assertNotIn("_GOAI", replaced_node["final_name"])
        self.assertIn("_NF", replaced_node["final_name"])

        # 旧 _GUI 节点且最终归属美国 -> 规范化为 _USAI
        self.assertTrue(gui_fixed_node["is_usai"])
        self.assertFalse(gui_fixed_node["is_goai"])
        self.assertNotIn("_GUI", gui_fixed_node["final_name"])
        self.assertIn("_USAI", gui_fixed_node["final_name"])

        # 无 AI 能力节点验证：不具备原 USAI 能力，绝不授予 GOAI，也不授予 USAI
        self.assertFalse(no_ai_node["is_usai"])
        self.assertFalse(no_ai_node["is_goai"])
        self.assertNotIn("_USAI", no_ai_node["final_name"])
        self.assertNotIn("_GOAI", no_ai_node["final_name"])

        # 非 Google 认定美国节点但最终归属美国且有 AI 能力 -> 授予 _USAI
        self.assertTrue(google_hk_node["is_usai"])
        self.assertFalse(google_hk_node["is_goai"])
        self.assertIn("_USAI", google_hk_node["final_name"])
        self.assertNotIn("_GOAI", google_hk_node["final_name"])

        # 3. 排序与策略组渲染验证
        render_batch = [
            {"name": "🇺🇸 ❇️美国_1_USAI", "type": "vmess", "server": "1.1.1.1", "port": 443, "path": "direct", "is_landing": False},
            {"name": "🇺🇸 ❇️美国_2_GOAI", "type": "vmess", "server": "2.2.2.2", "port": 443, "path": "direct", "is_landing": False, "is_geo_inconsistent": True},
            {"name": "🇺🇸 ❇️美国_3_GOAI", "type": "vmess", "server": "3.3.3.3", "port": 443, "path": "front", "is_landing": True, "is_geo_inconsistent": True},
            {"name": "🇲🇽 ❇️墨西哥_1_GOAI", "type": "vmess", "server": "4.4.4.4", "port": 443, "path": "direct", "is_landing": False, "is_geo_inconsistent": True},
        ]

        sorted_nodes = sort_nodes_by_region_and_landing(render_batch, resort=True)
        sorted_names = [n["name"] for n in sorted_nodes]

        # 最终归属美国的 _GOAI 规范化为 _USAI；非美 _GOAI 保持 _GOAI
        self.assertEqual(sorted_names[0], "🇺🇸 ❇️美国_1_USAI")
        self.assertEqual(sorted_names[1], "🇺🇸 ❇️美国_2_USAI")
        self.assertEqual(sorted_names[2], "🇺🇸 ❇️美国_3_USAI")
        self.assertEqual(sorted_names[3], "🇲🇽 ❇️墨西哥_1_GOAI")

        cfg = render_clash_config(sorted_nodes)
        p_by_name = {p["name"]: p for p in cfg["proxies"]}

        # 直连 USAI/GOAI 不注入 dialer-proxy，落地 USAI 注入 dialer-proxy
        self.assertNotIn("dialer-proxy", p_by_name["🇺🇸 ❇️美国_1_USAI"])
        self.assertNotIn("dialer-proxy", p_by_name["🇺🇸 ❇️美国_2_USAI"])
        self.assertEqual(p_by_name["🇺🇸 ❇️美国_3_USAI"].get("dialer-proxy"), "🛡️ Front前置")
        self.assertNotIn("dialer-proxy", p_by_name["🇲🇽 ❇️墨西哥_1_GOAI"])

        # 策略组校验:
        # 【✅ 解锁 AI】包含 USAI 和 GOAI 节点 (均有 ❇️)
        # 【✅ 解锁USAI】包含最终归属美国的 _USAI 节点，不包含非美 _GOAI 节点
        groups = {g["name"]: g for g in cfg["proxy-groups"]}
        ai_proxies = groups["✅ 解锁 AI"]["proxies"]
        usai_proxies = groups["✅ 解锁USAI"]["proxies"]
        us_proxies = groups["🇺🇸 美国节点"]["proxies"]

        self.assertIn("🇺🇸 ❇️美国_1_USAI", ai_proxies)
        self.assertIn("🇺🇸 ❇️美国_2_USAI", ai_proxies)
        self.assertIn("🇺🇸 ❇️美国_3_USAI", ai_proxies)
        self.assertIn("🇲🇽 ❇️墨西哥_1_GOAI", ai_proxies)

        self.assertIn("🇺🇸 ❇️美国_1_USAI", usai_proxies)
        self.assertIn("🇺🇸 ❇️美国_2_USAI", usai_proxies)
        self.assertIn("🇺🇸 ❇️美国_3_USAI", usai_proxies)
        self.assertNotIn("🇲🇽 ❇️墨西哥_1_GOAI", usai_proxies)

        self.assertIn("🇺🇸 ❇️美国_1_USAI", us_proxies)
        self.assertIn("🇺🇸 ❇️美国_2_USAI", us_proxies)
        self.assertIn("🇺🇸 ❇️美国_3_USAI", us_proxies)

    def test_us_nodes_use_free_prefix_and_inherit_key_weights(self):
        """测试准则升级：只有具备 USAI 后缀的美国节点才将 Key 改为 Free 前缀，其他符合 key 标准的美国节点继续使用 Key 前缀。"""
        from scripts.core.tagger import format_node_name, tag_and_rename_nodes, parse_canonical_node
        from scripts.core.renderer import _is_key, renumber_node_tag, sort_nodes_by_region_and_landing, render_clash_config

        # 1. format_node_name: 具备 USAI 后缀的美国节点写 Free，其余美国 Key 节点与非美 Key 节点写 Key
        us_usai_key = format_node_name(cc="US", slot=1, is_key=True, is_usai=True)
        us_plain_key = format_node_name(cc="US", slot=1, is_key=True, is_usai=False)
        jp_key_name = format_node_name(cc="JP", slot=1, is_key=True, is_usai=False)
        self.assertIn("Free美国", us_usai_key)
        self.assertNotIn("Key美国", us_usai_key)
        self.assertIn("Key美国", us_plain_key)
        self.assertNotIn("Free美国", us_plain_key)
        self.assertIn("Key日本", jp_key_name)
        self.assertNotIn("Free日本", jp_key_name)

        # 2. parse_canonical_node 能够正确识别 Free 前缀
        canon = parse_canonical_node(us_usai_key)
        self.assertIsNotNone(canon)
        self.assertEqual(canon["cc"], "US")
        self.assertEqual(canon["slot"], 1)

        # 3. renumber_node_tag: 只有带有 USAI 的美国节点 Key 改 Free，其余保留 Key
        renamed_usai = renumber_node_tag("🇺🇸 ✨️♥️❇️Key美国_1_USAI_NF_D+", slot=1)
        self.assertEqual(renamed_usai, "🇺🇸 ✨️♥️❇️Free美国_1_USAI_NF_D+")

        renamed_us_goai = renumber_node_tag("🇺🇸 ❇️Key美国_2_GOAI", slot=2, is_inconsistent=True, is_google_us=True)
        self.assertEqual(renamed_us_goai, "🇺🇸 ❇️Free美国_2_USAI")

        renamed_mx_goai = renumber_node_tag("🇲🇽 ❇️Key墨西哥_2_GOAI", slot=2, is_inconsistent=True, is_google_us=True)
        self.assertEqual(renamed_mx_goai, "🇲🇽 ❇️Key墨西哥_2_GOAI")

        renamed_plain = renumber_node_tag("🇺🇸 Key美国_3_NF", slot=3)
        self.assertEqual(renamed_plain, "🇺🇸 Key美国_3_NF")

        # 4. _is_key 判定继承
        us_free_proxy = {"name": "🇺🇸 ❇️Free美国_1", "type": "vmess", "server": "1.1.1.1", "port": 443, "path": "direct"}
        us_free_lnd = {"name": "🇺🇸 ❇️Free美国_2_Lnd", "type": "vmess", "server": "2.2.2.2", "port": 443, "path": "front", "is_landing": True}
        self.assertTrue(_is_key(us_free_proxy))
        self.assertFalse(_is_key(us_free_lnd))  # 落地节点绝不作前置

        # 5. 排序权重继承：Free 优先于 Fast
        batch = [
            {"name": "🇺🇸 Fast美国_1", "type": "vmess", "server": "10.0.0.1", "port": 443, "path": "direct"},
            {"name": "🇺🇸 Free美国_2_USAI", "type": "vmess", "server": "10.0.0.2", "port": 443, "path": "direct"},
            {"name": "🇺🇸 美国_3", "type": "vmess", "server": "10.0.0.3", "port": 443, "path": "direct"}
        ]
        sorted_nodes = sort_nodes_by_region_and_landing(batch, resort=True)
        sorted_names = [n["name"] for n in sorted_nodes]
        self.assertEqual(sorted_names[0], "🇺🇸 Free美国_1_USAI")
        self.assertEqual(sorted_names[1], "🇺🇸 Fast美国_2")
        self.assertEqual(sorted_names[2], "🇺🇸 美国_3")

        # 6. 策略组渲染：Free 美国节点正常进入 Front前置 和 Fast自动选择
        cfg = render_clash_config(sorted_nodes)
        groups = {g["name"]: g for g in cfg["proxy-groups"]}
        self.assertIn("🇺🇸 Free美国_1_USAI", groups["🛡️ Front前置"]["proxies"])
        self.assertIn("🇺🇸 Free美国_1_USAI", groups["⚡ Fast自动选择"]["proxies"])

    def test_non_us_node_with_google_us_and_ai_gets_goai_suffix(self):
        """测试原美国节点被多数决裁定为墨西哥（或其它非美地区），若谷歌判定为美国且具备 AI 解锁能力，必须授予 _GOAI 后缀。"""
        node_mx_google_us = {
            "name": "🇲🇽 Fast墨西哥_1",
            "server": "mx_node",
            "type": "vless",
            "is_fast": True,
            "ai_supported": True,
            "geo_decision": {
                "cc": "MX", "google_cc": "US", "geoip_cc": "MX", "conflict": True,
                "is_inconsistent": True, "basis": "majority_vote"
            }
        }
        res = tag_and_rename_nodes([{"proxy": node_mx_google_us, "cc": "MX", "is_fast": True, "ai_supported": True, "geo_decision": node_mx_google_us["geo_decision"]}], resort=True)
        self.assertEqual(res[0]["final_name"], "🇲🇽 ❇️Fast墨西哥_1_GOAI")

    def test_real_residential_and_isp_detection_vs_fake_upstream_labels(self):
        """验证家宽 (🏠) 与商宽双 ISP (_ISP) 严格依据真实网络层检测，绝不盲信上游节点自标的'家宽/双ISP/住宅'字样。"""
        batch = [
            # 1. 上游自标“HiNet家宽”，但网络层实测为机房 (AS14061 DigitalOcean, flags.datacenter=True) -> 严禁给 🏠 或 _ISP
            {
                "proxy": {"name": "台湾_HiNet原生家宽_01", "type": "vless", "server": "1.1.1.1", "port": 443},
                "cc": "TW",
                "ip_info": {
                    "asn": "AS14061",
                    "isp": "DigitalOcean, LLC",
                    "flags": {"datacenter": True, "hosting": True, "isp": False, "residential": False}
                },
                "ip_reputation": {"score": 90, "status": "observed"}
            },
            # 2. 上游仅叫“普通节点”，但网络层实测为 AS3462 Chunghwa Telecom 动态光世代 PTR -> 真实检测到 Level 1 真家宽，授予 🏠
            {
                "proxy": {"name": "普通节点A", "type": "vless", "server": "2.2.2.2", "port": 443},
                "cc": "TW",
                "ip_info": {
                    "asn": "AS3462",
                    "isp": "Chunghwa Telecom Co., Ltd.",
                    "ptr": "114-32-10-1.dynamic-ip.hinet.net",
                    "flags": {"datacenter": False, "hosting": False, "isp": True, "residential": True}
                },
                "ip_reputation": {"score": 90, "status": "observed"}
            },
            # 3. 上游仅叫“普通节点B”，网络层实测为 AS7922 Comcast (无动态 PTR，归为 Level 2 商宽/双ISP) -> 授予 _ISP 后缀
            {
                "proxy": {"name": "普通节点B", "type": "vless", "server": "3.3.3.3", "port": 443},
                "cc": "US",
                "ip_info": {
                    "asn": "AS7922",
                    "isp": "Comcast Cable Communications, LLC",
                    "ptr": "",
                    "flags": {"datacenter": False, "hosting": False, "isp": True, "residential": False}
                },
                "ip_reputation": {"score": 85, "status": "observed"}
            },
        ]
        tag_and_rename_nodes(batch, resort=True)
        by_srv = {r["proxy"]["server"]: r for r in batch}

        # 伪家宽被识破：无 🏠、无 _ISP（因信誉分 90 获得机房高质量 ♥️）
        self.assertFalse(by_srv["1.1.1.1"]["is_residential"])
        self.assertFalse(by_srv["1.1.1.1"]["has_res_suffix"])
        self.assertNotIn("🏠", by_srv["1.1.1.1"]["final_name"])
        self.assertNotIn("_ISP", by_srv["1.1.1.1"]["final_name"])
        self.assertIn("♥️", by_srv["1.1.1.1"]["final_name"])

        # 真家宽实测识别：获得 🏠
        self.assertTrue(by_srv["2.2.2.2"]["is_residential"])
        self.assertIn("🏠", by_srv["2.2.2.2"]["final_name"])

        # 商宽双 ISP 实测识别：获得 _ISP 后缀
        self.assertFalse(by_srv["3.3.3.3"]["is_residential"])
        self.assertTrue(by_srv["3.3.3.3"]["has_res_suffix"])
        self.assertIn("_ISP", by_srv["3.3.3.3"]["final_name"])

    def test_warp_preserves_ai_unlock_badges(self):
        """验证 [⚡WARP] 节点保留 AI 解锁标记 (❇️ / _USAI / _GOAI)，仅剥离 ✨️ / 🏠 / ♥️ / _ISP。"""
        from core.renderer import sort_nodes_by_region_and_landing
        batch = [
            {
                "proxy": {"name": "美国WARP节点", "type": "vless", "server": "1.1.1.1", "port": 443},
                "cc": "US",
                "ai_supported": True,
                "groq_passed": True,
                "youtube_passed": True,
                "shield_passed": True,
                "is_warp": True,
                "is_residential": True,
                "ip_reputation": {"score": 95, "status": "observed"},
                "geo_decision": {"cc": "US", "google_cc": "US", "geoip_cc": "US", "conflict": False}
            }
        ]
        tag_and_rename_nodes(batch, resort=True)
        final_name = batch[0]["final_name"]
        self.assertIn("❇️", final_name)
        self.assertIn("_USAI", final_name)
        self.assertTrue(final_name.endswith("[⚡WARP]"))
        self.assertNotIn("✨️", final_name)
        self.assertNotIn("🏠", final_name)
        self.assertNotIn("♥️", final_name)
        self.assertNotIn("_ISP", final_name)

        # 重排序二次渲染时同样保留 ❇️ 与 _USAI 及末尾 [⚡WARP]
        resorted = sort_nodes_by_region_and_landing([dict(batch[0]["proxy"])], resort=True)
        self.assertEqual(resorted[0]["name"], "🇺🇸 ❇️美国_1_USAI[⚡WARP]")

    def test_merge_into_target_file_singbox_json_preview_does_not_overwrite(self):
        """验证 merge_into_target_file 在 apply=False 预览模式下不会就地覆写 sing-box JSON 目标文件。"""
        import json
        import tempfile
        from core.merger import merge_into_target_file

        orig_cfg = {
            "outbounds": [
                {"type": "vless", "tag": "🇯🇵 日本_1", "server": "1.1.1.1", "server_port": 443, "uuid": "u1"}
            ]
        }
        new_nodes = [
            {"name": "🇺🇸 美国_1", "type": "vless", "server": "2.2.2.2", "port": 443, "uuid": "u2"}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            target_json = os.path.join(tmp, "target.json")
            with open(target_json, "w", encoding="utf-8") as f:
                json.dump(orig_cfg, f)

            dest_path, report = merge_into_target_file(target_json, new_nodes, apply=False)
            self.assertEqual(report["added_count"], 1)

            with open(target_json, "r", encoding="utf-8") as f:
                disk_cfg = json.load(f)
            # 预览模式下磁盘文件保持原样（仅 1 个节点）
            self.assertEqual(len(disk_cfg["outbounds"]), 1)
            self.assertEqual(disk_cfg["outbounds"][0]["server"], "1.1.1.1")


if __name__ == "__main__":
    unittest.main()


