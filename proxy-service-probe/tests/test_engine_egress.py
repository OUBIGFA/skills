# -*- coding: utf-8 -*-
"""出口与属地证据：Google 地区解析、多源 GeoIP 共识、仲裁规则、送中处理与出口编排。"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from engine import egress as geo
from engine.naming import Badges, format_name
from engine.verdict import Evidence, Options, decide


IP = '43.167.208.94'
IP2 = '8.8.8.8'
V6 = '2606:4700:4700::1111'


def record(provider, cc, ip=IP):
    return {'provider': provider, 'family': provider, 'status': 'ok', 'cc': cc, 'ip': ip}


def egress(ip=IP):
    family = 'ipv6' if ':' in ip else 'ipv4'
    result = {'ipv4': {'ip': None}, 'ipv6': {'ip': None}, 'observed_ips': [ip],
              'cf_trace': {'status': 'ok', 'ip': ip, 'loc': 'JP', 'colo': 'SIN', 'colo_cc': 'SG'}}
    result[family]['ip'] = ip
    return result


def info(cc='JP', ip=IP):
    records = [record('ipinfo', cc, ip), record('ipwhois', cc, ip)]
    return {**geo.geo_consensus(records), 'ip': ip, 'records': records}


VALID_GEMINI_PAGE = '<title>\u200eGoogle Gemini</title><script>window.WIZ_global_data = {};</script>'


class GoogleRegionTests(unittest.TestCase):
    def test_gemini_plain_escaped_and_whitespace(self):
        for text in [f'{VALID_GEMINI_PAGE} ,2,1,200,"JPN"',
                     VALID_GEMINI_PAGE + r' ,2,1,200,\"JPN\"',
                     f'{VALID_GEMINI_PAGE} , 2, 1, 200, "JPN"']:
            result = geo.parse_gemini_region(text)
            self.assertEqual(result['country_code'], 'JP')
            self.assertTrue(result['gemini_available'])
            self.assertEqual(result['gemini_reason'], 'region_page_ok')

    def test_ambiguous_or_invalid_gemini_is_unknown(self):
        self.assertIsNone(geo.parse_gemini_region(',2,1,200,"USA",2,1,200,"JPN"')['country_code'])
        self.assertIsNone(geo.parse_gemini_region(',2,1,200,"ZZZ"')['country_code'])

    def test_youtube_requires_unique_matching_pair(self):
        valid = '"INNERTUBE_CONTEXT_GL":"JP","countryCode":"JP"'
        self.assertEqual(geo.parse_youtube_region(valid)['country_code'], 'JP')
        for text in ['"INNERTUBE_CONTEXT_GL":"US"', valid + ',"countryCode":"US"',
                     '"INNERTUBE_CONTEXT_GL":"US","countryCode":"JP"', '<html>en-US</html>']:
            self.assertIsNone(geo.parse_youtube_region(text)['country_code'])

    @patch.object(geo, 'fetch_evidence')
    def test_no_google_com_us_vote_and_gemini_beats_yt_default(self, fetch):
        fetch.side_effect = [({'status': 'ok', 'http_status': 200}, f'{VALID_GEMINI_PAGE},2,1,200,"JPN"'),
                             ({'status': 'ok', 'http_status': 200}, '"INNERTUBE_CONTEXT_GL":"US"')]
        result = geo.probe_google_region({})
        self.assertEqual(result['country_code'], 'JP')
        self.assertEqual(result['source'], 'gemini_page')
        self.assertIsNone(result['details']['google_search'])
        self.assertTrue(result['gemini_available'])
        self.assertEqual(fetch.call_count, 2)

    @patch.object(geo, 'fetch_evidence')
    def test_china_cannot_be_outvoted(self, fetch):
        fetch.side_effect = [({'status': 'ok', 'http_status': 200}, f'{VALID_GEMINI_PAGE},2,1,200,"CHN"'),
                             ({'status': 'ok', 'http_status': 200}, '"INNERTUBE_CONTEXT_GL":"JP","countryCode":"JP"')]
        result = geo.probe_google_region({})
        self.assertEqual(result['country_code'], 'CN')
        self.assertTrue(result['is_sent_to_china'])
        self.assertTrue(result['conflict'])
        self.assertFalse(result['gemini_available'])
        self.assertEqual(result['gemini_reason'], 'google_region_cn')


class GeoEvidenceTests(unittest.TestCase):
    def test_reputation_score_is_strictly_validated(self):
        self.assertEqual(geo.valid_reputation_score(88), 88)
        for value in (True, "88", -1, 101, float("nan"), None):
            self.assertIsNone(geo.valid_reputation_score(value))

    def test_rotating_exit_reputation_uses_worst_complete_score(self):
        infos = {IP: {"reputation": {"score": 90}}, IP2: {"reputation": {"score": 35}}}
        result = geo.reputation_for_exits(infos, [IP, IP2])
        self.assertEqual(result["score"], 35)
        self.assertEqual(result["status"], "observed")
        result = geo.reputation_for_exits({IP: infos[IP]}, [IP, IP2])
        self.assertIsNone(result["score"])
        self.assertEqual(result["status"], "unknown")

    def test_free_tier_and_nested_ipapi_schema(self):
        for data in [{'ip': IP, 'country': 'Japan', 'asn': 'AS132203'},
                     {'ip': IP, 'location': {'country_code': 'JP'}, 'asn': {'country': 'SG'}}]:
            self.assertEqual(geo.parse_geo_record('ipapi.is', data, IP)['cc'], 'JP')
        self.assertEqual(geo.parse_geo_record('ipapi.is', {'ip': IP, 'location': None, 'asn': {'country': 'SG'}}, IP)['status'], 'invalid')

    def test_query_ip_binding_and_provider_errors(self):
        for data in [{'ip': IP2, 'country': 'US'}, {'country': 'JP'}, {'ip': IP, 'bogon': True},
                     {'ip': IP, 'error': 'rate limited'}, {'ip': IP, 'success': False}, []]:
            self.assertNotEqual(geo.parse_geo_record('ipinfo', data, IP)['status'], 'ok')
        self.assertEqual(geo.parse_geo_record('dbip', {'ipAddress': IP, 'countryCode': 'JP'}, IP)['cc'], 'JP')

    def test_public_ip_rejects_error_pages_and_private_addresses(self):
        for value in ['999.1.1.1', '192.168.0.1', 'error: 8.8.8.8', '::1', None, '100.64.0.1']:
            self.assertIsNone(geo.public_ip(value))
        self.assertEqual(geo.public_ip(V6), V6)

    def test_vote_tie_single_duplicate_family_and_no_country_blacklist(self):
        self.assertEqual(geo.geo_consensus([record('a', 'JP'), record('b', 'SG')])['country_code'], 'UNK')
        self.assertEqual(geo.geo_consensus([record('a', 'JP')])['country_code'], 'UNK')
        same = [record('a', 'JP'), {**record('mirror', 'JP'), 'family': 'a'}]
        self.assertEqual(geo.geo_consensus(same)['country_code'], 'UNK')
        self.assertEqual(geo.geo_consensus([record('a', 'SC'), record('b', 'SC')])['country_code'], 'SC')
        self.assertEqual(geo.geo_consensus([record('a', 'JP'), record('b', 'JP'), record('c', 'SG')])['confidence'], 'medium')

    def test_colo_not_a_vote_and_original_label_not_evidence(self):
        cf = {'status': 'ok', 'ip': IP, 'loc': 'SG', 'colo': 'SIN', 'colo_cc': 'SG'}
        result = geo.arbitrate_geo(cf, ip_info=info(), exit_ips=[IP], orig_cc='US')
        self.assertEqual(result['cc'], 'JP')
        self.assertTrue(result['conflict'])
        self.assertTrue(result['needs_review'])
        self.assertEqual(geo.arbitrate_geo(cf, exit_ips=[IP])['cc'], 'UNK')

    def test_dual_stack_cf_trace_votes_when_ip_in_exit_ips(self):
        cf = {'status': 'ok', 'ip': V6, 'loc': 'CN', 'colo': 'SJC'}
        ip_info = {'ip': IP, 'records': [{'provider': 'ipinfo', 'cc': 'CN', 'status': 'ok'}]}
        result = geo.arbitrate_geo(cf, ip_info=ip_info, exit_ips=[IP, V6])
        self.assertEqual(result['cc'], 'CN')
        self.assertEqual(result['votes'], {'CN': 2})

    def test_service_region_and_database_region_are_separate(self):
        google = {'country_code': 'JP', 'source': 'gemini_page'}
        result = geo.arbitrate_geo(google_region=google, ip_info=info('SG'), exit_ips=[IP])
        # 规则升级：属地认定分歧不再以谷歌兜底，不一致时以票数最多的为准 (GeoIP SG:2票 > Google JP:1票)
        self.assertEqual(result['cc'], 'SG')
        self.assertEqual(result['candidate_cc'], 'SG')
        self.assertEqual(result['basis'], 'majority_vote')
        self.assertEqual(result['geoip_cc'], 'SG')
        self.assertEqual(result['google_cc'], 'JP')
        self.assertTrue(result['is_inconsistent'])
        self.assertTrue(result['needs_review'])
        self.assertEqual(result['confidence'], 'low')

    def test_sent_to_china_preserves_korea_and_uses_existing_poison_policy(self):
        google = {'country_code': 'CN', 'source': 'gemini_page', 'is_sent_to_china': True}
        result = geo.arbitrate_geo(google_region=google, ip_info=info('KR'), exit_ips=[IP])
        self.assertEqual(result['cc'], 'KR')
        self.assertEqual(result['scope'], 'ip_geolocation')
        self.assertTrue(result['is_poisoned'])
        self.assertEqual(result['poison_tag'], '_⚠️CN')
        badges = decide(Evidence(proxy={'type': 'trojan'}, cc='KR', geo=result,
                                 ai={k: True for k in ('openai', 'claude', 'gemini', 'huggingface', 'grok', 'groq')},
                                 youtube=True), None, Options())
        self.assertFalse(badges.ai)
        badges.slot = 1
        self.assertEqual(format_name(badges), '🇰🇷 韩国_1_⚠️CN')
        self.assertEqual(format_name(Badges(cc='KR', slot=3, poison='CN')), '🇰🇷 韩国_3_⚠️CN')

    @patch.object(geo, 'query_ip_info', return_value=info('KR'))
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_changing_google_signal_is_not_used_to_rename(self, probe, google, lookup):
        google.side_effect = [{'country_code': 'TW', 'source': 'gemini_page'},
                              {'country_code': 'US', 'source': 'gemini_page'}]
        result = geo.probe_geolocation({})
        self.assertEqual(result['google_region']['status'], 'unstable')
        self.assertIsNone(result['google_region']['country_code'])
        self.assertEqual(result['cc'], 'KR')
        self.assertTrue(result['geo_decision']['needs_review'])
        self.assertEqual(google.call_count, 2)

    @staticmethod
    def google_obs(gemini=None, youtube=None):
        return {'country_code': gemini or youtube, 'details': {'gemini': gemini, 'youtube': youtube},
                'source': 'gemini_page' if gemini else 'youtube_premium' if youtube else None}

    @patch.object(geo, 'query_ip_info', return_value=info('SG'))
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_google_geoip_conflict_falls_back_to_gemini(self, probe, google, lookup):
        google.return_value = self.google_obs(gemini='JP', youtube='SG')
        decision = geo.probe_geolocation({})['geo_decision']
        # 规则升级：属地认定分歧不再以谷歌兜底，不一致时以票数最多的为准 (若平票则纯 GeoIP 共识优选)
        self.assertEqual((decision['cc'], decision['flag']), ('SG', geo.flag_emoji('SG')))
        self.assertEqual(decision['basis'], 'geoip_cf_consensus')
        self.assertTrue(decision['is_inconsistent'])
        self.assertTrue(decision['needs_review'])

    @patch.object(geo, 'query_ip_info', return_value=geo.empty_ip_info())
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_unstable_gemini_without_geoip_uses_latest_gemini(self, probe, google, lookup):
        google.side_effect = [{**self.google_obs(gemini='TW', youtube='US'), 'conflict': True},
                              self.google_obs(gemini='US')]
        result = geo.probe_geolocation({})
        self.assertEqual(result['google_region']['status'], 'unstable')
        self.assertEqual(result['cc'], 'US')
        self.assertEqual(result['geo_decision']['unknown_basis'], 'insufficient_or_conflicting_evidence')

    @patch.object(geo, 'query_ip_info', return_value=info('SG'))
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_youtube_region_is_fallback_when_gemini_missing(self, probe, google, lookup):
        google.return_value = self.google_obs(youtube='DE')
        decision = geo.probe_geolocation({})['geo_decision']
        # 规则升级：属地认定分歧不再以谷歌兜底，不一致时以票数最多的为准 (GeoIP SG:2票 > Google DE:1票)
        self.assertEqual((decision['cc'], decision['basis']), ('SG', 'majority_vote'))

    @patch.object(geo, 'query_ip_info', return_value=geo.empty_ip_info())
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_youtube_gl_signal_is_fallback_when_details_missing(self, probe, google, lookup):
        google.return_value = {
            'country_code': None, 'details': {'gemini': None, 'youtube': None}, 'source': None,
            'signals': {'youtube': {'gl': ['US'], 'country_codes': []}}
        }
        decision = geo.probe_geolocation({})['geo_decision']
        self.assertEqual((decision['cc'], decision['basis']), ('US', 'google_fallback_youtube'))

    @patch.object(geo, 'query_ip_info', return_value=geo.empty_ip_info())
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_without_any_google_region_stays_unknown(self, probe, google, lookup):
        google.return_value = self.google_obs()
        result = geo.probe_geolocation({})
        self.assertEqual(result['cc'], 'UNK')
        self.assertNotIn('unknown_basis', result['geo_decision'])

    @patch.object(geo, 'query_ip_info', return_value=info('KR'))
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress', return_value=egress())
    def test_known_geoip_country_is_not_overridden(self, probe, google, lookup):
        google.return_value = self.google_obs(gemini='KR')
        decision = geo.probe_geolocation({})['geo_decision']
        self.assertEqual(decision['cc'], 'KR')
        self.assertNotIn('unknown_basis', decision)

    def test_dual_stack_is_not_rotation(self):
        self.assertFalse(geo.arbitrate_geo(exit_ips=[IP, V6])['is_pool'])
        self.assertTrue(geo.arbitrate_geo(exit_ips=[IP, IP2])['is_pool'])

    @patch.object(geo, 'fetch_evidence')
    @patch.object(geo, 'probe_cloudflare_trace')
    def test_ipv6_cf_is_not_put_into_ipv4(self, cf, fetch):
        cf.return_value = {'status': 'ok', 'ip': V6}
        fetch.side_effect = [({'status': 'ok'}, json.dumps({'ip': IP})),
                             ({'status': 'ok'}, json.dumps({'ip': V6}))]
        result = geo.probe_egress({})
        self.assertEqual(result['ipv4']['ip'], IP)
        self.assertEqual(result['ipv6']['ip'], V6)
        self.assertEqual(set(result['observed_ips']), {IP, V6})

    @patch.object(geo, 'query_ip_info')
    @patch.object(geo, 'probe_google_region')
    @patch.object(geo, 'probe_egress')
    def test_orchestration_queries_all_exits_and_marks_rotation(self, probe, google, lookup):
        probe.side_effect = [egress(IP), egress(IP2)]
        google.return_value = {'country_code': 'JP', 'source': 'gemini_page'}
        lookup.side_effect = lambda ip, timeout: info('JP' if ip == IP else 'US', ip)
        result = geo.probe_geolocation({})
        self.assertEqual(set(result['ip_info_by_ip']), {IP, IP2})
        self.assertFalse(result['geo_decision']['egress_stable'])
        self.assertTrue(result['geo_decision']['is_pool'])
        self.assertTrue(result['geo_decision']['needs_review'])

    @patch.object(geo, 'fetch_evidence', return_value=({'status': 'error', 'error': 'http_429'}, ''))
    def test_outage_is_unknown_with_diagnostics(self, fetch):
        result = geo.query_ip_info(IP)
        self.assertEqual(result['country_code'], 'UNK')
        self.assertEqual(len(result['records']), 4)
        self.assertTrue(all(r['error'] == 'http_429' for r in result['records']))


class GeminiMarkerAndConsistencyTests(unittest.TestCase):
    def test_gemini_multi_signal_without_magic_flag(self):
        # 仅含地区码但缺少有效 Gemini 页面特征 (如空白/劫持页) -> 未知
        bare_us = geo.parse_gemini_region(',2,1,200,"USA"')
        self.assertIsNone(bare_us['gemini_available'])
        self.assertEqual(bare_us['gemini_reason'], 'page_marker_missing')

        # 有效跨语言页面特征 + 支持地区 (无需任何内部灰度标记编号) -> 通过
        ok_us = geo.parse_gemini_region(f'{VALID_GEMINI_PAGE},2,1,200,"USA"')
        self.assertTrue(ok_us['gemini_available'])
        self.assertEqual(ok_us['gemini_reason'], 'region_page_ok')

        # 受限国家即使页面正常也判定为封锁
        cn = geo.parse_gemini_region(f'{VALID_GEMINI_PAGE},2,1,200,"CHN"')
        self.assertFalse(cn['gemini_available'])
        self.assertEqual(cn['gemini_reason'], 'restricted_region')

        # 显式不支持提示优先判封锁
        denied = geo.parse_gemini_region(f'{VALID_GEMINI_PAGE} Gemini isn\'t currently supported in your country ,2,1,200,"USA"')
        self.assertFalse(denied['gemini_available'])
        self.assertEqual(denied['gemini_reason'], 'unsupported_text')

        # HTTP 403/451 或风控跳转 -> 封锁
        self.assertFalse(geo.parse_gemini_region('', http_status=403)['gemini_available'])
        self.assertEqual(geo.parse_gemini_region('', http_status=403)['gemini_reason'], 'http_blocked')
        self.assertFalse(geo.parse_gemini_region(VALID_GEMINI_PAGE, final_url='https://www.google.com/sorry/index')['gemini_available'])

        # 结合动态官方支持地区表：在表内且页面有效 -> 通过；不在表内 -> 封锁
        supported = frozenset({'US', 'HK', 'JP'})
        ok_hk = geo.parse_gemini_region(f'{VALID_GEMINI_PAGE},2,1,200,"HKG"', supported_countries=supported)
        self.assertTrue(ok_hk['gemini_available'])
        self.assertEqual(ok_hk['gemini_reason'], 'supported_region_page_ok')
        af = geo.parse_gemini_region(f'{VALID_GEMINI_PAGE},2,1,200,"AFG"', supported_countries=supported)
        self.assertFalse(af['gemini_available'])
        self.assertEqual(af['gemini_reason'], 'unsupported_region')

    def test_parse_gemini_supported_countries_excludes_workspace_only(self):
        sample = '''
        <ul>
          <li>Albania</li>
          <li>Hong Kong</li>
          <li>Kosovo</li>
          <li>Macau</li>
          <li>Mainland China (Workspace only)</li>
          <li>Sint Maarten</li>
          <li>U.S. Virgin Islands</li>
          <li>United States</li>
          <li>Zimbabwe</li>
        </ul>
        '''
        parsed = geo.parse_gemini_supported_countries(sample)
        self.assertTrue({'AL', 'HK', 'XK', 'MO', 'SX', 'VI', 'US', 'ZW'}.issubset(parsed))
        self.assertNotIn('CN', parsed)
        self.assertNotIn('RS', parsed)
        self.assertNotIn('NL', parsed)

    @patch.object(geo, 'fetch_evidence')
    def test_gemini_app_fallback_and_http_403(self, fetch):
        # 首页缺少有效页面特征时补探 /app?hl=en
        fetch.side_effect = [
            ({'status': 'ok', 'http_status': 200}, ',2,1,200,"USA"'),
            ({'status': 'ok', 'http_status': 200}, f'{VALID_GEMINI_PAGE},2,1,200,"USA"'),
            ({'status': 'ok', 'http_status': 200}, '"INNERTUBE_CONTEXT_GL":"US","countryCode":"US"'),
        ]
        result = geo.probe_google_region({})
        self.assertTrue(result['gemini_available'])
        self.assertEqual(result['gemini_reason'], 'region_page_ok')
        self.assertEqual(fetch.call_count, 3)

        # HTTP 403 直接判封锁，不补探 /app
        fetch.side_effect = [
            ({'status': 'error', 'http_status': 403}, ''),
            ({'status': 'ok', 'http_status': 200}, '"INNERTUBE_CONTEXT_GL":"US","countryCode":"US"'),
        ]
        result_403 = geo.probe_google_region({})
        self.assertFalse(result_403['gemini_available'])
        self.assertEqual(result_403['gemini_reason'], 'http_blocked')

    def test_inconsistency_reads_decision_not_name(self):
        self.assertFalse(geo.is_ip_region_inconsistent({'proxy': {'name': '🇲🇽 墨西哥_1_GOAI'},
                                                        'geo_decision': {'google_cc': 'MX', 'geoip_cc': 'MX'}}))
        self.assertTrue(geo.is_ip_region_inconsistent({'geo_decision': {'google_cc': 'US', 'geoip_cc': 'MX'}}))
        self.assertTrue(geo.is_ip_region_inconsistent({'geo_decision': {'is_inconsistent': True}}))


if __name__ == '__main__':
    unittest.main()
