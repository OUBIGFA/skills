# -*- coding: utf-8 -*-
"""地区数据：国家码转换、中文名、国旗、地区排序位阶与候选重点地区提示。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.regions import (alpha3_to_alpha2, classify_candidate_focus, country_name_zh, flag_emoji, flag_to_cc,
                            normalize_country_code, region_sort_key)


class TestRegions(unittest.TestCase):
    def test_geo_helpers(self):
        self.assertEqual(alpha3_to_alpha2("USA"), "US")
        self.assertEqual(alpha3_to_alpha2("HKG"), "HK")
        self.assertEqual(country_name_zh("US"), "美国")
        self.assertEqual(country_name_zh("HK"), "香港")
        self.assertEqual(country_name_zh("ZZ"), "未知")
        self.assertEqual(flag_emoji("JP"), "🇯🇵")
        self.assertEqual(flag_emoji(None), "🏳️")
        self.assertEqual(normalize_country_code(" jp "), "JP")
        self.assertIsNone(normalize_country_code("XX"))

    def test_flag_round_trip(self):
        self.assertEqual(flag_to_cc("🇸🇬"), "SG")
        self.assertEqual(flag_to_cc("🏳️"), "UNK")

    def test_region_order(self):
        # 亚太核心在前；未列出地区在已列出之后；中国在所有国家之后；未知垫底
        ordered = sorted(["UNK", "CN", "ZW", "US", "JP", "HK"], key=region_sort_key)
        self.assertEqual(ordered, ["HK", "JP", "US", "ZW", "CN", "UNK"])

    def test_candidate_focus(self):
        self.assertEqual(classify_candidate_focus("🇭🇰 香港 HKT家宽"), (0, "HK"))
        self.assertEqual(classify_candidate_focus("Germany 01"), (3, None))
        self.assertEqual(classify_candidate_focus("node-1"), (2, None))


if __name__ == "__main__":
    unittest.main()
