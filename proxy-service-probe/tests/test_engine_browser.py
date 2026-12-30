# -*- coding: utf-8 -*-
"""浏览器检测：出口证据、预算内的视频调度与提前停止、免盾错误页、播放计时观察脚本、常驻浏览器池。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from engine import browser as bmod
from engine.browser import BrowserPool, plan_video_wait, youtube_check


def fake_browser():
    context = SimpleNamespace(close=AsyncMock())
    return SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock(),
                           is_connected=lambda: True), context


class BrowserEgressTests(unittest.IsolatedAsyncioTestCase):
    async def run_probe(self, before, after, samples=None, preflight=None):
        fb, context = fake_browser()
        samples = samples or [{'status': 'passed', 'played': 10.1}, {'status': 'passed', 'played': 10.1}]
        single = AsyncMock(side_effect=samples)
        preflight_res = preflight or {'status': 'passed', 'passed_count': 2, 'samples': []}
        with patch.object(bmod, '_get_context_ip', AsyncMock(side_effect=[before, after])), \
                patch.object(bmod, 'probe_youtube_anonymous', return_value=preflight_res), \
                patch.object(bmod, 'probe_single_video', single):
            result = await youtube_check(fb, 'http://127.0.0.1:40000', expected_ip='1.1.1.1',
                                         videos=('jNQXAC9IVRw', 'YE7VzlLtp-4', 'M7lc1UVf-VE'))
        context.close.assert_awaited_once()
        return result, single

    async def test_http_preflight_bot_wall_fails_fast_without_playing(self):
        bot = {'status': 'bot_required', 'passed_count': 0, 'samples': [{'status': 'bot_required'}]}
        result, single = await self.run_probe('1.1.1.1', '1.1.1.1', preflight=bot)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], 'http_preflight_bot_required')
        self.assertEqual(single.await_count, 0)

    async def test_missing_browser_exit_before_playback_does_not_pass(self):
        result, _ = await self.run_probe(None, '1.1.1.1')
        self.assertEqual((result['status'], result['reason'], result['samples']), ('failed', 'browser_egress_unverified', []))

    async def test_missing_browser_exit_after_playback_does_not_pass(self):
        result, _ = await self.run_probe('1.1.1.1', None)
        self.assertNotEqual(result['status'], 'passed')
        self.assertEqual(len(result['samples']), 2)
        self.assertFalse(result['egress']['verified'])

    async def test_changed_browser_exit_never_passes(self):
        result, _ = await self.run_probe('1.1.1.1', '8.8.8.8')
        self.assertNotEqual(result['status'], 'passed')

    async def test_verified_two_video_run_passes(self):
        result, single = await self.run_probe('1.1.1.1', '1.1.1.1')
        self.assertEqual(result['status'], 'passed')
        self.assertTrue(result['egress']['verified'])
        self.assertEqual(single.await_count, 2)

    async def test_stop_when_two_cannot_pass(self):
        failed = {'status': 'failed', 'played': 3}
        result, single = await self.run_probe('1.1.1.1', '1.1.1.1', samples=[failed, failed, failed])
        self.assertEqual(single.await_count, 2)  # 两个失败后第三个已不可能凑够 2 个通过
        self.assertEqual(result['status'], 'failed')

    async def test_browser_ip_rejects_html_and_uses_independent_fallback(self):
        responses = [SimpleNamespace(status=200, text=AsyncMock(return_value='<html>error from 9.9.9.9</html>')),
                     SimpleNamespace(status=200, text=AsyncMock(return_value='8.8.8.8\n'))]
        page = SimpleNamespace(goto=AsyncMock(side_effect=responses), close=AsyncMock())
        context = SimpleNamespace(new_page=AsyncMock(return_value=page))
        self.assertEqual(await bmod._get_context_ip(context), '8.8.8.8')
        page.close.assert_awaited_once()


class PlanTests(unittest.TestCase):
    def test_wait_fits_budget(self):
        self.assertEqual(plan_video_wait(62, 3, 2), 20.0)
        self.assertEqual(plan_video_wait(32, 2, 2), 17.0)
        self.assertIsNone(plan_video_wait(25, 2, 2))
        self.assertIsNone(plan_video_wait(60, 1, 2))
        self.assertIsNone(plan_video_wait(60, 3, 0))


class PoolTests(unittest.TestCase):
    def test_pool_reuses_one_browser_and_reports_unknown_on_failure(self):
        launches = []

        async def launcher():
            fb, _ = fake_browser()
            launches.append(fb)
            return fb

        pool = BrowserPool(1, launcher=launcher)
        try:
            with patch.object(bmod, 'youtube_check', AsyncMock(return_value={'status': 'passed'})),                     patch.object(bmod, 'shield_check', AsyncMock(return_value={'cloudflare': {'status': 'passed'}})):
                first = pool.run('http://127.0.0.1:1', '1.1.1.1')
                second = pool.run('http://127.0.0.1:2', '1.1.1.1', shield=False)
            self.assertEqual(first, {'youtube': {'status': 'passed'}, 'shield': {'cloudflare': {'status': 'passed'}}})
            self.assertIsNone(second['shield'])
            self.assertEqual(len(launches), 1)
        finally:
            pool.close()

        async def broken():
            raise RuntimeError("no chromium")
        pool = BrowserPool(1, launcher=broken)
        try:
            res = pool.run('http://127.0.0.1:1', '1.1.1.1')
            self.assertEqual(res['youtube']['status'], 'unknown')
            self.assertEqual(res['shield']['cloudflare']['status'], 'unknown')
        finally:
            pool.close()


class ShieldBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_pages_with_brand_names_do_not_pass(self):
        target = {"name": "gemini", "url": "https://gemini.google.com/", "markers": ("gemini",)}
        for status in (429, 500, 503):
            with self.subTest(status=status):
                response = SimpleNamespace(status=status, headers={})
                page = SimpleNamespace(goto=AsyncMock(return_value=response),
                                       content=AsyncMock(return_value='<html>Gemini temporarily unavailable</html>'))
                context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
                browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
                result = await bmod._probe_one_browser(browser, 'http://127.0.0.1:40000', target)
                self.assertEqual(result['status'], 'unknown')
                self.assertEqual(result['http_status'], status)
                context.close.assert_awaited_once()

    async def test_shield_check_limits_concurrent_targets(self):
        import asyncio
        active = 0
        peak = 0
        targets = [{"name": f"t{i}", "url": f"https://t{i}.example/", "markers": ("ok",)} for i in range(5)]

        async def fake_probe(_browser, _proxy_url, target, wait_sec=8):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return {"status": "passed", "target": target["name"], "method": "browser"}

        with patch.object(bmod, "_probe_one_browser", side_effect=fake_probe):
            res = await bmod.shield_check(object(), "http://127.0.0.1:40000", targets=targets, concurrency=2)

        self.assertEqual(len(res), 5)
        self.assertLessEqual(peak, 2)
        self.assertEqual(peak, 2)


class PlaybackObserverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.driver = sync_playwright().start()
        try:
            cls.browser = cls.driver.chromium.launch(headless=True, channel='chromium')
        except Exception as error:
            cls.driver.stop()
            raise unittest.SkipTest(f'Full Chromium unavailable: {error}')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.driver.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_content('<video></video>')
        self.page.evaluate('''() => {
            window.state = {time: 1, paused: false, seeking: false, ready: 4, clock: 0};
            const video = document.querySelector('video');
            Object.defineProperties(video, {
                currentTime: {get: () => state.time}, paused: {get: () => state.paused},
                seeking: {get: () => state.seeking}, readyState: {get: () => state.ready}
            });
            video.play = () => Promise.resolve();
            window.setInterval = callback => {window.tick = callback; return 1;};
            Object.defineProperty(performance, 'now', {value: () => state.clock});
        }''')
        self.page.evaluate(bmod.OBSERVER_JS)
        self.page.evaluate('tick()')

    def tearDown(self):
        self.page.close()

    def tick(self, media_time, clock_ms, **values):
        return self.page.evaluate('''values => {
            Object.assign(state, values); tick(); return window.__yt_probe;
        }''', {'time': media_time, 'clock': clock_ms, **values})

    def test_normal_playback_accumulates_ten_real_seconds(self):
        for second in range(1, 12):
            result = self.tick(1 + second, second * 1000)
        self.assertGreaterEqual(result['playedSeconds'], 10)
        self.assertFalse(result['stalled'])

    def test_seek_jump_is_not_counted_as_playback(self):
        self.tick(501, 300)
        result = self.tick(501.3, 600)
        self.assertLess(result['playedSeconds'], 1)

    def test_buffering_never_counts_as_healthy_playback(self):
        for second in range(1, 12):
            result = self.tick(1 + second, second * 1000, ready=1)
        self.assertEqual(result['playedSeconds'], 0)
        self.assertTrue(result['stalled'])

    def test_advertisement_is_not_the_requested_video(self):
        self.page.evaluate("document.body.className = 'html5-video-player ad-showing'")
        for second in range(1, 12):
            result = self.tick(1 + second, second * 1000)
        self.assertEqual(result['playedSeconds'], 0)

    def test_ascii_apostrophe_bot_prompt_is_detected(self):
        self.page.evaluate('''document.body.append("Sign in to confirm you're not a bot")''')
        result = self.tick(2, 1000)
        self.assertTrue(result['botRequired'])

    def test_structured_playability_login_required_is_detected_without_english_text(self):
        self.page.evaluate('''window.ytInitialPlayerResponse = {
            playabilityStatus: {status: "LOGIN_REQUIRED", reason: "登录以确认你不是自动程序"}
        };''')
        result = self.tick(2, 1000)
        self.assertTrue(result['botRequired'])
        self.assertEqual(result['playabilityStatus'], 'LOGIN_REQUIRED')

    def test_structured_playability_unplayable_sets_player_error(self):
        self.page.evaluate('''window.ytInitialPlayerResponse = {
            playabilityStatus: {status: "UNPLAYABLE", reason: "Video unavailable"}
        };''')
        result = self.tick(2, 1000)
        self.assertTrue(result['playerError'])
        self.assertEqual(result['playabilityStatus'], 'UNPLAYABLE')


if __name__ == '__main__':
    unittest.main()
