# -*- coding: utf-8 -*-
"""
服务探针：AI 解锁、流媒体、WAF 免盾 (五站) 与汇总。全部经节点本地监听访问，按证据给出 passed / blocked / failed。

与旧实现的差异 (依据 lmc999/RegionRestrictionCheck 与 2026-11-22 本机实测)：
- Netflix：跟随跳转 (非美国地区先 301 到 /xx-yy/title/...)；授权片 81280792 (LEGO Ninjago) 或 70143836 (Breaking Bad)
  任一可看才授 _NF；两部都显示 "Oh no!" 为仅自制剧，不授 _NF。
- Disney+：跟随跳转，最终地址含 unavailable / preview 即不可用。
- Gemini：只认页面可用性标记 45631641 为 true；标记缺失记未知。
- Sentinel：匿名请求改用 backend-anon 端点并带 oai-device-id (backend-api 对匿名请求固定 401)，读取上限 256 KB
  (响应约 90 KB，16 KB 截断会导致 JSON 解析失败)；解析失败记 UNKNOWN，不再当作“无 PoW 直通”。
- Cloudflare trace 取不到时 WARP 状态记 None (未知)，不默认 off。
"""
import concurrent.futures
import json
import uuid
from typing import Any, Dict, Optional, Union

import requests

from core.tls_fingerprint import is_curl_cffi_available, request_streaming

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
SENTINEL_URL = "https://chatgpt.com/backend-anon/sentinel/chat-requirements"
SENTINEL_MAX_BODY = 256 * 1024
NETFLIX_LICENSED_TITLES = ("81280792", "70143836")


def probe_openai(proxies, timeout=(3.0, 6.0)):
    """检测 OpenAI / ChatGPT 解锁状态。"""
    session = requests.Session()
    session.trust_env = False
    result = {"status": "failed", "reason": "unknown"}

    try:
        # 1. 合规接口 (地区允许判定)
        comp_url = "https://api.openai.com/compliance/cookie_requirements"
        r_comp = session.get(comp_url, proxies=proxies, timeout=timeout, headers={"User-Agent": UA})
        if r_comp.status_code == 403:
            result.update(status="blocked", reason="unsupported_region")
            return result
        if r_comp.status_code != 200 or "cookie_consent_required" not in r_comp.text:
            result.update(status="failed", reason="compliance_check_failed")
            return result

        # 2. 状态接口或模型接口 (服务连通判定)
        mobile_url = "https://ios.chat.openai.com/public-api/mobile/server_status/v1"
        r_mobile = session.get(mobile_url, proxies=proxies, timeout=timeout,
                               headers={"User-Agent": "ChatGPT/1.2024.000"})
        if r_mobile.status_code == 200:
            result.update(status="passed", reason="expected_response")
            return result

        models_url = "https://api.openai.com/v1/models"
        r_models = session.get(models_url, proxies=proxies, timeout=timeout, headers={"User-Agent": UA})
        if r_models.status_code == 401:
            result.update(status="passed", reason="expected_auth_error")
            return result

        result.update(status="failed", reason=f"http_{r_models.status_code}")
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
        result.update(status="blocked", reason=f"timeout:{type(e).__name__}")
    except requests.exceptions.ConnectionError as e:
        result.update(status="blocked", reason=f"connection_error:{type(e).__name__}")
    except requests.RequestException as e:
        result.update(status="unknown", reason=f"request_error:{type(e).__name__}")
    finally:
        session.close()

    return result


def probe_claude(proxies, timeout=(3.0, 6.0)):
    """检测 Anthropic Claude 解锁状态。"""
    session = requests.Session()
    session.trust_env = False
    result = {"status": "failed", "reason": "unknown"}

    try:
        url = "https://api.anthropic.com/v1/models"
        resp = session.get(url, proxies=proxies, timeout=timeout, headers={"User-Agent": UA})
        if resp.status_code in (200, 401):
            result.update(status="passed", reason="expected_response")
        elif resp.status_code == 403:
            result.update(status="blocked", reason="region_unsupported")
        else:
            result.update(status="failed", reason=f"http_{resp.status_code}")
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
        result.update(status="blocked", reason=f"timeout:{type(e).__name__}")
    except requests.exceptions.ConnectionError as e:
        result.update(status="blocked", reason=f"connection_error:{type(e).__name__}")
    except requests.RequestException as e:
        result.update(status="unknown", reason=f"request_error:{type(e).__name__}")
    finally:
        session.close()

    return result


def probe_gemini(google_region_info):
    """Gemini：只认 Google 地区探测里解析到的可用性标记；送中直接判封锁，标记缺失记未知。"""
    info = google_region_info or {}
    if info.get("is_sent_to_china"):
        return {"status": "blocked", "reason": "google_region_cn"}
    avail = info.get("gemini_available")
    if avail is True:
        return {"status": "passed", "reason": "availability_marker_true"}
    if avail is False:
        return {"status": "blocked", "reason": "availability_marker_false"}
    return {"status": "unknown", "reason": "availability_marker_missing"}


