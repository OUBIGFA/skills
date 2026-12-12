# -*- coding: utf-8 -*-
"""
浏览器检测：Playwright 完整 Chromium 的 YouTube 免登实播与五站免盾复核。

- 常驻浏览器池：每个服务工作线程借用一个常驻 Chromium，每个节点新建独立 context (代理按 context 设置，Cookie 不共享)，
  不再为每个节点启动两次浏览器；每处理 RESTART_EVERY 个节点重启一次实例。
- YouTube 判据不变 (2 个视频各健康播放 >= 10 秒、前后浏览器出口与节点出口一致)，按剩余预算分配每个视频的等待时间，
  已不可能凑够 2 个通过时立即停止；总预算 YOUTUBE_BUDGET 秒，不会再被整体超时丢成 unknown。
- 浏览器免盾五站并行打开。
"""
import asyncio
import json
import queue
import re
import threading
import time

from .egress import public_ip
from .services import SHIELD_TARGETS, classify_http_response

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"

# 注入给页面的 HTML5 播放观察脚本
OBSERVER_JS = """
(() => {
    const probe = window.__yt_probe = {
        playedSeconds: 0, lastTime: null, lastWall: null,
        stalled: true, readyState: 0, inAd: false,
        error: null, botRequired: false, signInRequired: false
    };
    let previousVideo = null;
    let lastTextCheck = null;
    const checkText = (now) => {
        const text = document.body ? document.body.innerText : "";
        if (/sign in to confirm you['’]re not a bot/i.test(text) || text.includes("正在验证您是否是真人")) {
            probe.botRequired = true;
        }
        if (/sign in to confirm your age|this video is age-restricted/i.test(text)) {
            probe.signInRequired = true;
        }
        lastTextCheck = now;
    };
    const check = () => {
        const now = performance.now();
        const video = document.querySelector('video');
        if (!video) {
            probe.stalled = true;
            probe.lastTime = probe.lastWall = null;
            checkText(now);
            return;
        }
        if (video !== previousVideo) {
            probe.lastTime = probe.lastWall = null;
            previousVideo = video;
        }
        const delta = probe.lastTime === null ? 0 : video.currentTime - probe.lastTime;
        const elapsed = probe.lastWall === null ? 0 : (now - probe.lastWall) / 1000;
        probe.readyState = video.readyState;
        probe.inAd = !!document.querySelector('.html5-video-player.ad-showing, .html5-video-player.ad-interrupting');
        probe.error = video.error ? video.error.code : null;
        const healthy = !video.paused && !video.seeking && video.readyState >= 3 && !probe.error && !probe.inAd;
        probe.stalled = !healthy || delta <= 0;
        if (!healthy || lastTextCheck === null || now - lastTextCheck >= 1000) {
            checkText(now);
        }
        // 只计健康实播，跳进度、广告或倍速不能伪造 10 秒观看；墙钟为计时上限。
        if (healthy && elapsed > 0 && delta > 0 && delta <= elapsed * 1.5 + 0.1) {
            probe.playedSeconds += Math.min(delta, elapsed);
        }
        probe.lastTime = video.currentTime;
        probe.lastWall = now;
        video.muted = true;
        if (video.paused && !video.ended) video.play().catch(() => {});
    };
    setInterval(check, 500);
})();
"""


async def _get_context_ip(context, expected_ip=None):
    """浏览器实际导航回显公网 IP；独立 HTTPS 端点兜底，拒绝从 HTML 错误页中抽取任意 IP。"""
    ipv6 = bool(expected_ip and ":" in expected_ip)
    urls = (("https://api6.ipify.org?format=json", "https://ipv6.icanhazip.com") if ipv6 else
            ("https://api.ipify.org?format=json", "https://ipv4.icanhazip.com"))
    page = await context.new_page()
    try:
        for url in urls:
            try:
                resp = await page.goto(url, timeout=8000, wait_until="domcontentloaded")
                if not resp or resp.status != 200:
                    continue
                text = await resp.text()
                if "format=json" in url:
                    data = json.loads(text)
                    value = data.get("ip") if isinstance(data, dict) else None
                else:
                    value = text
                ip = public_ip(value)
                if ip and (":" in ip) == ipv6:
                    return ip
            except Exception:
                continue
    finally:
        await page.close()
    return None


async def _probe_one_browser(browser, proxy_url, target, wait_sec=8):
    """在 Playwright Chromium 中测试单站。"""
    context = None
    try:
        context = await browser.new_context(
            proxy={"server": proxy_url, "bypass": "<-loopback>"},
            user_agent=UA,
            locale="en-US",
            viewport={"width": 1280, "height": 720}
        )
        page = await context.new_page()
        resp = await page.goto(target["url"], timeout=15000, wait_until="domcontentloaded")
        status = resp.status if resp else 0
        content = await page.content()

        classified = classify_http_response(status, resp.headers if resp else {}, content, target)
        if classified["status"] == "challenge":
            # 宽容等待自动解除挑战
            start_wait = time.monotonic()
            while time.monotonic() - start_wait < wait_sec:
                await asyncio.sleep(1.0)
                content = await page.content()
                if classify_http_response(200, {}, content, target)["status"] == "passed":
                    return {"status": "auto_passed", "reason": "challenge_resolved", "method": "browser"}
            return {"status": "challenge", "reason": "challenge_persisted", "method": "browser"}

        return {**classified, "http_status": status, "method": "browser"}
    except Exception as e:
        return {"status": "unknown", "reason": f"browser_error:{type(e).__name__}", "method": "browser"}
    finally:
        if context:
            await context.close()


