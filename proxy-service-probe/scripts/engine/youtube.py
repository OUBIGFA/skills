# -*- coding: utf-8 -*-
"""
YouTube 免登录播放检测通用模块（无硬编码版本/单一视频依赖，便于维护与升级）。

设计依据（对齐 yt-dlp / YouTube.js / NewPipe / Invidious 开源社区通用方案）：
1. 语言无关的结构化判据：优先解析 YouTube 服务端实时下发的 `ytInitialPlayerResponse` 与 `/youtubei/v1/player`
   中的 `playabilityStatus.status`（OK / LOGIN_REQUIRED / UNPLAYABLE / ERROR / AGE_CHECK_REQUIRED 等）
   与 `streamingData`（formats / adaptiveFormats / hlsManifestUrl / dashManifestUrl，兼容 SABR）；
   不再依赖容易失效的 16 KB 截断子串搜索或单一语言正则。
2. 流式早停读取：watch 页面通常 1.3~1.5 MB，`ytInitialPlayerResponse` 位于约 830~850 KB；
   流式解析一旦拿到完整 JSON 对象立即关闭连接，既避免漏判也节省带宽。
3. 动态视频发现：支持环境变量 `YOUTUBE_PROBE_VIDEOS` 覆盖；否则通过公开 RSS Feed / 搜索页动态发现
   常规公开 VOD 视频（跳过 Shorts 与直播），同轮运行内线程安全缓存，仅在发现失败时回退内置公共样本。
4. 浏览器 UA 自动匹配：根据 Playwright 实际 Chromium 版本动态生成干净的桌面 UA，不硬编码 Chrome 主版本号。
"""
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote_plus

import requests

from core.tls_fingerprint import is_curl_cffi_available

_DEFAULT_FALLBACK_VIDEOS = ("jNQXAC9IVRw", "YE7VzlLtp-4", "M7lc1UVf-VE")
_DEFAULT_RSS_FEEDS = (
    "https://www.youtube.com/feeds/videos.xml?channel_id=UC_x5XG1OV2P6uZZ5FSM9Ttw",
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCYO_jab_esuFRV4b17AJtAw",
)
_DEFAULT_SEARCH_QUERIES = ("blender open movie", "creative commons documentary")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_RSS_ENTRY_RE = re.compile(r"<entry\b.*?</entry>", re.S | re.I)
_RSS_VIDEO_ID_RE = re.compile(r"<yt:videoId>([A-Za-z0-9_-]{11})</yt:videoId>")
_RSS_SHORTS_LINK_RE = re.compile(r'href="[^"]*/shorts/', re.I)
_PLAYER_RESPONSE_MARKER = "ytInitialPlayerResponse"
_INITIAL_DATA_MARKER = "ytInitialData"
_BOT_REASON_HINT_RE = re.compile(r"not a bot|automated|自动程序|機器人|机器人|bot", re.I)

_DISCOVERY_LOCK = threading.Lock()
_DISCOVERED_CACHE: List[str] = []


@dataclass(frozen=True)
class YouTubeProbeConfig:
    """集中管理所有可调参数与环境变量覆盖点，方便后续维护升级。"""
    watch_url_template: str = "https://www.youtube.com/watch?v={video_id}"
    rss_feeds: Tuple[str, ...] = _DEFAULT_RSS_FEEDS
    search_queries: Tuple[str, ...] = _DEFAULT_SEARCH_QUERIES
    fallback_video_ids: Tuple[str, ...] = _DEFAULT_FALLBACK_VIDEOS
    http_max_bytes: int = 2 * 1024 * 1024   # 上限 2 MB；命中完整 JSON 后会立即早停
    http_chunk_size: int = 32 * 1024
    http_timeout: Tuple[float, float] = (4.0, 10.0)
    http_required_passes: int = 2
    browser_required_passes: int = 2
    play_seconds: float = 10.0
    budget: float = 75.0
    video_max_wait: float = 20.0
    video_min_budget: float = 15.0
    min_vod_seconds: int = 15
    max_vod_seconds: int = 1800

    @classmethod
    def from_env(cls) -> "YouTubeProbeConfig":
        watch_tpl = os.environ.get("YOUTUBE_WATCH_URL", cls.watch_url_template).strip() or cls.watch_url_template
        env_feeds = _split_csv(os.environ.get("YOUTUBE_FEED_URLS"))
        env_queries = _split_csv(os.environ.get("YOUTUBE_SEARCH_QUERIES"))
        env_videos = tuple(v for v in _split_csv(os.environ.get("YOUTUBE_PROBE_VIDEOS")) if _VIDEO_ID_RE.match(v))
        max_bytes = _int_env("YOUTUBE_HTTP_MAX_BYTES", cls.http_max_bytes, min_val=64 * 1024)
        return cls(
            watch_url_template=watch_tpl,
            rss_feeds=env_feeds or cls.rss_feeds,
            search_queries=env_queries or cls.search_queries,
            fallback_video_ids=env_videos or cls.fallback_video_ids,
            http_max_bytes=max_bytes,
        )


