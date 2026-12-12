# -*- coding: utf-8 -*-
"""规范命名的格式化/解析往返、互斥剥离规则，以及默认编号与 --resort 重排规则。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.naming import Badges, NamedItem, arrange, format_name, normalize, parse_name


def item(name, **kw):
    b = parse_name(name)
    assert b is not None, name
    return NamedItem(badges=b, prior_slot=b.slot, payload=name, **kw)


class TestFormatParse(unittest.TestCase):
    def test_examples_round_trip(self):
        # references/naming-and-sorting.md §9
        for name in ("🇯🇵 ✨️♥️❇️Key日本_1_NF", "🇹🇼 ✨️🏠Fast台湾_1", "🇹🇼 台湾_2_ISP", "🇹🇼 台湾_3_IPLC",
                     "🇺🇸 ❇️Free美国_1_USAI_NF", "🇸🇬 ❇️新加坡_2_Lnd", "🇲🇽 ❇️墨西哥_2_GOAI_NF_D+",
                     "🇭🇰 Key香港_14_D+_⚠️CN", "🇺🇸 ❇️美国_3_USAI[⚡WARP]", "🏳️ 未知_1", "🇯🇵 日本_东京_3_ChromeGo", "🇺🇸 ✨️❇️Fast美国_洛杉矶_1_USAI_NF_D+"):
            self.assertEqual(format_name(parse_name(name)), name)

    def test_parse_rejects_non_canonical(self):
        for name in ("HK-01 | 1.2MB/s", "🇯🇵 美国_1", "🇯🇵 日本", "🇯🇵 日本_0"):
            self.assertIsNone(parse_name(name))

    def test_parse_accepts_any_prefix_order(self):
        self.assertEqual(format_name(parse_name("🇺🇸 ✨️❇️🏠Fast美国_86_USAI_D+")), "🇺🇸 ✨️🏠❇️Fast美国_86_USAI_D+")

    def test_poison_strips_badges(self):
        b = Badges(cc="KR", slot=1, ai=True, sparkle=True, high_quality=True, residential=True, poison="CN")
        self.assertEqual(format_name(normalize(b)), "🇰🇷 韩国_1_⚠️CN")

    def test_warp_keeps_ai(self):
        b = normalize(Badges(cc="US", slot=2, ai=True, usai=True, warp=True, sparkle=True, high_quality=True))
        self.assertEqual(format_name(b), "🇺🇸 ❇️美国_2_USAI[⚡WARP]")

    def test_residential_never_key(self):
        b = normalize(Badges(cc="TW", slot=1, residential=True, high_quality=True, key=True))
        self.assertEqual(format_name(b), "🇹🇼 🏠台湾_1")
        self.assertFalse(normalize(Badges(cc="JP", slot=1, landing=True, key=True)).key)

    def test_free_only_for_us_usai(self):
        self.assertEqual(format_name(normalize(Badges(cc="US", slot=1, key=True))), "🇺🇸 Key美国_1")
        self.assertEqual(format_name(normalize(Badges(cc="US", slot=1, key=True, ai=True, usai=True))),
                         "🇺🇸 ❇️Free美国_1_USAI")
        self.assertFalse(parse_name("🇯🇵 Free日本_1").key)

    def test_usai_goai_need_ai_and_matching_country(self):
        self.assertFalse(normalize(Badges(cc="US", slot=1, usai=True)).usai)
        self.assertFalse(normalize(Badges(cc="JP", slot=1, ai=True, usai=True)).usai)
        self.assertFalse(normalize(Badges(cc="US", slot=1, ai=True, goai=True)).goai)
        self.assertTrue(parse_name("🇲🇽 ❇️墨西哥_1_GUI").goai)

    def test_go_mid_round_trip_and_exclusive(self):
        for name in ("🇯🇵 Go日本_1", "🇺🇸 ❇️Mid美国_2_USAI_NF", "🇭🇰 🏠Mid香港_3"):
            self.assertEqual(format_name(parse_name(name)), name)
        b = normalize(Badges(cc="JP", slot=1, key=True, go=True, mid=True, fast=True))
        self.assertEqual(format_name(b), "🇯🇵 Key日本_1")
        self.assertEqual(format_name(normalize(Badges(cc="JP", slot=1, go=True, mid=True))), "🇯🇵 Go日本_1")
        self.assertEqual(format_name(normalize(Badges(cc="JP", slot=1, landing=True, go=True, mid=True))), "🇯🇵 日本_1_Lnd")

    def test_resort_puts_go_before_mid_after_key_fast(self):
        names = ["🇯🇵 Mid日本_1", "🇯🇵 Go日本_2", "🇯🇵 Fast日本_3_Lnd", "🇯🇵 Key日本_4"]
        out = arrange([item(n, orig_index=i) for i, n in enumerate(names)], resort=True)
        self.assertEqual([format_name(i.badges) for i in out],
                         ["🇯🇵 Key日本_1", "🇯🇵 Go日本_2", "🇯🇵 Mid日本_3", "🇯🇵 Fast日本_4_Lnd"])

    def test_iplc_beats_isp(self):
        self.assertEqual(format_name(normalize(Badges(cc="TW", slot=3, iplc=True, isp=True))), "🇹🇼 台湾_3_IPLC")

    def test_yt_round_trip_and_sparkle_exclusivity(self):
        for name in ("🇯🇵 ❇️Key日本_1_YT", "🇺🇸 ❇️Free美国_2_USAI_NF_D+_YT", "🇭🇰 Mid香港_3_YT[⚡WARP]"):
            self.assertEqual(format_name(parse_name(name)), name)
        self.assertEqual(format_name(normalize(Badges(cc="JP", slot=1, sparkle=True, yt=True))), "🇯🇵 ✨️日本_1")


class TestArrange(unittest.TestCase):
    def test_default_keeps_slots_and_fills_gaps(self):
        new_a = NamedItem(badges=Badges(cc="JP", slot=None), payload="a", orig_index=2)
        new_b = NamedItem(badges=Badges(cc="JP", slot=None, high_quality=True), payload="b", orig_index=3)
        moved = NamedItem(badges=Badges(cc="JP", slot=None), payload="moved", orig_index=4)
        old3 = item("🇯🇵 日本_3", orig_index=0)
        old7 = NamedItem(badges=Badges(cc="JP", slot=7, ai=True), prior_slot=7, payload="old7", orig_index=5)
        lnd5 = NamedItem(badges=Badges(cc="JP", slot=5, ai=True, landing=True), prior_slot=5, payload="lnd", orig_index=1)
        out = arrange([old3, lnd5, new_a, new_b, moved, old7], resort=False)
        self.assertEqual([format_name(i.badges) for i in out],
                         ["🇯🇵 日本_1", "🇯🇵 ♥️日本_2", "🇯🇵 日本_3", "🇯🇵 日本_4", "🇯🇵 ❇️日本_7", "🇯🇵 ❇️日本_5_Lnd"])

    def test_duplicate_prior_slot_claimed_once(self):
        a, b = item("🇯🇵 日本_2", orig_index=0), item("🇯🇵 ♥️日本_2", orig_index=1)
        out = arrange([a, b], resort=False)
        self.assertEqual([i.badges.slot for i in out], [1, 2])
        self.assertEqual(b.badges.slot, 1)

    def test_inconsistent_new_nodes_get_later_slots(self):
        x = NamedItem(badges=Badges(cc="US", slot=None), payload="x", inconsistent=True, orig_index=0)
        y = NamedItem(badges=Badges(cc="US", slot=None), payload="y", orig_index=1)
        arrange([x, y], resort=False)
        self.assertEqual((y.badges.slot, x.badges.slot), (1, 2))

    def test_resort_residential_does_not_sink(self):
        names = ["🇺🇸 Fast美国_1_NF_D+", "🇺🇸 美国_2_Lnd", "🇺🇸 ✨️❇️🏠Fast美国_3_USAI_D+", "🇺🇸 🏠Fast美国_4_Lnd_D+",
                 "🇺🇸 ❇️Fast美国_5_ISP_USAI_D+", "🇺🇸 Fast美国_6_ISP_Lnd_D+", "🇺🇸 Fast美国_7_ISP_Lnd"]
        items = [item(n, orig_index=i) for i, n in enumerate(names)]
        out = arrange(items, resort=True)
        self.assertEqual([format_name(i.badges) for i in out],
                         ["🇺🇸 ✨️🏠❇️Fast美国_1_USAI_D+", "🇺🇸 🏠Fast美国_2_Lnd_D+", "🇺🇸 ❇️Fast美国_3_ISP_USAI_D+",
                          "🇺🇸 Fast美国_4_ISP_Lnd_D+", "🇺🇸 Fast美国_5_ISP_Lnd", "🇺🇸 Fast美国_6_NF_D+", "🇺🇸 美国_7_Lnd"])

    def test_resort_tags_then_heart_then_reputation(self):
        specs = [("🇯🇵 Fast日本_1", 60), ("🇯🇵 Fast日本_2", None), ("🇯🇵 ♥️Fast日本_3", 92),
                 ("🇯🇵 Key日本_4", 10), ("🇯🇵 ♥️Fast日本_5", 85)]
        items = [item(n, orig_index=i, reputation=s) for i, (n, s) in enumerate(specs)]
        out = arrange(items, resort=True)
        self.assertEqual([i.payload for i in out],
                         ["🇯🇵 Key日本_4", "🇯🇵 ♥️Fast日本_3", "🇯🇵 ♥️Fast日本_5", "🇯🇵 Fast日本_1", "🇯🇵 Fast日本_2"])

    def test_resort_media_before_heart(self):
        items = [item("🇯🇵 ♥️日本_1", orig_index=0, reputation=95), item("🇯🇵 日本_2_D+", orig_index=1),
                 item("🇯🇵 日本_3_NF", orig_index=2)]
        out = arrange(items, resort=True)
        self.assertEqual([format_name(i.badges) for i in out], ["🇯🇵 日本_1_NF", "🇯🇵 日本_2_D+", "🇯🇵 ♥️日本_3"])

    def test_resort_consistent_before_inconsistent(self):
        a = item("🇺🇸 ✨️❇️美国_1", orig_index=0, inconsistent=True)
        b = item("🇺🇸 美国_2", orig_index=1)
        self.assertEqual([i.payload for i in arrange([a, b], resort=True)], ["🇺🇸 美国_2", "🇺🇸 ✨️❇️美国_1"])

    def test_region_order_and_first_landing_protection(self):
        items = [item("🇨🇳 中国_1", orig_index=0), item("🇭🇰 香港_1_Lnd", orig_index=1), item("🇯🇵 日本_1", orig_index=2),
                 item("🏳️ 未知_1", orig_index=3), item("🇿🇼 津巴布韦_1", orig_index=4)]
        out = arrange(items, resort=False)
        self.assertEqual([i.badges.cc for i in out], ["JP", "HK", "ZW", "CN", "UNK"])


if __name__ == "__main__":
    unittest.main()