YOUTUBE_VIDEO_IDS = ("jNQXAC9IVRw", "YE7VzlLtp-4", "M7lc1UVf-VE")
YOUTUBE_BUDGET = 75.0       # 单节点 YouTube 检测总预算 (秒)，含前后出口复核
VIDEO_MAX_WAIT = 20.0       # 单个视频最长等待
VIDEO_MIN_BUDGET = 15.0     # 一个视频至少需要的时间 (起播 + 10 秒健康播放)
PASSES_REQUIRED = 2
RESTART_EVERY = 50          # 每处理这么多节点重启一次 Chromium，回收内存
SHIELD_CONCURRENCY = 2      # 单浏览器实例内同时打开的免盾页面上限，避免 5 站全开打满 CPU
LAUNCH_ARGS = ["--disable-quic", "--disable-blink-features=AutomationControlled",
               "--autoplay-policy=no-user-gesture-required", "--mute-audio"]


def plan_video_wait(remaining, videos_left, passes_needed):
    """
    给下一个视频分配等待时间；剩余视频数或剩余预算已不可能凑够所需通过数时返回 None (提前停止)。
    预留后续每个所需视频的最低时间，保证总耗时不超过预算，不再因整体超时把结果丢成 unknown。
    """
    if passes_needed <= 0 or passes_needed > videos_left:
        return None
    usable = remaining - (passes_needed - 1) * VIDEO_MIN_BUDGET
    if usable < VIDEO_MIN_BUDGET:
        return None
    return min(VIDEO_MAX_WAIT, usable)


async def probe_single_video(context, video_id, target_duration=10.0, max_wait=VIDEO_MAX_WAIT):
    """单个视频免登录实播：导航与播放共用 max_wait 秒。"""
    page = await context.new_page()
    url = f"https://www.youtube.com/watch?v={video_id}&hl=en"
    deadline = time.monotonic() + max_wait
    try:
        await page.add_init_script(OBSERVER_JS)
        response = await page.goto(url, timeout=int(max_wait * 1000), wait_until="domcontentloaded")
        if response and response.status == 429:
            return {"status": "rate_limited", "reason": "http_429", "played": 0}
        # 单个按钮缺失不能阻止后续 Cookie 同意按钮；不点击会把已播放视频暂停的控制条按钮
        for selector in ("button[aria-label*='Accept']", "button[aria-label*='Agree']", ".ytp-large-play-button"):
            try:
                btn = page.locator(selector).first
                if await btn.is_visible():
                    await btn.click(timeout=1500)
            except Exception:
                continue
        try:
            consent = page.get_by_role("button", name=re.compile(r"^(Accept all|I agree|Agree)$", re.I)).first
            if await consent.is_visible():
                await consent.click(timeout=1500)
        except Exception:
            pass
        status = {}
        while time.monotonic() < deadline:
            status = await page.evaluate("() => window.__yt_probe") or {}
            if status.get("botRequired"):
                return {"status": "bot_required", "reason": "bot_verification_required", "played": 0}
            if status.get("signInRequired"):
                return {"status": "sign_in_required", "reason": "login_prompted", "played": 0}
            played = status.get("playedSeconds", 0)
            if played >= target_duration and status.get("readyState", 0) >= 3 and not status.get("stalled", True):
                return {"status": "passed", "reason": "video_played_cleanly", "played": round(played, 1),
                        "ready_state": status["readyState"]}
            await asyncio.sleep(0.5)
        return {"status": "failed", "reason": "playback_timeout_or_buffering",
                "played": round(status.get("playedSeconds", 0), 1), "ready_state": status.get("readyState")}
    except Exception as e:
        return {"status": "unknown", "reason": f"error:{type(e).__name__}", "played": 0}
    finally:
        await page.close()