DEFAULT_CONFIG = YouTubeProbeConfig()


def _split_csv(raw: Optional[str]) -> Tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _int_env(name: str, default: int, min_val: int = 0) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return max(min_val, int(raw))
    except ValueError:
        return default


def build_browser_ua(chromium_version: Optional[str] = None) -> str:
    """根据实际运行的 Chromium 版本动态生成干净 UA，避免硬编码主版本漂移。"""
    major = "140"
    if chromium_version:
        m = re.match(r"(\d+)", str(chromium_version).strip())
        if m:
            major = m.group(1)
    return (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def _normalize_proxies(proxy: Any) -> Optional[Dict[str, str]]:
    if not proxy:
        return None
    if isinstance(proxy, str):
        return {"http": proxy, "https": proxy}
    if isinstance(proxy, dict):
        return dict(proxy)
    return None


def _proxy_url(proxy: Any) -> Optional[str]:
    if not proxy:
        return None
    if isinstance(proxy, str):
        return proxy
    if isinstance(proxy, dict):
        return proxy.get("https") or proxy.get("http") or proxy.get("all")
    return None


def extract_json_after_marker(text: str, marker: str = _PLAYER_RESPONSE_MARKER) -> Optional[Dict[str, Any]]:
    """
    在 HTML 文本中定位 marker 后的第一个 JSON 对象并用 raw_decode 平衡解析。
    不依赖脆性的分号/脚本标签正则，兼容嵌套对象、字符串内分号与压缩变化。
    """
    if not text or not marker:
        return None
    pos = 0
    decoder = json.JSONDecoder()
    while True:
        idx = text.find(marker, pos)
        if idx < 0:
            return None
        brace = text.find("{", idx + len(marker))
        if brace < 0:
            return None
        # 避免跨太远误命中其它 JSON（如函数定义后很远的 script）
        between = text[idx + len(marker):brace]
        if len(between) > 64 or "</script>" in between.lower():
            pos = idx + len(marker)
            continue
        try:
            obj, _ = decoder.raw_decode(text, brace)
        except ValueError:
            # 可能是流式读取尚未收完对象，直接返回 None 等待更多字节
            return None
        if isinstance(obj, dict):
            return obj
        pos = idx + len(marker)


def _extract_error_screen_text(playability: Dict[str, Any]) -> str:
    """从 errorScreen.playerErrorMessageRenderer 提取可读诊断原因（仅用于诊断，不作硬匹配门槛）。"""
    renderer = ((playability.get("errorScreen") or {}).get("playerErrorMessageRenderer") or {})
    for key in ("reason", "subreason"):
        node = renderer.get(key)
        if isinstance(node, dict):
            if node.get("simpleText"):
                return str(node["simpleText"])
            runs = node.get("runs")
            if isinstance(runs, list):
                joined = "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict)).strip()
                if joined:
                    return joined
    return ""


def _has_playable_streams(streaming_data: Any) -> Tuple[bool, int, bool]:
    """检查 streamingData 是否存在可用媒体源（兼容 formats / adaptiveFormats / HLS / DASH / SABR）。"""
    if not isinstance(streaming_data, dict):
        return False, 0, False
    formats = streaming_data.get("formats") or []
    adaptive = streaming_data.get("adaptiveFormats") or []
    n_fmt = (len(formats) if isinstance(formats, list) else 0) + (len(adaptive) if isinstance(adaptive, list) else 0)
    has_manifest = bool(streaming_data.get("hlsManifestUrl") or streaming_data.get("dashManifestUrl"))
    has_sabr = bool(streaming_data.get("serverAbrStreamingUrl"))
    return bool(n_fmt > 0 or has_manifest or has_sabr), n_fmt, has_sabr


def classify_player_response(
    player_response: Optional[Dict[str, Any]],
    *,
    http_status: int = 200,
    final_url: str = "",
) -> Dict[str, Any]:
    """
    语言无关的结构化判据：把 ytInitialPlayerResponse 或 /youtubei/v1/player 响应分类为统一结论。
    返回字段：status, playable, playability_status, reason, format_count, has_sabr, error_text。
    """
    url_lower = (final_url or "").lower()
    if http_status == 429 or "/sorry/" in url_lower:
        return {"status": "rate_limited", "playable": False, "playability_status": None,
                "reason": "http_429_or_sorry", "format_count": 0, "has_sabr": False, "error_text": ""}
    if http_status in (403, 451):
        return {"status": "blocked", "playable": False, "playability_status": None,
                "reason": f"http_{http_status}", "format_count": 0, "has_sabr": False, "error_text": ""}
    if "accounts.google.com" in url_lower:
        return {"status": "sign_in_required", "playable": False, "playability_status": None,
                "reason": "redirected_to_login", "format_count": 0, "has_sabr": False, "error_text": ""}
    if "consent.youtube.com" in url_lower:
        return {"status": "consent_required", "playable": False, "playability_status": None,
                "reason": "redirected_to_consent", "format_count": 0, "has_sabr": False, "error_text": ""}
    if not (200 <= http_status < 300):
        return {"status": "unknown", "playable": False, "playability_status": None,
                "reason": f"http_{http_status}", "format_count": 0, "has_sabr": False, "error_text": ""}
    if not isinstance(player_response, dict):
        return {"status": "unknown", "playable": False, "playability_status": None,
                "reason": "player_response_missing", "format_count": 0, "has_sabr": False, "error_text": ""}

    ps = player_response.get("playabilityStatus")
    if not isinstance(ps, dict):
        return {"status": "unknown", "playable": False, "playability_status": None,
                "reason": "playability_status_missing", "format_count": 0, "has_sabr": False, "error_text": ""}

    ps_status = str(ps.get("status") or "").strip().upper()
    ps_reason = str(ps.get("reason") or "").strip()
    error_text = _extract_error_screen_text(ps) or ps_reason

    if ps_status == "OK":
        has_media, n_fmt, has_sabr = _has_playable_streams(player_response.get("streamingData"))
        if not has_media:
            return {"status": "no_streams", "playable": False, "playability_status": ps_status,
                    "reason": "missing_streaming_data", "format_count": 0, "has_sabr": False, "error_text": error_text}
        return {"status": "passed", "playable": True, "playability_status": ps_status,
                "reason": "playability_ok", "format_count": n_fmt, "has_sabr": has_sabr, "error_text": ""}

    if ps_status == "LOGIN_REQUIRED":
        # 无论语言，LOGIN_REQUIRED 一律不可免登播放；附加标签仅用于区分机器人墙与一般登录限制
        is_bot = bool(_BOT_REASON_HINT_RE.search(f"{ps_reason} {error_text}"))
        return {
            "status": "bot_required" if is_bot else "sign_in_required",
            "playable": False,
            "playability_status": ps_status,
            "reason": ps_reason or ("bot_verification_required" if is_bot else "login_required"),
            "format_count": 0,
            "has_sabr": False,
            "error_text": error_text,
        }

    known_non_playable = {
        "UNPLAYABLE": "unplayable",
        "ERROR": "unplayable",
        "AGE_CHECK_REQUIRED": "sign_in_required",
        "CONTENT_CHECK_REQUIRED": "unplayable",
        "LIVE_STREAM_OFFLINE": "unplayable",
    }
    mapped = known_non_playable.get(ps_status, "unplayable")
    return {
        "status": mapped,
        "playable": False,
        "playability_status": ps_status or None,
        "reason": ps_reason or (ps_status.lower() if ps_status else "playability_not_ok"),
        "format_count": 0,
        "has_sabr": False,
        "error_text": error_text,
    }


def parse_rss_video_ids(xml_text: str) -> List[str]:
    """从 YouTube Atom RSS XML 提取非 Shorts 公开视频 ID。"""
    vids: List[str] = []
    for entry in _RSS_ENTRY_RE.findall(xml_text or ""):
        if _RSS_SHORTS_LINK_RE.search(entry):
            continue
        m = _RSS_VIDEO_ID_RE.search(entry)
        if m and m.group(1) not in vids:
            vids.append(m.group(1))
    return vids


def _parse_duration_seconds(length_text: str) -> Optional[int]:
    if not length_text:
        return None
    parts = [p.strip() for p in str(length_text).split(":")]
    if not parts or not all(p.isdigit() for p in parts):
        return None
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return total


def parse_search_video_ids(html_text: str, *, min_seconds: int = 15, max_seconds: int = 1800) -> List[str]:
    """从 YouTube 搜索页 ytInitialData 提取常规公开非直播 VOD 视频 ID。"""
    data = extract_json_after_marker(html_text, _INITIAL_DATA_MARKER)
    if not isinstance(data, dict):
        return []
    found: List[str] = []

    def walk(node: Any):
        if len(found) >= 12:
            return
        if isinstance(node, dict):
            vr = node.get("videoRenderer")
            if isinstance(vr, dict):
                vid = vr.get("videoId")
                length_obj = vr.get("lengthText") or {}
                length_str = length_obj.get("simpleText") or ""
                secs = _parse_duration_seconds(length_str)
                # 排除直播（无 lengthText）、过短 Shorts 及超长录像
                if (isinstance(vid, str) and _VIDEO_ID_RE.match(vid)
                        and secs is not None and min_seconds <= secs <= max_seconds
                        and vid not in found):
                    found.append(vid)
                return
            for val in node.values():
                walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def clear_discovered_videos_cache() -> None:
    """清空运行内动态发现的视频缓存（供测试或显式刷新使用）。"""
    with _DISCOVERY_LOCK:
        _DISCOVERED_CACHE.clear()


def discover_public_videos(
    proxy: Any = None,
    *,
    config: Optional[YouTubeProbeConfig] = None,
    needed: int = 3,
    timeout: Tuple[float, float] = (4.0, 8.0),
) -> List[str]:
    """通过 RSS Feed 与公开搜索页动态发现常规 VOD 视频 ID（不硬编码单一视频）。"""
    cfg = config or YouTubeProbeConfig.from_env()
    headers = {"User-Agent": build_browser_ua(), "Accept-Language": "en-US,en;q=0.9"}
    proxies = _normalize_proxies(proxy)
    discovered: List[str] = []
    with requests.Session() as session:
        session.trust_env = False
        for feed_url in cfg.rss_feeds:
            try:
                r = session.get(feed_url, proxies=proxies, timeout=timeout, headers=headers)
                if r.status_code != 200:
                    continue
                for vid in parse_rss_video_ids(r.text):
                    if vid not in discovered:
                        discovered.append(vid)
                if len(discovered) >= needed:
                    return discovered[:needed]
            except Exception:
                continue
        for query in cfg.search_queries:
            try:
                url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
                r = session.get(url, proxies=proxies, timeout=timeout, headers=headers)
                if r.status_code != 200:
                    continue
                for vid in parse_search_video_ids(r.text, min_seconds=cfg.min_vod_seconds,
                                                  max_seconds=cfg.max_vod_seconds):
                    if vid not in discovered:
                        discovered.append(vid)
                if len(discovered) >= needed:
                    return discovered[:needed]
            except Exception:
                continue
    return discovered


def resolve_probe_videos(
    proxy: Any = None,
    *,
    videos: Optional[Sequence[str]] = None,
    config: Optional[YouTubeProbeConfig] = None,
    count: int = 3,
    discover: bool = True,
) -> List[str]:
    """
    获取本轮测试使用的视频 ID 列表：
    1. 显式传入 `videos` 优先；
    2. 若设置了 `YOUTUBE_PROBE_VIDEOS` 环境变量则直接采用；
    3. 优先复用运行内缓存的动态发现视频（首次缺失且 `discover=True` 时拉取）；
    4. 不足部分以 `config.fallback_video_ids` 补齐。
    """
    if videos:
        return list(dict.fromkeys(videos))[:max(1, count)]
    env_override = tuple(v for v in _split_csv(os.environ.get("YOUTUBE_PROBE_VIDEOS")) if _VIDEO_ID_RE.match(v))
    if env_override:
        return list(dict.fromkeys(env_override))[:max(1, count)]
    cfg = config or YouTubeProbeConfig.from_env()
    with _DISCOVERY_LOCK:
        cached = list(_DISCOVERED_CACHE)
    if len(cached) < count and discover:
        found = discover_public_videos(proxy, config=cfg, needed=count)
        if found:
            with _DISCOVERY_LOCK:
                for vid in found:
                    if vid not in _DISCOVERED_CACHE:
                        _DISCOVERED_CACHE.append(vid)
                cached = list(_DISCOVERED_CACHE)
    merged = list(dict.fromkeys([*cached, *cfg.fallback_video_ids]))
    return merged[:max(1, count)]


def _read_player_response_stream(chunks, *, max_bytes: int) -> Optional[Dict[str, Any]]:
    """流式扫描字节块，命中完整 ytInitialPlayerResponse JSON 对象即早停返回。"""
    marker_bytes = _PLAYER_RESPONSE_MARKER.encode("ascii")
    buf = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        buf.extend(chunk)
        if marker_bytes in buf:
            text = buf.decode("utf-8", errors="ignore")
            pr = extract_json_after_marker(text, _PLAYER_RESPONSE_MARKER)
            if pr is not None:
                return pr
        if len(buf) >= max_bytes:
            break
    if marker_bytes not in buf:
        return None
    return extract_json_after_marker(buf.decode("utf-8", errors="ignore"), _PLAYER_RESPONSE_MARKER)


def _stream_watch_page(
    url: str,
    proxy: Any,
    *,
    headers: Dict[str, str],
    timeout: Tuple[float, float],
    max_bytes: int,
    chunk_size: int,
) -> Tuple[int, str, Optional[Dict[str, Any]], str]:
    """
    流式获取 YouTube watch 页面并早停提取 ytInitialPlayerResponse。
    返回 (http_status, final_url, player_response_or_None, engine)。
    优先使用 curl_cffi Chrome TLS/H2 仿真；不可用或失败时回退 requests.Session(trust_env=False)。
    """
    def _needs_body(status: int, final_url: str) -> bool:
        low = final_url.lower()
        return status == 200 and "/sorry/" not in low and "accounts.google.com" not in low and "consent.youtube.com" not in low

    if is_curl_cffi_available():
        try:
            import curl_cffi.requests as curl_requests  # type: ignore

            purl = _proxy_url(proxy)
            pdict = {"http": purl, "https": purl} if purl else None
            resp = curl_requests.get(
                url,
                headers=headers,
                proxies=pdict,
                timeout=timeout,
                impersonate="chrome131",
                stream=True,
                allow_redirects=True,
            )
            try:
                status = int(resp.status_code)
                final_url = str(getattr(resp, "url", url) or url)
                if not _needs_body(status, final_url):
                    return status, final_url, None, "curl_cffi"
                pr = _read_player_response_stream(resp.iter_content(chunk_size=chunk_size), max_bytes=max_bytes)
                return status, final_url, pr, "curl_cffi"
            finally:
                resp.close()
        except Exception:
            pass

    proxies = _normalize_proxies(proxy)
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, proxies=proxies, timeout=timeout, headers=headers,
                         stream=True, allow_redirects=True) as resp:
            status = int(resp.status_code)
            final_url = str(resp.url or url)
            if not _needs_body(status, final_url):
                return status, final_url, None, "requests"
            pr = _read_player_response_stream(resp.iter_content(chunk_size=chunk_size), max_bytes=max_bytes)
            return status, final_url, pr, "requests"