def probe_groq(proxies, timeout=(3.0, 6.0)):
    """检测 Groq (console.groq.com / chat.groq.com / api.groq.com) 解锁状态。"""
    session = requests.Session()
    session.trust_env = False
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    result = {"status": "failed", "reason": "unknown"}

    try:
        # 1. 探测 console.groq.com
        r_console = session.get("https://console.groq.com/", proxies=proxies, timeout=timeout, headers=headers)
        if r_console.status_code == 403:
            if "Access denied" in r_console.text:
                result.update(status="blocked", reason="access_denied_403")
                return result
            if (r_console.headers.get("cf-mitigated") == "challenge"
                    or "cf-chl-" in r_console.text or "Just a moment" in r_console.text):
                result.update(status="blocked", reason="cloudflare_challenge")
                return result
            result.update(status="blocked", reason="http_403")
            return result

        # 2. 探测 chat.groq.com
        r_chat = session.get("https://chat.groq.com/", proxies=proxies, timeout=timeout, headers=headers)
        if r_chat.status_code == 403:
            if "Access denied" in r_chat.text:
                result.update(status="blocked", reason="chat_access_denied_403")
                return result
            if (r_chat.headers.get("cf-mitigated") == "challenge"
                    or "cf-chl-" in r_chat.text or "Just a moment" in r_chat.text):
                result.update(status="blocked", reason="chat_cloudflare_challenge")
                return result
            result.update(status="blocked", reason="chat_http_403")
            return result

        # 3. 辅助探测 api.groq.com (无Key时401为已穿透WAF抵达鉴权层，403为网关封锁)
        api_headers = {"User-Agent": UA, "Accept": "application/json"}
        r_api = session.get("https://api.groq.com/openai/v1/models", proxies=proxies, timeout=timeout, headers=api_headers)
        if r_api.status_code == 403 and "Access denied" in r_api.text:
            result.update(status="blocked", reason="api_access_denied_403")
            return result

        if r_console.status_code == 200 and r_chat.status_code == 200:
            result.update(status="passed", reason="expected_response")
            return result

        result.update(status="failed", reason=f"console_{r_console.status_code}_chat_{r_chat.status_code}")
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
        result.update(status="blocked", reason=f"timeout:{type(e).__name__}")
    except requests.exceptions.ConnectionError as e:
        result.update(status="blocked", reason=f"connection_error:{type(e).__name__}")
    except requests.RequestException as e:
        result.update(status="unknown", reason=f"request_error:{type(e).__name__}")
    finally:
        session.close()

    return result


def probe_huggingface(proxies, timeout=(3.0, 6.0)):
    """检测 Hugging Face (huggingface.co) 解锁状态 (Web 与 模型 API 双重验证)。"""
    session = requests.Session()
    session.trust_env = False
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    result = {"status": "failed", "reason": "unknown"}

    try:
        # 1. 探测 Web 门户
        r_web = session.get("https://huggingface.co/", proxies=proxies, timeout=timeout, headers=headers)
        if r_web.status_code in (403, 1020):
            result.update(status="blocked", reason=f"web_http_{r_web.status_code}")
            return result
        if (r_web.headers.get("cf-mitigated") == "challenge"
                or "cf-chl-" in r_web.text or "Just a moment" in r_web.text):
            result.update(status="blocked", reason="cloudflare_challenge")
            return result
        text_lower = r_web.text.lower()
        if r_web.status_code != 200 or ("huggingface" not in text_lower and "hugging face" not in text_lower):
            result.update(status="failed", reason=f"web_http_{r_web.status_code}")
            return result

        # 2. 探测公开轻量 API (避免静态 CDN 假 200 误判)
        r_api = session.get("https://huggingface.co/api/models?limit=1", proxies=proxies, timeout=timeout,
                            headers={"User-Agent": UA, "Accept": "application/json"})
        if r_api.status_code == 200:
            try:
                data = r_api.json()
                if isinstance(data, list) and len(data) > 0 and ("id" in data[0] or "modelId" in data[0] or "_id" in data[0]):
                    result.update(status="passed", reason="expected_response")
                    return result
            except Exception:
                pass
        elif r_api.status_code in (403, 1020):
            result.update(status="blocked", reason=f"api_http_{r_api.status_code}")
            return result

        result.update(status="failed", reason=f"api_check_failed_http_{r_api.status_code}")
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
        result.update(status="blocked", reason=f"timeout:{type(e).__name__}")
    except requests.exceptions.ConnectionError as e:
        result.update(status="blocked", reason=f"connection_error:{type(e).__name__}")
    except requests.RequestException as e:
        result.update(status="unknown", reason=f"request_error:{type(e).__name__}")
    finally:
        session.close()

    return result