async def youtube_check(browser, proxy_url, expected_ip=None, budget=YOUTUBE_BUDGET, videos=YOUTUBE_VIDEO_IDS):
    """两个视频健康播放 + 播放前后浏览器出口与节点出口一致；任何出口证据缺失都不能判通过。"""
    started = time.monotonic()
    results = []
    expected = public_ip(expected_ip)
    egress = {"expected": expected, "before": None, "after": None, "verified": False}

    def unverified(phase):
        return {"status": "failed", "reason": "browser_egress_unverified", "phase": phase,
                "passed_count": sum(r["status"] == "passed" for r in results), "samples": results,
                "egress": dict(egress)}

    if expected_ip and not expected:
        return unverified("invalid_expected_ip")
    context = await browser.new_context(proxy={"server": proxy_url, "bypass": "<-loopback>"}, user_agent=UA,
                                        locale="en-US", viewport={"width": 640, "height": 360})
    try:
        egress["before"] = await _get_context_ip(context, expected_ip=expected)
        if not egress["before"] or (expected and egress["before"] != expected):
            return unverified("before")
        for index, vid in enumerate(videos):
            passes = sum(r["status"] == "passed" for r in results)
            # 预留 10 秒给播放后的出口复核
            remaining = budget - (time.monotonic() - started) - 10.0
            wait = plan_video_wait(remaining, len(videos) - index, PASSES_REQUIRED - passes)
            if wait is None:
                break
            res = await probe_single_video(context, vid, max_wait=wait)
            res["video_id"] = vid
            results.append(res)
            if res["status"] in ("bot_required", "sign_in_required", "rate_limited"):
                break
        egress["after"] = await _get_context_ip(context, expected_ip=expected)
        if not egress["after"] or egress["after"] != egress["before"]:
            return unverified("after")
        egress["verified"] = True
    finally:
        await context.close()
    passed_count = sum(r["status"] == "passed" for r in results)
    return {"status": "passed" if passed_count >= PASSES_REQUIRED else "failed", "passed_count": passed_count,
            "samples": results, "egress": egress,
            "reason": "two_videos_played_cleanly" if passed_count >= PASSES_REQUIRED else "insufficient_passed_samples",
            "seconds": round(time.monotonic() - started, 1)}


async def shield_check(browser, proxy_url, targets=SHIELD_TARGETS, concurrency=SHIELD_CONCURRENCY):
    """浏览器免盾复核：各站独立 context 受并发上限控制，避免单实例渲染进程过载。"""
    sem = asyncio.Semaphore(max(1, concurrency))

    async def run_one(target):
        async with sem:
            return await _probe_one_browser(browser, proxy_url, target)

    results = await asyncio.gather(*(run_one(t) for t in targets))
    return {t["name"]: r for t, r in zip(targets, results)}


class BrowserWorker:
    """一个常驻 Chromium：独立线程运行事件循环，Playwright 对象只在该线程内使用。"""

    def __init__(self, launcher=None):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="browser-worker")
        self._thread.start()
        self._launcher = launcher or self._launch
        self._playwright = None
        self._browser = None
        self._uses = 0

    async def _launch(self):
        from playwright.async_api import async_playwright
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        return await self._playwright.chromium.launch(headless=True, channel="chromium", args=LAUNCH_ARGS)

    async def _ensure(self):
        if self._browser is not None and (self._uses >= RESTART_EVERY or not self._browser.is_connected()):
            await self._close_browser()
        if self._browser is None:
            self._browser = await self._launcher()
            self._uses = 0
        self._uses += 1
        return self._browser

    async def _close_browser(self):
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None

    def call(self, coro_fn, timeout):
        """在本线程浏览器上执行 coro_fn(browser)；浏览器启动失败抛出原异常。"""
        async def runner():
            return await coro_fn(await self._ensure())
        return asyncio.run_coroutine_threadsafe(runner(), self._loop).result(timeout)

    def close(self):
        async def shutdown():
            await self._close_browser()
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None
        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(15)
        except Exception:
            pass
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)


class BrowserPool:
    """服务检测工作线程共享的浏览器池：每次检测借用一个常驻实例，同一节点的 YouTube 与免盾并行跑在同一实例上。"""

    def __init__(self, size, launcher=None):
        self._idle = queue.Queue()
        self._workers = [BrowserWorker(launcher) for _ in range(max(1, size))]
        for worker in self._workers:
            self._idle.put(worker)

    def run(self, proxy_url, expected_ip=None, youtube=True, shield=True, budget=YOUTUBE_BUDGET):
        """返回 {"youtube": 结果或 None, "shield": 结果或 None}；浏览器不可用时给出 unknown 而不是通过。"""
        async def both(browser):
            jobs = [youtube_check(browser, proxy_url, expected_ip, budget) if youtube else None,
                    shield_check(browser, proxy_url) if shield else None]
            done = await asyncio.gather(*(j for j in jobs if j is not None))
            it = iter(done)
            return {"youtube": next(it) if youtube else None, "shield": next(it) if shield else None}

        worker = self._idle.get()
        try:
            return worker.call(both, timeout=budget + 30)
        except Exception as e:
            reason = f"playwright_unavailable:{type(e).__name__}"
            return {"youtube": {"status": "unknown", "passed_count": 0, "samples": [], "reason": reason} if youtube else None,
                    "shield": {t["name"]: {"status": "unknown", "reason": reason, "method": "none"}
                               for t in SHIELD_TARGETS} if shield else None}
        finally:
            self._idle.put(worker)

    def close(self):
        for worker in self._workers:
            worker.close()
