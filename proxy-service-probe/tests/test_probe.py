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


class TestProxyServiceProbe(unittest.TestCase):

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
        from engine.render import convert_singbox_to_clash_yaml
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