def probe_grok(proxies, timeout=(3.0, 6.0)):
    """检测 xAI Grok (grok.com) 解锁状态。"""
    session = requests.Session()
    session.trust_env = False
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    result = {"status": "failed", "reason": "unknown"}

    try:
        # 1. 探测 grok.com 门户
        r_web = session.get("https://grok.com/", proxies=proxies, timeout=timeout, headers=headers)
        if r_web.status_code in (403, 451, 1020):
            result.update(status="blocked", reason=f"http_{r_web.status_code}")
            return result
        if (r_web.headers.get("cf-mitigated") == "challenge"
                or "cf-chl-" in r_web.text or "Just a moment" in r_web.text):
            result.update(status="blocked", reason="cloudflare_challenge")
            return result
        if "not available in your region" in r_web.text.lower() or "not available in your country" in r_web.text.lower():
            result.update(status="blocked", reason="region_unsupported")
            return result

        # 2. 辅助探测 api.x.ai 模型接口 (无密钥时返回 401 证明已成功触达 xAI 网关；403 为网关封锁)
        api_headers = {"User-Agent": UA, "Accept": "application/json"}
        r_api = session.get("https://api.x.ai/v1/models", proxies=proxies, timeout=timeout, headers=api_headers)
        if r_api.status_code in (403, 1020):
            result.update(status="blocked", reason=f"api_http_{r_api.status_code}")
            return result

        if r_web.status_code == 200:
            result.update(status="passed", reason="expected_response")
            return result

        result.update(status="failed", reason=f"http_{r_web.status_code}")
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
        result.update(status="blocked", reason=f"timeout:{type(e).__name__}")
    except requests.exceptions.ConnectionError as e:
        result.update(status="blocked", reason=f"connection_error:{type(e).__name__}")
    except requests.RequestException as e:
        result.update(status="unknown", reason=f"request_error:{type(e).__name__}")
    finally:
        session.close()

    return result


def probe_all_ai(proxies, google_region_info=None, timeout=(3.0, 6.0)):
    """
    测试全部 AI 平台并判定 AI 六大核心全解锁。
    涵盖: OpenAI/ChatGPT, Claude, Gemini, Groq, HuggingFace, Grok (xAI)。
    采用线程池并发探测，控制总检测耗时在最慢单个端点耗时内。
    """
    # Gemini 依赖已获得的 google_region_info 判断，无耗时网络请求
    gemini_res = probe_gemini(google_region_info)

    tasks = {
        "openai": lambda: probe_openai(proxies, timeout=timeout),
        "claude": lambda: probe_claude(proxies, timeout=timeout),
        "groq": lambda: probe_groq(proxies, timeout=timeout),
        "huggingface": lambda: probe_huggingface(proxies, timeout=timeout),
        "grok": lambda: probe_grok(proxies, timeout=timeout),
    }

    obs = {"gemini": gemini_res}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        future_map = {executor.submit(fn): name for name, fn in tasks.items()}
        for future in concurrent.futures.as_completed(future_map):
            name = future_map[future]
            try:
                obs[name] = future.result()
            except Exception as e:
                obs[name] = {"status": "unknown", "reason": f"thread_error:{type(e).__name__}"}

    is_cn = bool(google_region_info and google_region_info.get("is_sent_to_china"))
    details = {
        "openai": obs.get("openai", {}).get("status") == "passed",
        "claude": obs.get("claude", {}).get("status") == "passed",
        "gemini": obs.get("gemini", {}).get("status") == "passed",
        "groq": obs.get("groq", {}).get("status") == "passed",
        "huggingface": obs.get("huggingface", {}).get("status") == "passed",
        "grok": obs.get("grok", {}).get("status") == "passed",
    }

    # AI 全解锁核心5大平台: OpenAI, Claude, Gemini, HuggingFace, Grok (Groq 剔除出 AI 门槛，仅作综合全通加分)
    ai_core_keys = ("openai", "claude", "gemini", "huggingface", "grok")
    ai_core_passed = all(details[k] for k in ai_core_keys)
    ai_supported = (ai_core_passed and not is_cn)

    core_passed = sum(1 for k in ai_core_keys if details.get(k))
    core_total = len(ai_core_keys)
    failed_core_services = [k for k in ai_core_keys if not details.get(k)]

    summary = {
        "score": f"{core_passed}/{core_total}",
        "passed": core_passed,
        "total": core_total,
        "failed_services": failed_core_services,
        "ai_core_passed": ai_core_passed,
        "groq_passed": details.get("groq", False),
        "all_passed": sum(1 for v in details.values() if v),
        "all_total": len(details),
    }

    return {
        "details": details,
        "observations": obs,
        "summary": summary,
        "ai_supported": ai_supported,
    }


