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
from .youtube import (DEFAULT_CONFIG as YT_CONFIG, build_browser_ua, classify_player_response,
                      probe_youtube_anonymous, resolve_probe_videos)

UA = build_browser_ua()

# 注入给页面的 HTML5 播放与结构化风控观察脚本
# 优先读取语言无关的 window.ytInitialPlayerResponse.playabilityStatus 与通用错误渲染器，
# 文本正则仅作为 DOM 缺失结构化对象时的兜底。
OBSERVER_JS = """
(() => {
    const probe = window.__yt_probe = {
        playedSeconds: 0, lastTime: null, lastWall: null,
        stalled: true, readyState: 0, inAd: false,
        error: null, botRequired: false, signInRequired: false,
        playabilityStatus: null, playabilityReason: null,
        playerError: false, errorText: ""
    };
    let previousVideo = null;
    let lastTextCheck = null;
    const checkPlayability = () => {
        const pr = window.ytInitialPlayerResponse;
        const ps = pr && pr.playabilityStatus ? pr.playabilityStatus : null;
        if (ps && ps.status) {
            const status = String(ps.status).toUpperCase();
            probe.playabilityStatus = status;
            probe.playabilityReason = ps.reason ? String(ps.reason) : "";
            if (status === "LOGIN_REQUIRED") {
                if (/not a bot|automated|自动程序|机器人|機器人/i.test(probe.playabilityReason)) {
                    probe.botRequired = true;
                } else {
                    probe.signInRequired = true;
                }
            } else if (status === "AGE_CHECK_REQUIRED") {
                probe.signInRequired = true;
            } else if (status !== "OK") {
                probe.playerError = true;
            }
        }
        const errEl = document.querySelector('yt-playability-error-supported-renderers, .ytp-error-content-wrap');
        if (errEl && errEl.offsetParent !== null && errEl.innerText && errEl.innerText.trim()) {
            probe.playerError = true;
            probe.errorText = errEl.innerText.trim().slice(0, 240);
        }
    };
    const checkText = (now) => {
        checkPlayability();
        const text = document.body ? document.body.innerText : "";
        if (/sign in to confirm you['’]re not a bot/i.test(text) || /自动程序|不是机器人|機器人/.test(text)) {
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


YOUTUBE_VIDEO_IDS = YT_CONFIG.fallback_video_ids
YOUTUBE_BUDGET = YT_CONFIG.budget       # 单节点 YouTube 检测总预算 (秒)，含前后出口复核
VIDEO_MAX_WAIT = YT_CONFIG.video_max_wait       # 单个视频最长等待
VIDEO_MIN_BUDGET = YT_CONFIG.video_min_budget     # 一个视频至少需要的时间 (起播 + 10 秒健康播放)
PASSES_REQUIRED = YT_CONFIG.browser_required_passes
RESTART_EVERY = 50          # 每处理这么多节点重启一次 Chromium，回收内存
SHIELD_CONCURRENCY = 2      # 单浏览器实例内同时打开的免盾页面上限，避免 5 站全开打满 CPU
LAUNCH_ARGS = ["--disable-quic", "--disable-blink-features=AutomationControlled",
               "--autoplay-policy=no-user-gesture-required", "--mute-audio"]


def _context_ua(browser):
    """动态读取当前 Chromium 版本构建 UA，避免硬编码版本漂移。"""
    ver = getattr(browser, "version", None)
    return build_browser_ua(ver if isinstance(ver, str) else None)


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


async def probe_single_video(context, video_id, target_duration=YT_CONFIG.play_seconds, max_wait=VIDEO_MAX_WAIT):
    """单个视频免登录实播：导航、/youtubei/v1/player 结构化拦截与播放共用 max_wait 秒。"""
    page = await context.new_page()
    url = YT_CONFIG.watch_url_template.format(video_id=video_id)
    deadline = time.monotonic() + max_wait
    api_checks = []
    pending_tasks = []

    async def _inspect_player_response(resp):
        try:
            payload = await resp.json()
            classified = classify_player_response(payload, http_status=resp.status, final_url=resp.url)
            api_checks.append(classified)
        except Exception:
            pass

    def _on_response(resp):
        if "/youtubei/v1/player" in getattr(resp, "url", ""):
            pending_tasks.append(asyncio.create_task(_inspect_player_response(resp)))

    try:
        if hasattr(page, "on"):
            page.on("response", _on_response)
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
        hard_fail = {"bot_required", "sign_in_required", "rate_limited", "blocked"}
        while time.monotonic() < deadline:
            bad_api = next((c for c in api_checks if c.get("status") in hard_fail), None)
            if bad_api:
                return {"status": bad_api["status"], "reason": bad_api.get("reason") or "api_player_blocked",
                        "playability_status": bad_api.get("playability_status"), "played": 0}
            status = await page.evaluate("() => window.__yt_probe") or {}
            if status.get("botRequired"):
                return {"status": "bot_required", "reason": status.get("playabilityReason") or "bot_verification_required",
                        "playability_status": status.get("playabilityStatus"), "played": 0}
            if status.get("signInRequired"):
                return {"status": "sign_in_required", "reason": status.get("playabilityReason") or "login_prompted",
                        "playability_status": status.get("playabilityStatus"), "played": 0}
            if status.get("playerError") and not status.get("playedSeconds"):
                return {"status": "unplayable", "reason": status.get("playabilityReason") or status.get("errorText") or "player_error",
                        "playability_status": status.get("playabilityStatus"), "played": 0}
            played = status.get("playedSeconds", 0)
            if played >= target_duration and status.get("readyState", 0) >= 3 and not status.get("stalled", True):
                return {"status": "passed", "reason": "video_played_cleanly", "played": round(played, 1),
                        "ready_state": status["readyState"], "playability_status": status.get("playabilityStatus")}
            await asyncio.sleep(0.5)
        return {"status": "failed", "reason": "playback_timeout_or_buffering",
                "played": round(status.get("playedSeconds", 0), 1), "ready_state": status.get("readyState"),
                "playability_status": status.get("playabilityStatus")}
    except Exception as e:
        return {"status": "unknown", "reason": f"error:{type(e).__name__}", "played": 0}
    finally:
        for task in pending_tasks:
            if not task.done():
                task.cancel()
        await page.close()


async def youtube_check(browser, proxy_url, expected_ip=None, budget=YOUTUBE_BUDGET, videos=None,
                        http_preflight=True):
    """
    双层验证：
    1. 播放前浏览器出口 IP 与节点出口一致；
    2. 匿名 HTTP ytInitialPlayerResponse 预检（语言无关，拦截灰名单/波动节点的 LOGIN_REQUIRED 机器人墙）；
    3. 真实 Chromium 播放 2 个视频各 >= 10 秒，同时拦截 /youtubei/v1/player 与 playabilityStatus；
    4. 播放后浏览器出口 IP 仍与播放前一致。
    """
    started = time.monotonic()
    results = []
    expected = public_ip(expected_ip)
    egress = {"expected": expected, "before": None, "after": None, "verified": False}
    chosen_videos = (
        list(videos) if videos is not None
        else await asyncio.to_thread(resolve_probe_videos, proxy_url, count=3, discover=True)
    )

    def unverified(phase):
        return {"status": "failed", "reason": "browser_egress_unverified", "phase": phase,
                "passed_count": sum(r["status"] == "passed" for r in results), "samples": results,
                "videos": chosen_videos, "egress": dict(egress)}

    if expected_ip and not expected:
        return unverified("invalid_expected_ip")
    ua = _context_ua(browser)
    preflight_res = None
    context = await browser.new_context(proxy={"server": proxy_url, "bypass": "<-loopback>"}, user_agent=ua,
                                        locale="en-US", viewport={"width": 640, "height": 360})
    try:
        egress["before"] = await _get_context_ip(context, expected_ip=expected)
        if not egress["before"] or (expected and egress["before"] != expected):
            return unverified("before")
        if http_preflight:
            preflight_res = await asyncio.to_thread(
                probe_youtube_anonymous, proxy_url, videos=chosen_videos, max_samples=PASSES_REQUIRED, discover=False
            )
            if preflight_res.get("status") in ("bot_required", "sign_in_required", "rate_limited", "blocked"):
                return {
                    "status": "failed",
                    "passed_count": 0,
                    "samples": preflight_res.get("samples") or [],
                    "http_preflight": preflight_res,
                    "videos": chosen_videos,
                    "egress": dict(egress),
                    "reason": f"http_preflight_{preflight_res.get('status')}",
                    "seconds": round(time.monotonic() - started, 1),
                }
        for index, vid in enumerate(chosen_videos):
            passes = sum(r["status"] == "passed" for r in results)
            # 预留 10 秒给播放后的出口复核
            remaining = budget - (time.monotonic() - started) - 10.0
            wait = plan_video_wait(remaining, len(chosen_videos) - index, PASSES_REQUIRED - passes)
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
            "samples": results, "http_preflight": preflight_res, "videos": chosen_videos, "egress": egress,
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
