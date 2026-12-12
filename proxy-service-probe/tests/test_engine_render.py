# -*- coding: utf-8 -*-
"""渲染：母版原文保留、策略组成员、落地链式前置、备用前置、排序与 sing-box 导出。"""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
from engine.render import (LANDING_GROUP_FILTER_RE, SPARKLE_FILTER_RE, STREAMING_RULES, USAI_FILTER_RE,
                           build_proxy_groups, check_template, convert_singbox_to_clash_yaml, export_clash_yaml,
                           export_singbox_json, is_dynamic_proxy_groups, load_template,
                           make_standard_singbox_config, render_clash_config, resolve_template_path,
                           resort_proxies, singbox_rule_set_url, sort_proxies)
from engine.kernels import find_singbox_bin

NODES = [
    {"name": "🇯🇵 Key日本_1", "type": "trojan", "server": "jp1.example", "port": 443, "password": "p\\1"},
    {"name": "🇺🇸 美国_1_Lnd", "type": "ss", "server": "us1.example", "port": 8388, "cipher": "aes-128-gcm",
     "password": "x"},
]


def read(path, encoding="utf-8"):
    with open(path, "r", encoding=encoding) as f:
        return f.read()


BUNDLED = read(resolve_template_path())


def legacy_static_template():
    """构造传统静态母版 (proxy-groups: [])，用于校验静态策略组展开与插入逻辑。"""
    head, rest = BUNDLED.split("\n# 策略组", 1)
    rules_part = "\nrules:\n" + rest.split("\nrules:\n", 1)[1]
    return head + "\nproxy-groups: []\n" + rules_part


