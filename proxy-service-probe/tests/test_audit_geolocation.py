# -*- coding: utf-8 -*-
"""属地抽查工具：ip.cx 解析绑定当前出口、可复现抽样、独立复核结论。"""
import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from audit_geolocation import parse_ipcx, review_status, select_sample

IP = '43.167.208.94'
IP2 = '8.8.8.8'


class AuditTests(unittest.TestCase):
    def test_ipcx_country_bound_to_current_ip(self):
        html = f'<span id="current-ip">{IP}</span><span>国家/地区</span><span class="dim mono">JP</span></div>'
        result = parse_ipcx(html)
        self.assertEqual(result['ip'], IP)
        self.assertEqual(result['country_code'], 'JP')
        self.assertEqual(parse_ipcx('Japan JP 8.8.8.8')['status'], 'missing_marker')

    def test_sampling_is_reproducible_and_preserves_input(self):
        proxies = [{'name': f'🇸🇬 新加坡_{i}', 'type': 'vless'} for i in range(25)]
        proxies += [{'name': '🇺🇸 链式_1', 'type': 'ss', 'dialer-proxy': 'front'}]
        before = deepcopy(proxies)
        selected = select_sample(proxies, 20, 42, ['🇸🇬 新加坡_4'])
        self.assertEqual(selected[0]['name'], '🇸🇬 新加坡_4')
        self.assertEqual(selected, select_sample(proxies, 20, 42, ['🇸🇬 新加坡_4']))
        self.assertEqual(proxies, before)
        self.assertEqual(len(selected), 20)
        self.assertTrue(all(not p.get('dialer-proxy') for p in selected))

    def test_independent_reviews_surface_a_country_correction(self):
        row = {'exit_ip': IP, 'cc': 'US', 'google_region': {'country_code': 'US'},
               'geo_decision': {'egress_stable': True, 'is_pool': False,
                                'observed_ips': [IP], 'conflict': False},
               'ipcx_review': {'ip': IP, 'country_code': 'JP'},
               'gemini_review': {'country_code': 'JP'}}
        from audit_geolocation import review_country
        self.assertEqual(review_country(row), 'JP')
        self.assertEqual(review_status(row), 'verified_correction')

    def test_failed_or_different_exit_is_not_verified(self):
        row = {'exit_ip': IP, 'cc': 'JP', 'google_region': {'country_code': 'JP'},
               'geo_decision': {'egress_stable': True, 'is_pool': False, 'observed_ips': [IP], 'conflict': False},
               'ipcx_review': {'ip': IP2, 'country_code': 'JP'}, 'gemini_review': {'country_code': 'JP'}}
        self.assertEqual(review_status(row), 'different_review_egress')
        row['ipcx_review'] = {'status': 'error'}
        self.assertEqual(review_status(row), 'insufficient_review_evidence')
        row['ipcx_review'] = {'ip': IP, 'country_code': 'JP'}
        self.assertEqual(review_status(row), 'verified')


if __name__ == '__main__':
    unittest.main()