def classify_netflix(responses):
    """responses: [(状态码, 最终地址, 正文)]，依次对应 NETFLIX_LICENSED_TITLES。"""
    def watchable(status, url, text):
        return status == 200 and "/title/" in (url or "") and "Oh no!" not in (text or "")
    if any(watchable(*r) for r in responses):
        return {"status": "passed", "reason": "licensed_title_available"}
    if responses and all(r[0] == 200 and "Oh no!" in (r[2] or "") for r in responses):
        return {"status": "originals_only", "reason": "licensed_titles_unavailable"}
    if responses and all(r[0] in (403, 451) for r in responses):
        return {"status": "blocked", "reason": f"http_{responses[0][0]}"}
    return {"status": "failed", "reason": "statuses_" + "_".join(str(r[0]) for r in responses)}


def probe_netflix(proxies, timeout=(3.0, 6.0)):
    responses = []
    with requests.Session() as session:
        session.trust_env = False
        for title in NETFLIX_LICENSED_TITLES:
            try:
                resp = session.get(f"https://www.netflix.com/title/{title}", proxies=proxies, timeout=timeout,
                                   headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
                responses.append((resp.status_code, resp.url, resp.text))
            except requests.RequestException as e:
                return {"status": "unknown", "reason": f"request_error:{type(e).__name__}"}
            if classify_netflix(responses[-1:])["status"] == "passed":
                break  # 第一部已可看，无需再请求第二部
    return classify_netflix(responses)


def classify_disney(status, final_url, text):
    if status in (403, 451):
        return {"status": "blocked", "reason": f"http_{status}"}
    path = (final_url or "").lower()
    if "unavailable" in path or "preview" in path:
        return {"status": "blocked", "reason": "redirected_unavailable"}
    if "not available in your region" in (text or "").lower():
        return {"status": "blocked", "reason": "region_unsupported"}
    if status == 200:
        return {"status": "passed", "reason": "homepage_available"}
    return {"status": "failed", "reason": f"http_{status}"}


def probe_disney(proxies, timeout=(3.0, 6.0)):
    try:
        with requests.Session() as session:
            session.trust_env = False
            resp = session.get("https://www.disneyplus.com/", proxies=proxies, timeout=timeout,
                               headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
            return classify_disney(resp.status_code, resp.url, resp.text)
    except requests.RequestException as e:
        return {"status": "unknown", "reason": f"request_error:{type(e).__name__}"}


def probe_all_media(proxies, timeout=(3.0, 6.0)):
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        nf_f, dp_f = pool.submit(probe_netflix, proxies, timeout), pool.submit(probe_disney, proxies, timeout)
        nf, dp = nf_f.result(), dp_f.result()
    details = {"nf": nf["status"] == "passed", "dp": dp["status"] == "passed"}
    return {"details": details, "observations": {"nf": nf, "dp": dp}, "media_supported": any(details.values())}



def classify_sentinel(status_code, cf_mitigated, body_text):
    """按 proofofwork.difficulty 分级：>= 0x0ffff 满血 20 分，>= 0x10 轻度 12 分，更低为重度降智 6 分。"""
    if cf_mitigated or status_code in (403, 451):
        return {"level": "BLOCKED", "score": 0, "cf_mitigated": bool(cf_mitigated), "pow_difficulty": None,
                "degraded": True, "reason": "cf_mitigated_or_403"}
    if status_code != 200:
        return {"level": "BLOCKED", "score": 0, "cf_mitigated": False, "pow_difficulty": None, "degraded": True,
                "reason": f"http_{status_code}"}
    try:
        data = json.loads(body_text)
    except ValueError:
        return {"level": "UNKNOWN", "score": 0, "cf_mitigated": False, "pow_difficulty": None, "degraded": False,
                "reason": "invalid_json"}
    pow_obj = data.get("proofofwork") if isinstance(data, dict) else None
    diff_hex = (pow_obj or {}).get("difficulty")
    if not isinstance(diff_hex, str):
        return {"level": "PASS", "score": 20, "cf_mitigated": False, "pow_difficulty": "none", "degraded": False,
                "reason": "unconstrained_pass"}
    diff = int(diff_hex, 16)
    if diff >= 0x0ffff:
        level, score, degraded = "PASS", 20, False
    elif diff >= 0x00010:
        level, score, degraded = "DEGRADED_LIGHT", 12, False
    else:
        level, score, degraded = "DEGRADED_HEAVY", 6, True
    return {"level": level, "score": score, "cf_mitigated": False, "pow_difficulty": diff_hex, "degraded": degraded,
            "reason": level.lower()}


def probe_openai_sentinel(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5,
                          url: str = SENTINEL_URL) -> Dict[str, Any]:
    """探针 1：OpenAI Sentinel 匿名会话的 PoW 难度 (隐性降智量化)。"""
    try:
        resp = request_streaming(method="POST", url=url, proxy=proxy, json_data={},
                                 headers={"referer": "https://chatgpt.com/", "origin": "https://chatgpt.com",
                                          "oai-device-id": str(uuid.uuid4())},
                                 timeout=timeout, mode="fetch", max_body_bytes=SENTINEL_MAX_BODY)
    except Exception as e:
        return {"level": "BLOCKED", "score": 0, "cf_mitigated": False, "pow_difficulty": None, "degraded": True,
                "reason": f"request_error:{type(e).__name__}"}
    return classify_sentinel(resp.status_code, resp.is_cf_mitigated, resp.text)


def probe_google_youtube(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5) -> Dict[str, Any]:
    """
    探针 2: Google & YouTube 探针 (reCAPTCHA Enterprise 与机器人验证墙)。
    """
    google_sorry = False
    youtube_bot_wall = False

    # Google 搜索测验
    try:
        g_resp = request_streaming("GET", "https://www.google.com/search?q=ip&hl=en", proxy=proxy, timeout=timeout)
        if g_resp.is_google_sorry or g_resp.status_code == 429:
            google_sorry = True
        elif g_resp.status_code != 200:
            google_sorry = True
    except Exception:
        google_sorry = True

    # YouTube 播放测验
    try:
        yt_resp = request_streaming("GET", "https://www.youtube.com/watch?v=jNQXAC9IVRw", proxy=proxy, timeout=timeout)
        yt_lower = yt_resp.text.lower()
        if "login_required" in yt_lower or "confirm you’re not a bot" in yt_lower or "sign in to confirm" in yt_lower:
            youtube_bot_wall = True
        elif yt_resp.status_code not in (200, 302):
            youtube_bot_wall = True
    except Exception:
        youtube_bot_wall = True

    # 四级灰度
    if not google_sorry and not youtube_bot_wall:
        return {"level": "PASS", "score": 20, "google_sorry": False, "youtube_bot_wall": False}
    elif not youtube_bot_wall and google_sorry:
        return {"level": "DEGRADED", "score": 12, "google_sorry": True, "youtube_bot_wall": False}
    elif not google_sorry and youtube_bot_wall:
        return {"level": "SOFT_WALL", "score": 6, "google_sorry": False, "youtube_bot_wall": True}
    else:
        return {"level": "BLOCKED", "score": 0, "google_sorry": True, "youtube_bot_wall": True}


def probe_reddit_fastly(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5) -> Dict[str, Any]:
    """
    探针 3: Reddit Fastly 探针 (严苛机房 ASN 与代理封禁盾)。
    端点: GET https://www.reddit.com/r/all/top.json?limit=1
    """
    url = "https://www.reddit.com/r/all/top.json?limit=1"
    try:
        resp = request_streaming("GET", url, proxy=proxy, timeout=timeout, mode="fetch")
    except Exception as e:
        return {"level": "BLOCKED", "score": 0, "network_blocked": True, "login_wall": False, "reason": str(e)}

    # 403 Blocked by network security (机房硬拦截)
    if resp.status_code == 403 or "blocked by network security" in resp.text.lower():
        return {"level": "BLOCKED", "score": 0, "network_blocked": True, "login_wall": False}

    # 302 重定向登录墙
    if resp.status_code in (301, 302):
        loc = resp.headers.get("location", "").lower()
        if "login" in loc or "register" in loc:
            return {"level": "SOFT_WALL", "score": 6, "network_blocked": False, "login_wall": True}

    if resp.status_code == 200:
        # 验证返回是否为合法 JSON 且包含数据
        try:
            data = resp.json()
            if isinstance(data, dict) and "data" in data:
                return {"level": "PASS", "score": 20, "network_blocked": False, "login_wall": False}
        except Exception:
            pass
        return {"level": "DEGRADED", "score": 12, "network_blocked": False, "login_wall": False}

    return {"level": "BLOCKED", "score": 0, "network_blocked": True, "login_wall": False}


def probe_tiktok_social(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5) -> Dict[str, Any]:
    """
    探针 4: TikTok 商业社媒探针 (Akamai / 字节泛风控与滑块验证)。
    端点: GET https://www.tiktok.com/explore
    """
    url = "https://www.tiktok.com/explore"
    try:
        resp = request_streaming("GET", url, proxy=proxy, timeout=timeout)
    except Exception as e:
        return {"level": "BLOCKED", "score": 0, "captcha_triggered": False, "reason": str(e)}

    if resp.status_code in (403, 451):
        return {"level": "BLOCKED", "score": 0, "captcha_triggered": False}

    lower_text = resp.text.lower()
    # 检查前 16KB 是否命中验证滑块
    has_captcha = any(m in lower_text for m in ("verify-bar", "captcha", "security check", "verify that you are human"))

    if resp.status_code == 200:
        if has_captcha:
            return {"level": "SOFT_WALL", "score": 6, "captcha_triggered": True}
        # 检查是否正常收到 ttwid 或会话 Cookie
        set_cookie = resp.headers.get("set-cookie", "")
        if "ttwid" in set_cookie or len(resp.body_bytes) > 2048:
            return {"level": "PASS", "score": 20, "captcha_triggered": False}
        return {"level": "DEGRADED", "score": 12, "captcha_triggered": False}

    return {"level": "BLOCKED", "score": 0, "captcha_triggered": has_captcha}


def probe_cf_strict_trace(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5) -> Dict[str, Any]:
    """
    探针 5: Cloudflare Strict & Trace 探针 (CF 官方挑战头与 WARP 套壳核验)。
    端点:
    - https://1.1.1.1/cdn-cgi/trace (后备 https://www.cloudflare.com/cdn-cgi/trace)
    - https://www.cloudflare.com/ (严格防护站)
    """
    warp_status = None  # trace 取不到时 WARP 状态未知，交给判定层继承旧标记
    trace_loc = None
    # 1.1.1.1 在部分网络被重置，cloudflare.com 的 trace 返回相同字段，作为后备
    for trace_url in ("https://1.1.1.1/cdn-cgi/trace", "https://www.cloudflare.com/cdn-cgi/trace"):
        try:
            trace_resp = request_streaming("GET", trace_url, proxy=proxy, timeout=timeout, mode="fetch")
        except Exception:
            continue
        if trace_resp.status_code != 200 or "warp=" not in trace_resp.text:
            continue
        for line in trace_resp.text.splitlines():
            if line.startswith("warp="):
                warp_status = line.split("=", 1)[1].strip().lower()
            elif line.startswith("loc="):
                trace_loc = line.split("=", 1)[1].strip().upper()
        break

    # 严格防护站质询检测
    cf_mitigated = False
    strict_pass = False
    try:
        strict_resp = request_streaming("GET", "https://www.cloudflare.com/", proxy=proxy, timeout=timeout)
        if strict_resp.is_cf_mitigated:
            cf_mitigated = True
        elif strict_resp.status_code == 200:
            strict_pass = True
        elif strict_resp.status_code in (403, 503):
            cf_mitigated = True
    except Exception:
        pass

    # 四级赋分
    if cf_mitigated:
        return {
            "level": "BLOCKED",
            "score": 0,
            "cf_mitigated": True,
            "warp": warp_status,
            "trace_loc": trace_loc
        }

    # 严格站直通
    if strict_pass:
        if warp_status in ("on", "plus"):
            # 检测到 WARP 套壳，扣 8 分
            return {
                "level": "DEGRADED",
                "score": 12,
                "cf_mitigated": False,
                "warp": warp_status,
                "trace_loc": trace_loc,
                "is_warp_wrapped": True
            }
        else:
            return {
                "level": "PASS",
                "score": 20,
                "cf_mitigated": False,
                "warp": warp_status,
                "trace_loc": trace_loc,
                "is_warp_wrapped": False
            }

    return {
        "level": "SOFT_WALL",
        "score": 6,
        "cf_mitigated": False,
        "warp": warp_status,
        "trace_loc": trace_loc
    }


def evaluate_waf_shield(proxy: Optional[Union[str, Dict[str, str]]] = None, timeout: float = 3.5) -> Dict[str, Any]:
    """
    多引擎并发执行 5 大异构探针，聚合计算免盾综合得分与徽章判定。

    标准输出契约：
    {
      "waf_shield_score": 92,
      "waf_grade": "S",
      "pass_count": 4,
      "unblocked_count": 5,
      "sparkle_badge": True,
      "ai_full_power": True,
      "is_warp_wrapped": False,
      "tls_engine": "curl_cffi:chrome131",
      "probes": {
        "openai_sentinel": {...},
        "google_youtube": {...},
        "reddit_fastly": {...},
        "tiktok_social": {...},
        "cf_strict_trace": {...}
      }
    }
    """
    probes_res: Dict[str, Any] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        fut_openai = executor.submit(probe_openai_sentinel, proxy, timeout)
        fut_google = executor.submit(probe_google_youtube, proxy, timeout)
        fut_reddit = executor.submit(probe_reddit_fastly, proxy, timeout)
        fut_tiktok = executor.submit(probe_tiktok_social, proxy, timeout)
        fut_cf = executor.submit(probe_cf_strict_trace, proxy, timeout)

        probes_res["openai_sentinel"] = fut_openai.result()
        probes_res["google_youtube"] = fut_google.result()
        probes_res["reddit_fastly"] = fut_reddit.result()
        probes_res["tiktok_social"] = fut_tiktok.result()
        probes_res["cf_strict_trace"] = fut_cf.result()

    # 计算总分 (满分 100)
    total_score = sum(p.get("score", 0) for p in probes_res.values())
    total_score = max(0, min(100, total_score))

    pass_count = sum(1 for p in probes_res.values() if p.get("level") == "PASS")
    unblocked_count = sum(1 for p in probes_res.values() if p.get("score", 0) >= 12)

    # 等级划分
    if total_score >= 90:
        grade = "S"
    elif total_score >= 80:
        grade = "A"
    elif total_score >= 65:
        grade = "B"
    elif total_score >= 50:
        grade = "C"
    else:
        grade = "F"

    # ✨️ 判定: WAF Shield Score >= 85 且 至少 4 站完美直通 (移除无 cf-mitigated 要求)
    any_cf_mitigated = any(p.get("cf_mitigated") for p in probes_res.values())
    sparkle_badge = total_score >= 85 and pass_count >= 4

    # ❇️ AI 满血推理判定: OpenAI Sentinel 无高危降智惩罚
    openai_p = probes_res.get("openai_sentinel", {})
    ai_full_power = bool(openai_p.get("degraded") is False and openai_p.get("score", 0) >= 12)

    # WARP 套壳识别：trace 失败时为 None (未知)
    warp = probes_res.get("cf_strict_trace", {}).get("warp")
    is_warp_wrapped = None if warp is None else warp in ("on", "plus")

    tls_engine = "curl_cffi:chrome131" if is_curl_cffi_available() else "tuned_ssl"

    return {
        "waf_shield_score": total_score,
        "waf_grade": grade,
        "pass_count": pass_count,
        "unblocked_count": unblocked_count,
        "sparkle_badge": sparkle_badge,
        "ai_full_power": ai_full_power,
        "is_warp_wrapped": is_warp_wrapped,
        "any_cf_mitigated": any_cf_mitigated,
        "tls_engine": tls_engine,
        "probes": probes_res,
        "shield_passed": total_score >= 70  # 兼容旧布尔接口
    }


SHIELD_TARGETS = [
    {"name": "cloudflare", "url": "https://www.cloudflare.com/", "markers": ("cloudflare",)},
    {"name": "chatgpt", "url": "https://chatgpt.com/", "markers": ("chatgpt",)},
    {"name": "anthropic", "url": "https://www.anthropic.com/", "markers": ("anthropic", "claude")},
    {"name": "gemini", "url": "https://gemini.google.com/", "markers": ("gemini", "google")},
    {"name": "claude", "url": "https://claude.ai/", "markers": ("claude", "anthropic")},
]
SHIELD_MIN_PASSED = 2

CHALLENGE_MARKERS = (
    "just a moment", "checking your browser", "verify you are human", "verify that you are human",
    "performing security verification", "cf-chl-", "cf-browser-verification", "cf-challenge-",
    "checking if the site connection is secure", "challenge-running", "challenge-stage",
    "challenge-form", "cf_chl_opt",
    "请验证您是真人", "正在验证您是否是真人", "请完成安全验证",
)


def classify_http_response(status, headers, text, target):
    """分类 HTTP / 浏览器页面初查结果，准确区分真实拦截质询与正常业务页面。"""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    lower_text = text.lower()

    # 1. 显式 Cloudflare 质询响应头
    if lower_headers.get("cf-mitigated", "").lower() == "challenge":
        return {"status": "challenge", "reason": "cf_mitigated_header"}

    # 2. 状态码阻断与质询
    if status in (403, 451):
        if any(m in lower_text for m in CHALLENGE_MARKERS):
            return {"status": "challenge", "reason": "challenge_page_403"}
        return {"status": "blocked", "reason": f"http_{status}"}
    if status == 429:
        return {"status": "unknown", "reason": "rate_limited"}
    if status == 503 and any(m in lower_text for m in CHALLENGE_MARKERS):
        return {"status": "challenge", "reason": "challenge_page_503"}
    if not (200 <= status < 300):
        return {"status": "unknown", "reason": f"http_{status}"}

    # 3. 200 响应下的访问阻断
    if any(m in lower_text for m in ("access denied", "you have been blocked", "error code: 1020")):
        return {"status": "blocked", "reason": "access_denied_page"}

    # 4. 200 响应下的硬性人机盾特征 (必须为真实拦截容器，避免正常网页包含介绍词被误判)
    has_challenge = any(m in lower_text for m in (
        "challenge-form", "challenge-stage", "challenge-running",
        "<title>just a moment", "<title>attention required", "cf-browser-verification",
        "checking if the site connection is secure"
    ))
    if has_challenge:
        return {"status": "challenge", "reason": "challenge_page_200"}

    # 5. 校验目标站标志性内容
    if not any(m in lower_text for m in target["markers"]):
        return {"status": "unknown", "reason": "unrecognized_page"}

    return {"status": "passed", "reason": "recognized_page_without_challenge"}




def probe_sites_http(proxies, timeout=3.5):
    """HTTP 五站免盾评估，输出与浏览器复核合并用的逐站结果 (method=http_v3)。"""
    waf_res = evaluate_waf_shield(proxy=proxies, timeout=timeout)
    probes = waf_res.get("probes", {})

    def site(key, challenge_on_cf=False):
        p = probes.get(key, {})
        status = "passed" if p.get("level") == "PASS" else "challenge" if (challenge_on_cf and p.get("cf_mitigated")) else "blocked"
        return {"status": status, "score": p.get("score", 0), "method": "http_v3"}

    return {
        "waf_evaluation": waf_res,
        "waf_shield_score": waf_res.get("waf_shield_score", 0),
        "waf_grade": waf_res.get("waf_grade", "F"),
        "sparkle_badge": waf_res.get("sparkle_badge", False),
        "ai_full_power": waf_res.get("ai_full_power", False),
        "is_warp_wrapped": waf_res.get("is_warp_wrapped"),
        "any_cf_mitigated": waf_res.get("any_cf_mitigated", False),
        "cloudflare": site("cf_strict_trace", True),
        "chatgpt": {**site("openai_sentinel", True), "degraded": probes.get("openai_sentinel", {}).get("degraded", True)},
        "gemini": site("google_youtube"),
        "reddit": site("reddit_fastly"),
        "tiktok": site("tiktok_social"),
    }


def shield_passed(results):
    """
    免盾判定标准 (若有浏览器观测则以浏览器为准，否则以 HTTP 为准):
    免盾的核心是节点未被 Cloudflare WAF / 人机验证拦截，能够顺畅访问受保护的站点。
    判定标准:
    1. 真实浏览器体系 (若包含浏览器观测): Cloudflare 官网 或 Claude/Anthropic 官方体系至少一站通过，且总通过数 >= 2；
    2. 新一代 WAF 体系 (纯 HTTP 无浏览器观测): 若包含 waf_shield_score / waf_evaluation，则要求得分 >= 70；
    3. 传统/逐站 HTTP 体系兜底: 核心盾标至少一站通过，且总通过数 >= 2。
    """
    if not results:
        return False

    def _passed(item):
        if isinstance(item, dict):
            return item.get("status") in ("passed", "auto_passed")
        if isinstance(item, str):
            return item in ("passed", "auto_passed")
        return False

    # 1. 优先以真实浏览器观测结果为准 (Playwright 真实访问过盾)
    has_browser = any(isinstance(v, dict) and v.get("method") == "browser" for v in results.values())
    if has_browser:
        cf_pass = _passed(results.get("cloudflare"))
        claude_pass = _passed(results.get("claude")) or _passed(results.get("claude_ai")) or _passed(results.get("anthropic"))
        total_passed = sum(1 for t in SHIELD_TARGETS if _passed(results.get(t["name"])))
        return bool((cf_pass or claude_pass) and total_passed >= SHIELD_MIN_PASSED)

    # 2. 纯 HTTP 模式下的 WAF 评分体系
    if "waf_shield_score" in results or "waf_evaluation" in results:
        waf_eval = results.get("waf_evaluation") or {}
        score = results.get("waf_shield_score", waf_eval.get("waf_shield_score", 0))
        return score >= 70

    # 3. 传统/逐站 HTTP 体系兜底
    cf_pass = _passed(results.get("cloudflare"))
    claude_pass = _passed(results.get("claude")) or _passed(results.get("claude_ai")) or _passed(results.get("anthropic"))

    # 核心盾标 (Cloudflare 或 Claude/Anthropic 官方体系) 必须有通过
    if not (cf_pass or claude_pass):
        return False

    # 且全部监控站点中至少 2 站通过
    total_passed = sum(1 for t in SHIELD_TARGETS if _passed(results.get(t["name"])))
    return total_passed >= SHIELD_MIN_PASSED


def shield_summary(results):
    """把免盾观测压缩成判定层需要的字段。"""
    waf = (results or {}).get("waf_evaluation") or {}
    probes = waf.get("probes") or {}
    cf = bool(waf.get("any_cf_mitigated") or any(
        isinstance(v, dict) and (v.get("cf_mitigated") or v.get("reason") == "cf_mitigated_header")
        for v in (results or {}).values()))
    return {"passed": shield_passed(results), "waf_score": waf.get("waf_shield_score"),
            "pass_count": waf.get("pass_count"), "sentinel_level": (probes.get("openai_sentinel") or {}).get("level"),
            "warp": waf.get("is_warp_wrapped"), "cf_mitigated": cf}


def probe_services(proxies, google_region, dims):
    """AI、流媒体、WAF 三组互不依赖，并行执行；dims 中未开启的维度返回 None。"""
    jobs = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        if dims.get("ai"):
            jobs["ai"] = pool.submit(probe_all_ai, proxies, google_region)
        if dims.get("media"):
            jobs["media"] = pool.submit(probe_all_media, proxies)
        if dims.get("shield"):
            jobs["shield"] = pool.submit(probe_sites_http, proxies)
        return {name: future.result() for name, future in jobs.items()}