class TestTemplateTextRendering(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def template(self, text, encoding="utf-8", newline=None):
        path = os.path.join(self.temp.name, "tpl.yaml")
        with open(path, "w", encoding=encoding, newline=newline) as f:
            f.write(text)
        return path

    def export(self, template_path=None):
        out = os.path.join(self.temp.name, "out.yaml")
        log = io.StringIO()
        with redirect_stdout(log):
            export_clash_yaml([dict(n) for n in NODES], out, template_path=template_path)
        text = read(out)
        self.assertEqual(yaml.safe_load(text), render_clash_config([dict(n) for n in NODES], template_path))
        return text, log.getvalue()

    def test_bundled_template_comments_and_blank_lines_kept_verbatim(self):
        text, log = self.export()
        head, tail = BUNDLED.split("proxies: []\n", 1)
        self.assertTrue(text.startswith(head))
        self.assertTrue(text.endswith(tail))
        self.assertIn("mixed-port: 7890\n", text)
        self.assertIn("keep-alive-idle: 15\n", text)
        self.assertIn("listen: 127.0.0.1:1053\n", text)
        self.assertIn("skip-dst-address:\n", text)
        self.assertIn("filter: '^(?=.*([kK][eE][yY]|[fF][rR][eE][eE])).*$'\n", text)
        self.assertIn("filter: '^(?=.*✨\\uFE0F?).*$'\n", text)
        self.assertIn("filter: '^(?=.*❇\\uFE0F?)(?=.*✨\\uFE0F?)(?=.*🇺🇸).*$'\n", text)
        self.assertNotIn("🇺🇸 Google", text)
        self.assertNotIn("🇺🇸 美国节点", text)
        self.assertIn("  - DIRECT\n\nrules:\n\n  # --- 进程分流规则 (优先匹配) ---\n", text)
        self.assertNotIn("&id0", text)
        self.assertEqual(log, "")
        cfg = yaml.safe_load(text)
        self.assertEqual(cfg["proxies"][0]["password"], "p\\1")
        self.assertEqual(cfg["proxies"][1]["dialer-proxy"], "🛡️ Front前置")

    def test_bundled_template_rule_providers_hygiene(self):
        tpl = load_template()
        self.assertEqual(tpl.get("keep-alive-idle"), 15)
        self.assertEqual(tpl["dns"].get("listen"), "127.0.0.1:1053")
        self.assertIn("skip-dst-address", tpl.get("sniffer", {}))
        groups = {g["name"]: g for g in tpl.get("proxy-groups") or []}
        self.assertNotIn("🇺🇸 Google", groups)
        self.assertNotIn("🇺🇸 美国节点", groups)
        self.assertFalse(groups["✅ 解锁 USAI"].get("hidden"))
        self.assertEqual(groups["✅ 解锁 USAI"].get("expected-status"), 204)

        providers = tpl.get("rule-providers") or {}
        rules = tpl.get("rules") or []
        used = {r.split(",")[1].strip() for r in rules if r.strip().upper().startswith("RULE-SET,")}
        dns = tpl.get("dns") or {}
        dns_refs = [x for x in dns.get("fake-ip-filter") or [] if str(x).startswith("rule-set:")]
        dns_refs += [k for k in dns.get("nameserver-policy") or {} if str(k).startswith("rule-set:")]
        used |= {x.split(":", 1)[1] for x in dns_refs}
        self.assertEqual(set(providers), used)
        # 分流统一走远端规则集，不混用内核 geosite.dat / geoip.dat
        self.assertFalse([r for r in rules if r.split(",")[0].strip().upper() in ("GEOSITE", "GEOIP")])
        self.assertNotIn("geosite:", yaml.dump(dns))
        self.assertNotIn("testingcf.jsdelivr.net", BUNDLED, "jsDelivr 测试线路不保证可用，应使用正式线路")
        paths = []
        for name, rp in providers.items():
            self.assertEqual(rp.get("format"), "mrs", f"{name} 应使用高性能二进制 .mrs 格式")
            self.assertIsNotNone(singbox_rule_set_url(rp["url"]), f"{name} 缺少 sing-box 同源 .srs")
            self.assertEqual(rp.get("proxy"), "DIRECT", f"{name} 应指定 proxy: DIRECT")
            self.assertEqual(rp.get("interval"), 86400, f"{name} 缺少 interval: 86400")
            self.assertTrue(rp["path"].endswith(".mrs"), f"{name} path 应以 .mrs 结尾")
            paths.append(rp["path"])
        self.assertEqual(len(paths), len(set(paths)), "rule-providers 存在重复的本地缓存 path")

    def test_placeholder_with_comment_bom_and_crlf(self):
        edited = BUNDLED.replace("proxies: []\n", "proxies:   []   # 节点由脚本生成\n")
        text, log = self.export(self.template(edited, encoding="utf-8-sig", newline="\r\n"))
        self.assertEqual(log, "")
        self.assertIn("# 权威防 DNS 泄露模块", text)
        self.assertNotIn(chr(0xFEFF), text)

    def test_leftover_nodes_in_template_are_replaced(self):
        old = "proxies:\n- name: 旧节点\n  type: ss\n# 旧注释\n- name: 旧节点2\n  type: ss\n"
        text, log = self.export(self.template(BUNDLED.replace("proxies: []\n", old)))
        self.assertEqual(log, "")
        self.assertNotIn("旧节点", text)

    def test_deleted_placeholders_are_inserted_before_rules(self):
        edited = legacy_static_template().replace("proxies: []\nproxy-groups: []\n", "")
        text, log = self.export(self.template(edited))
        self.assertEqual(log, "")
        self.assertLess(text.index("\nproxies:\n"), text.index("\nrules:\n"))
        self.assertIn("# 权威防 DNS 泄露模块", text)

    def test_custom_rule_and_comment_are_kept(self):
        edited = BUNDLED.replace("# 默认规则\n", "# 我的规则\n- DOMAIN-SUFFIX,example.org,DIRECT\n\n# 默认规则\n")
        text, log = self.export(self.template(edited))
        self.assertEqual(log, "")
        self.assertIn("# 我的规则\n- DOMAIN-SUFFIX,example.org,DIRECT\n\n# 默认规则\n", text)

    def test_missing_streaming_rules_are_inserted_in_place(self):
        head, tail = BUNDLED.split("\nrules:\n", 1)
        cleaned_tail = "".join(line for line in tail.splitlines(keepends=True) if "🎬 国际流媒体" not in line)
        edited = head + "\nrules:\n" + cleaned_tail
        text, log = self.export(self.template(edited))
        self.assertEqual(log, "")
        self.assertIn(f"- {STREAMING_RULES[0]}\n", text)
        self.assertIn("# 解锁其他 AI 服务 (走 🔀 AI 服务)", text)

    def test_unlineable_rules_fall_back_with_notice(self):
        path = self.template('# 自定义母版\nmode: rule\nrules: ["MATCH,DIRECT"]\n')
        text, log = self.export(path)
        self.assertIn("无法逐行保留", log)
        self.assertEqual(len(yaml.safe_load(text)["proxies"]), 2)

    def test_rule_without_policy_is_reported_not_crashing(self):
        edited = BUNDLED.replace("- MATCH,↪️ 漏网之鱼\n", "- MATCH\n")
        with self.assertRaises(ValueError) as ctx:
            check_template(self.template(edited))
        self.assertIn("缺少策略: MATCH", str(ctx.exception))

    def test_yaml_syntax_error_reports_line(self):
        path = self.template(BUNDLED.replace("mode: rule\n", "mode: rule\n\tbad: tab\n"))
        with self.assertRaises(ValueError) as ctx:
            check_template(path)
        self.assertIn("语法错误", str(ctx.exception))
        self.assertIn("line", str(ctx.exception))

    def test_unknown_group_and_rule_provider_are_reported_before_testing(self):
        edited = BUNDLED.replace("- MATCH,↪️ 漏网之鱼\n", "- DOMAIN,a.com,🎮 游戏\n- RULE-SET,NoSuch,DIRECT\n- MATCH,↪️ 漏网之鱼\n")
        with self.assertRaises(ValueError) as ctx:
            check_template(self.template(edited))
        self.assertIn("🎮 游戏", str(ctx.exception))
        self.assertIn("NoSuch", str(ctx.exception))
        self.assertEqual(check_template(), resolve_template_path())


class TestRendererGroupingSync(unittest.TestCase):
    """测试动态母版策略组规范与静态展开回落、落地链式跳板绑定"""

    def test_bundled_dynamic_proxy_groups_structure(self):
        cfg = render_clash_config([
            {"name": "🇯🇵 ✨️♥️❇️Key日本_1", "type": "trojan", "_is_key": True},
            {"name": "🇺🇸 ❇️Fast美国_2_USAI", "type": "ss", "_is_landing": True},
        ])
        self.assertTrue(is_dynamic_proxy_groups(cfg["proxy-groups"]))
        groups = {g["name"]: g for g in cfg["proxy-groups"]}
        front = groups["🛡️ Front前置"]
        self.assertEqual(front["proxies"], ["⚡ Fast自动选择", "DIRECT"])
        self.assertTrue(front["include-all-proxies"])
        self.assertEqual(front["filter"], "^(?=.*([kK][eE][yY]|[fF][rR][eE][eE])).*$")
        self.assertEqual(front["exclude-filter"], "(?i)_lnd|🏠|⚡WARP")
        self.assertEqual(front["exclude-type"], "http|socks5")

        fast = groups["⚡ Fast自动选择"]
        self.assertTrue(fast["include-all-proxies"])
        self.assertEqual(fast["filter"], front["filter"])
        self.assertEqual(groups["✨️ 综合全通"]["filter"], "^(?=.*✨\\uFE0F?).*$")
        self.assertEqual(groups["✅ 解锁 USAI"]["filter"], "^(?=.*❇\\uFE0F?)(?=.*✨\\uFE0F?)(?=.*🇺🇸).*$")
        self.assertEqual(groups["🔒️ 落地节点"]["filter"],
                         "^(?!.*([kK][eE][yY]|[fF][rR][eE][eE]|[gG][oO](?![aA][iI])|[mM][iI][dD])).*$")

        best = groups["🟢 最优节点"]
        self.assertEqual(best["type"], "fallback")
        self.assertTrue(best["hidden"])
        self.assertEqual(best["proxies"], ["✅ 解锁 USAI", "✨️ 综合全通", "✅ 解锁 AI", "🚀 自动选择"])
        self.assertEqual(groups["🌏️ 节点选择"]["proxies"][0], "🟢 最优节点")
        self.assertEqual(groups["🔀 AI 服务"]["proxies"][0], "🟢 最优节点")

        streaming = groups["🎬 国际流媒体"]
        self.assertEqual(streaming["proxies"], ["🟢 最优节点", "🎥 奈飞解锁", "✨ 解锁Disney+", "🔄 手动切换", "DIRECT"])
        self.assertTrue(streaming["include-all-proxies"])
        self.assertEqual(streaming["filter"], "_(?:NF|D\\+)(?:_|$|\\[)")

    def test_stale_key_on_landing_never_enters_front_group(self):
        landing = {"name": "🇺🇸 Key美国_1_Lnd", "type": "trojan", "_is_key": True, "_is_landing": True}
        direct = {"name": "🇯🇵 Key日本_1", "type": "trojan", "_is_key": True}
        groups = {g["name"]: g["proxies"] for g in build_proxy_groups([landing, direct])}
        self.assertNotIn(landing["name"], groups["🛡️ Front前置"])
        self.assertNotIn(landing["name"], groups["⚡ Fast自动选择"])
        self.assertIn(direct["name"], groups["🛡️ Front前置"])

    def test_front_and_fast_groups_with_keys(self):
        proxies = [
            {"name": "🇯🇵 ✨️❇️Key日本_1", "type": "trojan", "_is_key": True, "_key_score": 42.0},
            {"name": "🇭🇰 ❇️Key香港_1", "type": "vmess", "_is_key": True, "_key_score": 39.0},
            {"name": "🇺🇸 ✨️❇️Fast美国_1_USAI", "type": "http", "_is_fast": True},
            {"name": "🇺🇸 ❇️美国_2_USAI", "type": "ss", "_is_landing": True},
            {"name": "🇹🇼 🏠台湾_1", "type": "vless"},
            {"name": "🇨🇦 ✨️❇️Fast加拿大_6_GOAI_D+", "type": "trojan", "_is_landing": True},
        ]

        # 1. 验证静态构建 (sing-box 与传统静态母版) 的策略组成员与首选顺序
        static_groups = {g["name"]: g for g in build_proxy_groups([dict(p) for p in proxies])}
        front_members = static_groups["🛡️ Front前置"]["proxies"]
        self.assertEqual(front_members[:2], ["⚡ Fast自动选择", "DIRECT"])
        self.assertIn("🇯🇵 ✨️❇️Key日本_1", front_members)
        self.assertIn("🇭🇰 ❇️Key香港_1", front_members)
        self.assertNotIn("🇺🇸 ❇️美国_2_USAI", front_members)

        fast_members = static_groups["⚡ Fast自动选择"]["proxies"]
        self.assertIn("🇯🇵 ✨️❇️Key日本_1", fast_members)
        self.assertIn("🇭🇰 ❇️Key香港_1", fast_members)
        self.assertNotIn("🇺🇸 ✨️❇️Fast美国_1_USAI", fast_members)
        self.assertNotIn("🇺🇸 ❇️美国_2_USAI", fast_members)

        self.assertEqual(static_groups["✨️ 综合全通"]["proxies"],
                         ["🇯🇵 ✨️❇️Key日本_1", "🇺🇸 ✨️❇️Fast美国_1_USAI", "🇨🇦 ✨️❇️Fast加拿大_6_GOAI_D+"])
        self.assertEqual(static_groups["✅ 解锁 USAI"]["proxies"], ["🇺🇸 ✨️❇️Fast美国_1_USAI"])
        self.assertEqual(set(static_groups["🔒️ 落地节点"]["proxies"]),
                         {"🇺🇸 ✨️❇️Fast美国_1_USAI", "🇺🇸 ❇️美国_2_USAI", "🇹🇼 🏠台湾_1", "🇨🇦 ✨️❇️Fast加拿大_6_GOAI_D+"})

        # 2. 验证渲染导出会自动为落地节点注入 dialer-proxy: 🛡️ Front前置，直连 🏠 家宽与 Key 不注入
        cfg = render_clash_config(proxies)
        clean_proxies = {p["name"]: p for p in cfg["proxies"]}
        self.assertEqual(clean_proxies["🇺🇸 ❇️美国_2_USAI"].get("dialer-proxy"), "🛡️ Front前置")
        self.assertNotIn("dialer-proxy", clean_proxies["🇯🇵 ✨️❇️Key日本_1"])
        self.assertNotIn("dialer-proxy", clean_proxies["🇹🇼 🏠台湾_1"])

    def test_renderer_excludes_home_and_http_from_key_and_front_groups(self):
        proxies = [
            {"name": "🇹🇼 🏠Key台湾_1", "type": "ss", "server": "1.1.1.1", "port": 443},
            {"name": "🇭🇰 Key香港_2", "type": "http", "server": "1.1.1.2", "port": 8080},
            {"name": "🇯🇵 Key日本_1", "type": "trojan", "server": "1.1.1.3", "port": 443},
        ]
        groups = {g["name"]: g["proxies"] for g in build_proxy_groups(proxies)}
        self.assertEqual(groups["⚡ Fast自动选择"], ["🇯🇵 Key日本_1"])
        self.assertNotIn("🇹🇼 🏠Key台湾_1", groups["🛡️ Front前置"])
        self.assertNotIn("🇭🇰 Key香港_2", groups["🛡️ Front前置"])


class TestFallbackFrontRendering(unittest.TestCase):
    def test_landing_nodes_default_to_fallback_front(self):
        proxies = [
            {"name": "🇯🇵 日本_1", "type": "trojan", "server": "a", "port": 443, "_front_fallback": True},
            {"name": "🇯🇵 日本_2", "type": "trojan", "server": "b", "port": 443},
            {"name": "🇺🇸 美国_1_Lnd", "type": "ss", "server": "c", "port": 8388},
        ]
        cfg = render_clash_config(proxies)
        groups = {g["name"]: g for g in cfg["proxy-groups"]}
        self.assertEqual(groups["⚡ Fast自动选择"]["proxies"], ["🇯🇵 日本_1"])
        self.assertEqual(groups["🛡️ Front前置"]["proxies"], ["⚡ Fast自动选择", "DIRECT", "🇯🇵 日本_1"])
        self.assertNotIn("include-all-proxies", groups["🛡️ Front前置"])
        self.assertNotIn("include-all-proxies", groups["⚡ Fast自动选择"])
        self.assertTrue(groups["✨️ 综合全通"]["include-all-proxies"])
        landing = next(p for p in cfg["proxies"] if p["name"].endswith("_Lnd"))
        self.assertEqual(landing["dialer-proxy"], "🛡️ Front前置")
        self.assertFalse(any(k.startswith("_") for p in cfg["proxies"] for k in p))

    def test_key_nodes_still_take_precedence(self):
        proxies = [
            {"name": "🇯🇵 Key日本_1", "type": "trojan", "server": "a", "port": 443},
            {"name": "🇯🇵 日本_2", "type": "trojan", "server": "b", "port": 443, "_front_fallback": True},
        ]
        # 有 Key 节点时保留动态过滤；静态展开时 Key 优先于备用前置
        dyn_groups = {g["name"]: g for g in render_clash_config(proxies)["proxy-groups"]}
        self.assertTrue(dyn_groups["⚡ Fast自动选择"]["include-all-proxies"])
        static_groups = {g["name"]: g for g in build_proxy_groups(proxies)}
        self.assertEqual(static_groups["⚡ Fast自动选择"]["proxies"], ["🇯🇵 Key日本_1"])


class TestRenderFromProbeSuite(unittest.TestCase):
    def test_china_sorts_after_unlisted_regions_in_both_export_formats(self):
        for field in ("name", "tag", "final_name"):
            for resort in (False, True):
                with self.subTest(field=field, resort=resort):
                    names = ["🇨🇳 中国_1", "🏳️ 未知_1", "🇬🇱 格陵兰_1", "🇭🇰 香港_1"]
                    rows = [{field: name} for name in names]
                    ordered = resort_proxies(rows) if resort else sort_proxies(rows)
                    self.assertEqual([r[field] for r in ordered], [names[3], names[2], names[0], names[1]])
                    # 首节点落地保护不能把中国或未知搬到其它地区前面。
                    rows = [{field: "🇭🇰 香港_1_Lnd"}, {field: "🇨🇳 中国_1"}, {field: "🏳️ 未知_1"}]
                    ordered = resort_proxies(rows) if resort else sort_proxies(rows)
                    self.assertEqual([r[field] for r in ordered], [r[field] for r in rows])

    def test_singbox_export_chains_landing_through_front(self):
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
            "🛡️ Front前置", "⚡ Fast自动选择", "🌏️ 节点选择", "🟢 最优节点", "🚀 自动选择",
            "🔄 手动切换", "🔀 AI 服务", "✅ 解锁 USAI",
            "✅ 解锁 AI", "🎬 国际流媒体", "🎥 奈飞解锁", "✨ 解锁Disney+", "🔒️ 落地节点"
        ]
        for req in required:
            self.assertIn(req, group_names, f"缺少策略组: {req}")
        self.assertNotIn("🇺🇸 Google", group_names)
        self.assertNotIn("🇺🇸 美国节点", group_names)

    def test_convert_singbox_to_clash_yaml(self):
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

            # 3.1 验证策略组完全同步 Clash/Mihomo 16 个标准策略组
            group_tags = {o.get("tag") for o in sb_cfg["outbounds"] if o.get("type") in ("selector", "urltest")}
            expected_groups = [
                "🛡️ Front前置", "⚡ Fast自动选择", "🌏️ 节点选择", "🟢 最优节点", "🚀 自动选择", "🔄 手动切换",
                "✨️ 综合全通", "🔀 AI 服务", "✅ 解锁 AI", "✅ 解锁 USAI",
                "🎬 国际流媒体", "🎥 奈飞解锁", "✨ 解锁Disney+",
                "🔒️ 落地节点", "⛔️ 拦截广告", "↪️ 漏网之鱼"
            ]
            for eg in expected_groups:
                self.assertIn(eg, group_tags, f"sing-box 配置应包含与 YAML 一致的策略组: {eg}")
            self.assertNotIn("🇺🇸 Google", group_tags)
            self.assertNotIn("🇺🇸 美国节点", group_tags)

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
                self.assertTrue(rs["url"].endswith(".srs"), rs)
            # 母版每条 RULE-SET 分流都同步到 sing-box，规则集标签沿用 rule-providers 名称
            tags = {rs["tag"] for rs in rule_sets}
            tpl_rules = load_template()["rules"]
            self.assertEqual(tags, {r.split(",")[1] for r in tpl_rules if r.startswith("RULE-SET,")})
            referenced = {t for r in sb_cfg["route"]["rules"] for t in r.get("rule_set", [])}
            self.assertEqual(referenced, tags)
            ad_rule = next(r for r in sb_cfg["route"]["rules"] if r.get("rule_set") == ["AdBlock"])
            self.assertEqual(ad_rule["outbound"], "⛔️ 拦截广告")
            self.assertIn("adblocksingbox.srs", next(rs["url"] for rs in rule_sets if rs["tag"] == "AdBlock"))
            self.assertIn({"rule_set": "cn", "server": "dns_direct"}, sb_cfg["dns"]["rules"])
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

    def test_singbox_rule_sets_follow_custom_template(self):
        """自定义母版: RULE-SET 换成同源 .srs，GEOSITE/GEOIP 取同名规则集，没有同源 .srs 的规则集提示后跳过。"""
        from engine.render import build_singbox_route_from_template
        body = ("mode: rule\nrules:\n- RULE-SET,Netflix,DIRECT\n- RULE-SET,Mine,DIRECT\n"
                "- GEOSITE,geolocation-!cn,🌏️ 节点选择\n- GEOIP,lan,DIRECT,no-resolve\n- GEOIP,CN,DIRECT,no-resolve\n"
                "- MATCH,DIRECT\nrule-providers:\n"
                "  Netflix: {type: http, behavior: domain, format: mrs, "
                "url: 'https://cdn.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@meta/geo/geosite/netflix.mrs'}\n"
                "  Mine: {type: http, behavior: domain, format: yaml, url: 'https://example.com/mine.yaml'}\n")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.yaml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
            out = io.StringIO()
            with redirect_stdout(out):
                rules, rule_sets = build_singbox_route_from_template(path)
        urls = {rs["tag"]: rs["url"] for rs in rule_sets}
        self.assertEqual(urls, {
            "Netflix": "https://cdn.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@sing/geo/geosite/netflix.srs",
            "geosite-geolocation-!cn": "https://fastly.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@sing/geo/geosite/geolocation-!cn.srs",
            "geoip-cn": "https://fastly.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@sing/geo/geoip/cn.srs",
        })
        self.assertIn({"rule_set": ["geosite-geolocation-!cn"], "outbound": "🌏️ 节点选择"}, rules)
        self.assertIn("Mine", out.getvalue())

    def test_usai_direct_and_landing_sorting(self):
        """验证带有 USAI 后缀但实测直连的节点正常排序不沉底，仅真正需前置的落地节点才沉底并注入 dialer-proxy。"""

        nodes = [
            {"name": "🇺🇸 ❇️Fast美国_1_NF_D+", "type": "vmess", "server": "1.1.1.1", "port": 443, "path": "direct", "is_landing": False},
            {"name": "🇺🇸 ❇️Fast美国_2_USAI_NF_D+", "type": "vmess", "server": "2.2.2.2", "port": 443, "path": "direct", "is_landing": False},
            {"name": "🇺🇸 ❇️Fast美国_3_USAI_NF_D+", "type": "vmess", "server": "3.3.3.3", "port": 443, "path": "front", "is_landing": True},
            {"name": "🇺🇸 美国_4_Lnd", "type": "vmess", "server": "4.4.4.4", "port": 443, "path": "front", "is_landing": True},
        ]

        sorted_nodes = resort_proxies(nodes)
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

        # 3. 验证静态构建时 USAI 组仅包含同时具备 ❇️ + ✨️ + 🇺🇸 的节点
        static_groups = {g["name"]: g for g in build_proxy_groups(sorted_nodes)}
        usai_group = static_groups["✅ 解锁 USAI"]["proxies"]
        self.assertEqual(usai_group, ["🚀 自动选择"])
        with_sparkle = build_proxy_groups([
            {"name": "🇺🇸 ✨️❇️Fast美国_1_USAI_NF_D+", "type": "vmess", "server": "1.1.1.1", "port": 443},
            {"name": "🇺🇸 ❇️Fast美国_2_USAI_D+", "type": "vmess", "server": "2.2.2.2", "port": 443},
        ])
        self.assertEqual({g["name"]: g["proxies"] for g in with_sparkle}["✅ 解锁 USAI"],
                         ["🇺🇸 ✨️❇️Fast美国_1_USAI_NF_D+"])