def probe_youtube_video_http(
    proxy: Any,
    video_id: str,
    *,
    config: Optional[YouTubeProbeConfig] = None,
    timeout: Optional[Tuple[float, float]] = None,
) -> Dict[str, Any]:
    """探测单个视频的匿名 HTTP ytInitialPlayerResponse（流式早停，无硬编码 16KB 截断）。"""
    cfg = config or YouTubeProbeConfig.from_env()
    url = cfg.watch_url_template.format(video_id=video_id)
    headers = {
        "User-Agent": build_browser_ua(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        status, final_url, pr, engine = _stream_watch_page(
            url, proxy, headers=headers, timeout=timeout or cfg.http_timeout,
            max_bytes=cfg.http_max_bytes, chunk_size=cfg.http_chunk_size,
        )
        classified = classify_player_response(pr, http_status=status, final_url=final_url)
        return {**classified, "video_id": video_id, "http_status": status, "engine": engine}
    except Exception as e:
        return {
            "status": "unknown",
            "playable": False,
            "playability_status": None,
            "reason": f"http_error:{type(e).__name__}",
            "format_count": 0,
            "has_sabr": False,
            "error_text": "",
            "video_id": video_id,
            "engine": "none",
        }


def probe_youtube_anonymous(
    proxy: Any,
    *,
    videos: Optional[Sequence[str]] = None,
    config: Optional[YouTubeProbeConfig] = None,
    max_samples: Optional[int] = None,
    timeout: Optional[Tuple[float, float]] = None,
    discover: bool = True,
) -> Dict[str, Any]:
    """
    严格多样本匿名 HTTP 预检：
    - 只要任一样本返回 bot_required / sign_in_required / rate_limited / blocked，立即判失败；
    - 全部待检样本均返回 playabilityStatus=OK 且含可用媒体流，才判通过；
    - 全部样本均因网络异常等返回 unknown 时，返回 unknown（不伪装为通过或硬封锁）。
    """
    cfg = config or YouTubeProbeConfig.from_env()
    required = max(1, max_samples if max_samples is not None else cfg.http_required_passes)
    chosen = resolve_probe_videos(proxy, videos=videos, config=cfg, count=required, discover=discover)
    samples: List[Dict[str, Any]] = []
    hard_fail_statuses = {"bot_required", "sign_in_required", "rate_limited", "blocked"}

    for vid in chosen[:required]:
        res = probe_youtube_video_http(proxy, vid, config=cfg, timeout=timeout)
        samples.append(res)
        if res["status"] in hard_fail_statuses:
            return {
                "status": res["status"],
                "passed_count": sum(1 for s in samples if s["status"] == "passed"),
                "samples": samples,
                "videos": chosen[:required],
                "reason": res["reason"],
                "playability_status": res.get("playability_status"),
                "method": "http_player_response",
            }

    passed = sum(1 for s in samples if s["status"] == "passed")
    if passed >= required:
        return {
            "status": "passed",
            "passed_count": passed,
            "samples": samples,
            "videos": chosen[:required],
            "reason": "all_player_responses_ok",
            "playability_status": "OK",
            "method": "http_player_response",
        }
    if samples and all(s["status"] == "unknown" for s in samples):
        return {
            "status": "unknown",
            "passed_count": 0,
            "samples": samples,
            "videos": chosen[:required],
            "reason": samples[0].get("reason") or "http_unknown",
            "playability_status": None,
            "method": "http_player_response",
        }
    first_bad = next((s for s in samples if s["status"] != "passed"), {})
    return {
        "status": first_bad.get("status") or "failed",
        "passed_count": passed,
        "samples": samples,
        "videos": chosen[:required],
        "reason": first_bad.get("reason") or "player_response_not_ok",
        "playability_status": first_bad.get("playability_status"),
        "method": "http_player_response",
    }
