# -*- coding: utf-8 -*-
"""报告：默认重点地区统计 (高质量美国 + 高速直连亚太) 与地区位阶。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.naming import Badges
from engine.regions import CATEGORY_ORDER
from engine.report import summarize_focus_targets


class TestFocusSummary(unittest.TestCase):
    def test_focus_region_order_and_summary(self):
        self.assertLess(CATEGORY_ORDER['TW'][:2], CATEGORY_ORDER['MO'][:2])
        self.assertLess(CATEGORY_ORDER['JP'][:2], CATEGORY_ORDER['KR'][:2])
        us = Badges(cc='US', slot=1, sparkle=True, residential=True, ai=True, usai=True, key=True)
        sample = [
            {'cc': 'US', 'is_landing': False, 'badges': us, 'is_key': True, 'final_name': '🇺🇸 ✨️🏠❇️Free美国_1_USAI'},
            {'cc': 'HK', 'is_landing': False, 'is_key': True, 'speed_mbps': 35.5, 'delay': 45.0},
            {'cc': 'TW', 'is_landing': False, 'is_fast': True, 'speed_mbps': 24.0, 'delay': 62.0},
            {'cc': 'JP', 'is_landing': True, 'is_fast': True, 'speed_mbps': 18.0, 'delay': 95.0},
            {'cc': 'SG', 'is_landing': False, 'is_fast': True, 'speed_mbps': 39.8, 'delay': 55.0},
        ]
        s = summarize_focus_targets(sample)
        self.assertEqual((s['us']['total'], s['us']['residential'], s['us']['usai'], s['us']['sparkle']), (1, 1, 1, 1))
        self.assertEqual((s['apac_direct']['HK']['key'], s['apac_direct']['HK']['best_direct_mbps']), (1, 35.5))
        self.assertEqual(s['apac_direct']['TW']['min_direct_delay_ms'], 62)
        self.assertEqual((s['apac_direct']['JP']['direct'], s['apac_direct']['JP']['landing']), (0, 1))
        self.assertEqual(s['apac_direct']['SG']['fast'], 1)


if __name__ == "__main__":
    unittest.main()