class TestNameOnlyNodes(unittest.TestCase):
    def test_name_only_nodes_render_like_before(self):
        # 合流底库只有名字：静态策略组展开与落地链式前置由规范名还原，动态筛选正则与之一致
        proxies = [
            {"name": "🇯🇵 ✨️♥️❇️Key日本_1_NF", "type": "trojan", "server": "a", "port": 443},
            {"name": "🇺🇸 ✨️❇️Free美国_1_USAI_D+", "type": "vless", "server": "b", "port": 443, "tls": True},
            {"name": "🇸🇬 ❇️新加坡_2_Lnd", "type": "ss", "server": "c", "port": 8388},
            {"name": "🇹🇼 台湾_3_ISP", "type": "vmess", "server": "d", "port": 443},
            {"name": "🇭🇰 Key香港_4[⚡WARP]", "type": "trojan", "server": "e", "port": 443},
        ]
        groups = {g["name"]: g["proxies"] for g in build_proxy_groups([dict(p) for p in proxies])}
        self.assertEqual(groups["⚡ Fast自动选择"], ["🇯🇵 ✨️♥️❇️Key日本_1_NF", "🇺🇸 ✨️❇️Free美国_1_USAI_D+"])
        self.assertEqual(groups["✨️ 综合全通"], ["🇯🇵 ✨️♥️❇️Key日本_1_NF", "🇺🇸 ✨️❇️Free美国_1_USAI_D+"])
        self.assertEqual(groups["✅ 解锁 USAI"], ["🇺🇸 ✨️❇️Free美国_1_USAI_D+"])
        self.assertEqual(groups["🎥 奈飞解锁"], ["🇯🇵 ✨️♥️❇️Key日本_1_NF"])
        self.assertEqual(groups["✨ 解锁 Disney+"] if "✨ 解锁 Disney+" in groups else groups["✨ 解锁Disney+"],
                         ["🇺🇸 ✨️❇️Free美国_1_USAI_D+"])
        self.assertEqual(groups["🟢 最优节点"], ["✅ 解锁 USAI", "✨️ 综合全通", "✅ 解锁 AI", "🚀 自动选择"])
        self.assertEqual(groups["🎬 国际流媒体"],
                         ["🟢 最优节点", "🎥 奈飞解锁", "✨ 解锁Disney+", "🔄 手动切换", "DIRECT",
                          "🇯🇵 ✨️♥️❇️Key日本_1_NF", "🇺🇸 ✨️❇️Free美国_1_USAI_D+"])
        self.assertEqual(set(groups["🔒️ 落地节点"]), {"🇸🇬 ❇️新加坡_2_Lnd", "🇹🇼 台湾_3_ISP"})

        cfg = render_clash_config(proxies)
        by_name = {p["name"]: p for p in cfg["proxies"]}
        self.assertEqual(by_name["🇸🇬 ❇️新加坡_2_Lnd"]["dialer-proxy"], "🛡️ Front前置")
        self.assertNotIn("dialer-proxy", by_name["🇹🇼 台湾_3_ISP"])
        self.assertEqual([p["name"] for p in cfg["proxies"]][:2], ["🇭🇰 Key香港_4[⚡WARP]", "🇹🇼 台湾_3_ISP"])

    def test_resort_renames_canonical_and_keeps_raw(self):
        rows = [{"name": "🇯🇵 日本_5"}, {"name": "🇯🇵 ❇️日本_9"}, {"name": "raw node"}]
        out = resort_proxies(rows)
        self.assertEqual([r["name"] for r in out], ["🇯🇵 ❇️日本_1", "🇯🇵 日本_2", "raw node"])


if __name__ == "__main__":
    unittest.main()
