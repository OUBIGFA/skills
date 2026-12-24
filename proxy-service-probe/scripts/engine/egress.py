# -*- coding: utf-8 -*-
"""
出口与属地证据：经节点回显真实出口 (IPv4/IPv6 分列)、Google 服务地区、出口绑定的多源 GeoIP 与信誉，
以及属地仲裁 (全源严格多数 → 平票 GeoIP 共识 → Google 兜底；送中保留实际属地并标 _⚠️CN)。

与旧实现的差异：
- 移除已失效的 Gemini 内部灰度标记 (45631641)；改为复用开源社区多信号方案：
  HTTP/重定向风控 → 显式不支持地区文案 → 官方实时支持地区表 (懒加载缓存，排除 Workspace only) → 跨语言有效页面特征 (<title> 含 Gemini + WIZ_global_data)，首页缺标记时补探 /app?hl=en。
- 属地一致性只读本轮仲裁结果 (geo_decision)，不读节点名里残留的 _GOAI / _GUI。
"""
import hashlib
import html as _html
import ipaddress
import json
import math
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pycountry
import requests

from .regions import (RESTRICTED_POISON_COUNTRIES, alpha3_to_alpha2, country_name_zh, flag_emoji,
                      normalize_country_code)
from geodata import COLO  # noqa: E402  (engine.regions 已把 scripts 目录加入 sys.path)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
GEMINI_REGION_PATTERN = re.compile(r',\s*2,\s*1,\s*200,\s*\\*"([A-Z]{3})\\*"')
GEMINI_UNSUPPORTED_TEXT_RE = re.compile(
    r"(?:isn['’]?t|is\s+not|not)\s+(?:currently\s+)?(?:available|supported)\s+in\s+your\s+(?:country|region)",
    re.I,
)
GEMINI_TITLE_RE = re.compile(r"<title[^>]*>[^<]*gemini[^<]*</title>", re.I)
GEMINI_BLOCKED_URL_RE = re.compile(r"(?:/sorry/|unsupported|not[-_]available)", re.I)
GEMINI_SUPPORT_URL = "https://support.google.com/gemini/answer/13575153?hl=en"
# Google 官方支持地区页与 ISO 3166 标准拼写差异的精确映射（仅做名称归一化，不作地区白名单）
_GEMINI_NAME_ALIASES = {
    "Brunei": "BN",
    "Caribbean Netherlands": "BQ",
    "Democratic Republic of the Congo": "CD",
    "French Southern and Antarctic Lands": "TF",
    "Kosovo": "XK",
    "Macau": "MO",
    "Micronesia": "FM",
    "Palestine": "PS",
    "Pitcairn Islands": "PN",
    "Saint Martin": "MF",
    "São Tomé and Príncipe": "ST",
    "Sint Maarten": "SX",
    "U.S. Virgin Islands": "VI",
    "Vatican City": "VA",
}
_GEMINI_SUPPORTED_CACHE = None
YOUTUBE_GL_PATTERN = re.compile(r'"INNERTUBE_CONTEXT_GL"\s*:\s*"([A-Za-z]{2})"')
YOUTUBE_COUNTRY_PATTERN = re.compile(r'"countryCode"\s*:\s*"([A-Za-z]{2})"')


def valid_reputation_score(value):
    """Net.Coffee trust_score is a 0-100 vendor estimate, not a measured success rate."""
    return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100 else None


def reputation_for_exits(info_by_ip, observed_ips):
    """For rotating/dual-stack exits, use the worst measured score and strictest residential level."""
    ips = list(dict.fromkeys(observed_ips))
    entries = {ip: (info_by_ip.get(ip) or {}).get('reputation') or {} for ip in ips}
    values = [entry.get('score') for entry in entries.values()]
    complete = bool(ips) and all(valid_reputation_score(score) is not None for score in values)
    level_rank = {
        "Level 3: Residential Proxy": 0,
        "Level 4: Datacenter": 1,
        "Level 2: Commercial Dual-ISP": 2,
        "Level 1: True Residential": 3,
    }
    levels = [
        entry.get("residential_level") or (info_by_ip.get(ip) or {}).get("residential_level")
        for ip, entry in entries.items()
        if (entry.get("residential_level") or (info_by_ip.get(ip) or {}).get("residential_level")) in level_rank
    ]
    strictest_level = min(levels, key=lambda lv: level_rank[lv]) if levels else None
    merged_flags = {}
    for ip, entry in entries.items():
        f = entry.get("flags") or (info_by_ip.get(ip) or {}).get("flags") or {}
        if isinstance(f, dict):
            for k, v in f.items():
                if v is True or k not in merged_flags:
                    merged_flags[k] = v
    res = {
        "score": min(values) if complete else None,
        "status": "observed" if complete else "unknown",
        "provider": "CompositeConsensus",
        "by_ip": entries,
        "reason": None if complete else "missing_exit_or_reputation_evidence",
    }
    if strictest_level:
        res["residential_level"] = strictest_level
    if merged_flags:
        res["flags"] = merged_flags
    return res


def public_ip(value):
    """不接受 HTML 中的任意数字、私网或畸形 IP。"""
    try:
        ip = ipaddress.ip_address(value.strip()) if isinstance(value, str) else None
        return str(ip) if ip and ip.is_global else None
    except ValueError:
        return None


def fetch_evidence(url, proxies=None, timeout=(3.0, 6.0)):
    """每次独立无 Cookie 会话；限时、限正文、保留错误和响应指纹。"""
    evidence = {"url": url, "observed_at": datetime.now(timezone.utc).isoformat()}
    deadline = time.monotonic() + (sum(timeout) if isinstance(timeout, tuple) else timeout) * 2
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, proxies=proxies, timeout=timeout, stream=True,
                             headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}) as resp:
                evidence.update(http_status=resp.status_code, final_url=resp.url)
                if resp.status_code != 200:
                    return {**evidence, "status": "error", "error": f"http_{resp.status_code}"}, ""
                chunks, size = [], 0
                for chunk in resp.iter_content(65536):
                    size += len(chunk)
                    if size > 4 * 1024 * 1024 or time.monotonic() > deadline:
                        return {**evidence, "status": "error", "error": "response_limit_exceeded"}, ""
                    chunks.append(chunk)
                body = b''.join(chunks)
                evidence.update(status="ok", sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))
                return evidence, body.decode('utf-8', errors='replace')
    except requests.RequestException as exc:
        return {**evidence, "status": "error", "error": type(exc).__name__}, ""


def probe_cloudflare_trace(proxies=None, timeout=(2.5, 4.0)):
    """loc 是 CF 的 GeoIP 视图；colo 仅表示 CF 接入机房，不参与国别投票。"""
    attempts = []
    for url in ("https://cloudflare.com/cdn-cgi/trace", "https://1.1.1.1/cdn-cgi/trace"):
        evidence, text = fetch_evidence(url, proxies, timeout)
        data = dict(re.findall(r'^(\w+)=(.*)$', text, re.M))
        ip = public_ip(data.get('ip'))
        if evidence['status'] == 'ok' and ip:
            colo = data.get('colo', '').strip().upper()
            city, cc = COLO.get(colo, (None, None))
            return {**evidence, "ip": ip, "loc": normalize_country_code(data.get('loc')),
                    "colo": colo, "colo_city": city, "colo_cc": cc}
        attempts.append({**evidence, "error": evidence.get('error', 'invalid_trace')})
    return {"status": "failed", "attempts": attempts}


def probe_egress(proxies=None, timeout=(2.5, 4.5), *, ipv6=True):
    """CF 与独立 HTTPS IPv4 回显交叉检查；IPv6 单列，不将双栈误称轮换池。"""
    result = {"ipv4": {"ip": None, "source": None}, "ipv6": {"ip": None, "source": None},
              "observed_ips": [], "observations": [], "status": "unknown"}

    def add(ip, source):
        family = f'ipv{ipaddress.ip_address(ip).version}'
        if not result[family]['ip']:
            result[family] = {"ip": ip, "source": source}
        if ip not in result['observed_ips']:
            result['observed_ips'].append(ip)

    cf = probe_cloudflare_trace(proxies, timeout)
    result['cf_trace'] = cf
    if cf.get('ip'):
        add(cf['ip'], 'cloudflare-trace')
    for family, urls in ((4, ("https://api.ipify.org?format=json", "https://ipv4.icanhazip.com")),
                         (6, ("https://api6.ipify.org?format=json",))):
        if family == 6 and not ipv6:
            continue
        for url in urls:
            evidence, text = fetch_evidence(url, proxies, timeout)
            try:
                data = json.loads(text)
                value = data.get('ip') if isinstance(data, dict) else None
            except ValueError:
                value = text.strip()
            ip = public_ip(value) if evidence['status'] == 'ok' else None
            if ip and ipaddress.ip_address(ip).version == family:
                add(ip, url)
                result['observations'].append({**evidence, "ip": ip})
                break
            result['observations'].append({**evidence, "status": "error",
                                           "error": evidence.get('error', 'invalid_ip_or_family')})
    result['status'] = 'ok' if result['observed_ips'] else 'failed'
    return result


def has_valid_gemini_page(text):
    """跨语言校验是否为有效 Gemini Web 页面，防止空白页/劫持页/通用报错页被误判为解锁。"""
    body = text or ""
    return bool(GEMINI_TITLE_RE.search(body)) and "WIZ_global_data" in body


def parse_gemini_supported_countries(html_text):
    """动态解析 Google 官方 Gemini Web 支持国家/地区页，排除仅限 Workspace 的条目。"""
    text = html_text or ""
    anchor = text.find("Mainland China")
    if anchor < 0:
        anchor = text.find("United States")
    if anchor < 0:
        return frozenset()
    start = text.rfind("Albania", 0, anchor)
    if start < 0:
        start = max(0, anchor - 2000)
    z_idx = text.find("Zimbabwe", anchor)
    end = text.find("</ul>", z_idx) + 5 if z_idx > anchor else text.find("</ul>", anchor)
    if end <= start:
        return frozenset()
    chunk = text[max(0, start - 50):end]
    result = set()
    for raw in re.findall(r'<li[^>]*>(.*?)</li>', chunk, re.S | re.I):
        name = re.sub(r'\s+', ' ', _html.unescape(re.sub(r'<[^>]+>', '', raw))).strip()
        if not name or "workspace only" in name.lower():
            continue
        if name in _GEMINI_NAME_ALIASES:
            result.add(_GEMINI_NAME_ALIASES[name])
            continue
        cleaned = re.sub(r'^the\s+', '', re.sub(r'\s*\(.*?\)\s*', ' ', name), flags=re.I).strip()
        for cand in (name, cleaned):
            if cand in _GEMINI_NAME_ALIASES:
                result.add(_GEMINI_NAME_ALIASES[cand])
                break
            cc = country_from_name(cand)
            if cc:
                result.add(cc)
                break
    return frozenset(result)


def refresh_gemini_supported_countries(proxies=None, timeout=(3.0, 6.0)):
    """每进程懒加载一次 Google 官方支持地区表；失败时保持 None，自动退回受限黑名单模式。"""
    global _GEMINI_SUPPORTED_CACHE
    evidence, text = fetch_evidence(GEMINI_SUPPORT_URL, proxies, timeout)
    if evidence.get("status") == "ok" and text:
        parsed = parse_gemini_supported_countries(text)
        if len(parsed) >= 100:
            _GEMINI_SUPPORTED_CACHE = parsed
            return parsed
    return _GEMINI_SUPPORTED_CACHE


def parse_gemini_region(text, *, http_status=200, final_url="", supported_countries=None):
    """
    无硬编码内部标记的 Gemini 可用性判定（对齐开源社区多信号方案）：
    1. HTTP 403/451 或被跳转至 wind/unsupported 页面 -> 封锁；
    2. 页面包含明确地区不支持提示 -> 封锁；
    3. 提取 Gemini 页面三字母地区码：
       - 多地区冲突 -> 未知 (ambiguous)；
       - 命中受限国家或不在动态官方支持列表中 -> 封锁；
       - 通过跨语言有效页面校验 (<title> 含 Gemini + WIZ_global_data) -> 通过；
       - 其余缺少有效页面特征 -> 未知。
    """
    body = text or ""
    codes = sorted({cc for raw in GEMINI_REGION_PATTERN.findall(body) if (cc := alpha3_to_alpha2(raw))})
    single_cc = codes[0] if len(codes) == 1 else None
    status_label = 'observed' if single_cc else 'ambiguous' if codes else 'missing_marker'

    if http_status in (403, 451):
        return {"country_code": single_cc, "candidates": codes, "gemini_available": False,
                "gemini_reason": "http_blocked", "status": status_label}
    if final_url and GEMINI_BLOCKED_URL_RE.search(str(final_url)):
        return {"country_code": single_cc, "candidates": codes, "gemini_available": False,
                "gemini_reason": "redirect_blocked", "status": status_label}
    if GEMINI_UNSUPPORTED_TEXT_RE.search(body):
        return {"country_code": single_cc, "candidates": codes, "gemini_available": False,
                "gemini_reason": "unsupported_text", "status": status_label}
    if len(codes) > 1:
        return {"country_code": None, "candidates": codes, "gemini_available": None,
                "gemini_reason": "ambiguous_region", "status": "ambiguous"}
    if not single_cc:
        return {"country_code": None, "candidates": codes, "gemini_available": None,
                "gemini_reason": "missing_marker", "status": "missing_marker"}
    if single_cc in RESTRICTED_POISON_COUNTRIES:
        return {"country_code": single_cc, "candidates": codes, "gemini_available": False,
                "gemini_reason": "restricted_region", "status": "observed"}
    if supported_countries and single_cc not in supported_countries:
        return {"country_code": single_cc, "candidates": codes, "gemini_available": False,
                "gemini_reason": "unsupported_region", "status": "observed"}
    if has_valid_gemini_page(body):
        reason = "supported_region_page_ok" if supported_countries else "region_page_ok"
        return {"country_code": single_cc, "candidates": codes, "gemini_available": True,
                "gemini_reason": reason, "status": "observed"}
    return {"country_code": single_cc, "candidates": codes, "gemini_available": None,
            "gemini_reason": "page_marker_missing", "status": "observed"}


def parse_youtube_region(text):
    gl = {cc for raw in YOUTUBE_GL_PATTERN.findall(text) if (cc := normalize_country_code(raw))}
    country = {cc for raw in YOUTUBE_COUNTRY_PATTERN.findall(text) if (cc := normalize_country_code(raw))}
    valid = len(gl) == 1 and gl == country
    return {"country_code": next(iter(gl)) if valid else None, "gl": sorted(gl), "country_codes": sorted(country),
            "status": 'observed' if valid else 'ambiguous' if gl or country else 'missing_marker'}


def _fetch_gemini_signal(url, proxies, timeout, supported_countries):
    evidence, text = fetch_evidence(url, proxies, timeout)
    http_status = evidence.get('http_status')
    final_url = evidence.get('final_url', '')
    if evidence.get('status') == 'ok':
        return {**evidence, **parse_gemini_region(
            text, http_status=http_status or 200, final_url=final_url,
            supported_countries=supported_countries,
        )}
    if http_status in (403, 451):
        return {**evidence, "country_code": None, "candidates": [],
                "gemini_available": False, "gemini_reason": "http_blocked"}
    return evidence


def probe_google_region(proxies, timeout=(2.5, 5.0), *, supported_countries=None):
    """Gemini 显式地区优先，YT 双标记一致才兜底；不从域名或语言推断国家。"""
    active_supported = _GEMINI_SUPPORTED_CACHE if supported_countries is None else supported_countries
    signals = {}
    gemini = _fetch_gemini_signal("https://gemini.google.com/", proxies, timeout, active_supported)
    signals['gemini'] = gemini
    if (gemini.get('gemini_available') is None
            and gemini.get('country_code') not in RESTRICTED_POISON_COUNTRIES
            and 'CN' not in gemini.get('candidates', [])
            and gemini.get('http_status') not in (403, 451)
            and gemini.get('status') != 'error'):
        # 参照 LoYuen/UnlockCheck：首页缺少可用性特征时补探 /app?hl=en
        app_sig = _fetch_gemini_signal("https://gemini.google.com/app?hl=en", proxies, timeout, active_supported)
        signals['gemini_app'] = app_sig
        if app_sig.get('gemini_available') is not None:
            gemini = {**gemini,
                      'country_code': gemini.get('country_code') or app_sig.get('country_code'),
                      'candidates': gemini.get('candidates') or app_sig.get('candidates', []),
                      'gemini_available': app_sig['gemini_available'],
                      'gemini_reason': app_sig.get('gemini_reason')}
        elif not gemini.get('country_code') and app_sig.get('country_code'):
            gemini = {**gemini, 'country_code': app_sig['country_code'],
                      'candidates': app_sig.get('candidates', []),
                      'status': app_sig.get('status', gemini.get('status'))}
    yt_evidence, yt_text = fetch_evidence("https://www.youtube.com/premium", proxies, timeout)
    youtube = {**yt_evidence, **parse_youtube_region(yt_text)} if yt_evidence['status'] == 'ok' else yt_evidence
    signals['youtube'] = youtube
    gcc, ycc = gemini.get('country_code'), youtube.get('country_code')
    cc = gcc or ycc
    sent_cn = 'CN' in gemini.get('candidates', []) or ycc == 'CN'
    return {"status": 'observed' if cc else 'unknown', "country_code": cc,
            "region_code": pycountry.countries.get(alpha_2=gcc).alpha_3 if gcc else None,
            "gemini_available": False if sent_cn else gemini.get('gemini_available'),
            "gemini_reason": "google_region_cn" if sent_cn else gemini.get('gemini_reason'),
            "source": 'gemini_page' if gcc else 'youtube_premium' if ycc else None,
            "is_sent_to_china": sent_cn, "conflict": bool(gcc and ycc and gcc != ycc),
            "details": {"google_search": None, "gemini": gcc, "youtube": ycc}, "signals": signals}


def country_from_name(value):
    # ipapi.is 无密钥 free tier 当前返回英文 country，另一 schema 使用 location.country_code。
    if not isinstance(value, str):
        return None
    # 上游实际英文标签中有带冠词形式，不做模糊地名猜测。
    if value.strip() == 'The Netherlands':
        return 'NL'
    try:
        return pycountry.countries.lookup(value.strip()).alpha_2
    except LookupError:
        return None


def _extract_geo_metadata(provider, data):
    """提取真实网络层 ASN、ISP/组织名称、PTR 与属性标记（供真家宽与商宽双 ISP 实测判定使用）。"""
    asn = None
    isp = ""
    ptr = data.get("hostname") or data.get("ptr") or None
    flags = dict(data.get("flags")) if isinstance(data.get("flags"), dict) else {}

    if provider == "ipinfo":
        org = str(data.get("org") or "").strip()
        asn_field = data.get("asn")
        if isinstance(asn_field, dict):
            asn = asn_field.get("asn")
            isp = str(asn_field.get("name") or "").strip()
            if asn_field.get("type") == "hosting":
                flags["datacenter"] = True
                flags["hosting"] = True
            elif asn_field.get("type") == "isp":
                flags["isp"] = True
        elif asn_field:
            asn = asn_field
        if org:
            m = re.match(r"^(AS\d+)\s+(.*)$", org, re.I)
            if m:
                asn = asn or m.group(1).upper()
                isp = isp or m.group(2).strip()
            else:
                isp = isp or org
        comp = data.get("company") if isinstance(data.get("company"), dict) else {}
        if comp.get("name") and not isp:
            isp = str(comp["name"]).strip()
        if comp.get("type") == "hosting":
            flags["datacenter"] = True
            flags["hosting"] = True
        elif comp.get("type") == "isp":
            flags["isp"] = True
        priv = data.get("privacy") if isinstance(data.get("privacy"), dict) else {}
        if priv.get("hosting") is True:
            flags["datacenter"] = True
            flags["hosting"] = True
        if priv.get("proxy") is True or priv.get("vpn") is True or priv.get("tor") is True:
            flags["proxy"] = True

    elif provider == "ipwhois":
        conn = data.get("connection") if isinstance(data.get("connection"), dict) else {}
        asn = conn.get("asn") or data.get("asn")
        isp = str(conn.get("isp") or conn.get("org") or data.get("isp") or data.get("org") or "").strip()
        sec = data.get("security") if isinstance(data.get("security"), dict) else {}
        if sec.get("hosting") is True:
            flags["datacenter"] = True
            flags["hosting"] = True
        if sec.get("proxy") is True or sec.get("vpn") is True or sec.get("tor") is True:
            flags["proxy"] = True

    elif provider == "ipapi.is":
        asn_obj = data.get("asn") if isinstance(data.get("asn"), dict) else {}
        comp_obj = data.get("company") if isinstance(data.get("company"), dict) else {}
        asn = asn_obj.get("asn") if asn_obj else data.get("asn")
        isp = str(
            comp_obj.get("name")
            or asn_obj.get("org")
            or asn_obj.get("descr")
            or data.get("isp")
            or data.get("org")
            or ""
        ).strip()
        if isinstance(data.get("is_datacenter"), bool):
            flags["datacenter"] = data["is_datacenter"]
            if data["is_datacenter"]:
                flags["hosting"] = True
        elif asn_obj.get("type") == "hosting" or comp_obj.get("type") == "hosting":
            flags["datacenter"] = True
            flags["hosting"] = True
        if isinstance(data.get("is_isp"), bool):
            flags["isp"] = data["is_isp"]
        elif asn_obj.get("type") == "isp" or comp_obj.get("type") == "isp":
            flags["isp"] = True
        if data.get("is_proxy") or data.get("is_vpn") or data.get("is_tor"):
            flags["proxy"] = True
        if flags.get("isp") is True and flags.get("datacenter") is False and not flags.get("proxy"):
            flags.setdefault("residential", True)

    else:
        asn = data.get("asNumber") or data.get("asn")
        isp = str(data.get("isp") or data.get("organization") or data.get("asName") or data.get("org") or "").strip()

    meta = {}
    if asn is not None and asn != "":
        meta["asn"] = asn
    if isp:
        meta["isp"] = isp
    if ptr:
        meta["ptr"] = str(ptr).strip()
    if flags:
        meta["flags"] = flags
    return meta


def parse_geo_record(provider, data, target_ip):
    """校验回显 IP；注册国、ASN 国别、错误响应一律不冒充 geolocation。"""
    record = {"provider": provider, "family": provider, "target_ip": target_ip, "status": "invalid"}
    if not isinstance(data, dict) or data.get('error') or data.get('success') is False or data.get('is_bogon') or data.get('bogon'):
        return {**record, "error": "provider_error_or_bogon"}
    ip = public_ip(data.get('ip') or data.get('ipAddress'))
    if not ip or ip != public_ip(target_ip):
        return {**record, "ip": ip, "error": "ip_mismatch_or_missing"}
    if provider == 'ipinfo':
        cc, city = normalize_country_code(data.get('country')), data.get('city')
    elif provider == 'ipapi.is':
        location = data.get('location') if isinstance(data.get('location'), dict) else {}
        cc = (normalize_country_code(location.get('country_code')) or normalize_country_code(data.get('country_code'))
              or country_from_name(data.get('country')))
        city = location.get('city') or data.get('city')
    elif provider == 'dbip':
        cc, city = normalize_country_code(data.get('countryCode')), data.get('city')
    else:
        cc, city = normalize_country_code(data.get('country_code')), data.get('city')
    meta = _extract_geo_metadata(provider, data)
    return {**record, **meta, "ip": ip, "cc": cc, "city": city, "status": 'ok' if cc else 'invalid',
            **({} if cc else {"error": "country_missing"})}


def geo_consensus(records):
    """来源族去重；平票/单票不定国，不对某些国家实施一刀切排除。"""
    families = defaultdict(set)
    for item in records:
        cc = normalize_country_code(item.get('cc'))
        if cc and item.get('status', 'ok') == 'ok':
            families[item.get('family') or item['provider']].add(cc)
    votes = Counter(next(iter(codes)) for codes in families.values() if len(codes) == 1)
    total = sum(votes.values())
    cc, count = votes.most_common(1)[0] if votes else ('UNK', 0)
    decided = count >= 2 and count > total / 2
    conflict = len(votes) > 1 or any(len(codes) > 1 for codes in families.values())
    return {"country_code": cc if decided else 'UNK', "votes": dict(votes),
            "status": ('majority' if conflict else 'confirmed') if decided else 'conflict' if conflict else 'insufficient',
            "confidence": ('medium' if conflict else 'high') if decided else 'low' if total else 'none'}


def empty_ip_info():
    return {**geo_consensus([]), "records": [], "score": None, "flags": {}}


def query_ip_info(ip, timeout=(3.0, 6.0)):
    target = public_ip(ip)
    if not target:
        return {**empty_ip_info(), "ip": ip, "error": "invalid_public_ip"}
    providers = [('ipinfo', f'https://ipinfo.io/{target}/json'),
                 ('ipwhois', f'https://ipwho.is/{target}'),
                 ('ipapi.is', f'https://api.ipapi.is/?q={target}'),
                 ('dbip', f'https://api.db-ip.com/v2/free/{target}')]

    def query(item):
        provider, url = item
        evidence, text = fetch_evidence(url, timeout=timeout)
        if evidence['status'] != 'ok':
            return {**evidence, "provider": provider, "target_ip": target}
        try:
            data = json.loads(text)
        except ValueError:
            return {**evidence, "provider": provider, "status": "invalid", "error": "invalid_json"}
        return {**evidence, **parse_geo_record(provider, data, target)}

    with ThreadPoolExecutor(max_workers=3) as pool:
        records = list(pool.map(query, providers))
    from core.reputation_engine import evaluate_ip_reputation

    # 提取已发现的 asn, isp, ptr, flags 供多维信誉与家宽形态精确仲裁
    asn_candidate = next((r.get('asn') for r in records if r.get('asn')), None)
    isp_candidates = [str(r.get('isp')).strip() for r in records if r.get('isp')]
    isp_candidate = " / ".join(dict.fromkeys(isp_candidates)) if isp_candidates else ""
    ptr_candidate = next((r.get('ptr') for r in records if r.get('ptr')), None)
    flags_candidate = {}
    dc_votes = [
        r['flags']['datacenter']
        for r in records
        if isinstance(r.get('flags'), dict) and isinstance(r['flags'].get('datacenter'), bool)
    ]
    for r in records:
        if isinstance(r.get('flags'), dict):
            flags_candidate.update(r['flags'])
    if dc_votes:
        flags_candidate['datacenter'] = any(dc_votes)
        if flags_candidate['datacenter']:
            flags_candidate['hosting'] = True

    to_sec = timeout[0] if isinstance(timeout, (list, tuple)) else timeout
    rep_result = evaluate_ip_reputation(
        ip=target,
        asn_raw=asn_candidate,
        isp_name=isp_candidate or "",
        ipinfo_flags=flags_candidate,
        ptr_hint=ptr_candidate,
        timeout=to_sec
    )
    score = rep_result.get("score")
    flags = rep_result.get("flags") or {}
    res_level = rep_result.get("residential_level")
    reputation = {
        "ip": target,
        "provider": rep_result.get("provider", "CompositeConsensus"),
        "score": score,
        "status": rep_result.get("status", "unknown"),
        "flags": flags,
        "residential_level": res_level,
        "checked_at": rep_result.get("checked_at"),
        "source": rep_result.get("source"),
        "details": rep_result
    }
    final_asn = asn_candidate or rep_result.get("classification", {}).get("evidence", {}).get("asn")
    final_isp = isp_candidate or rep_result.get("classification", {}).get("evidence", {}).get("isp")
    return {
        **geo_consensus(records), "ip": target, "records": records,
        "score": score, "flags": flags, "residential_level": res_level,
        "asn": final_asn, "isp": final_isp,
        "reputation": reputation, "reputation_source": rep_result
    }


def arbitrate_geo(cf_trace=None, google_region=None, ip_info=None, exit_ips=None, orig_cc=None):
    """属地认定分歧不再以谷歌兜底，不一致时以票数最多的为准；_GOAI 后缀授予条件保持不变。

    orig_cc 只保留调用兼容性，绝不把旧名字作为检测证据。colo 不参与投票。
    """
    cf, google, info = cf_trace or {}, google_region or {}, ip_info or {}
    ips = list(dict.fromkeys(ip for value in (exit_ips or []) if (ip := public_ip(value))))
    families = Counter(ipaddress.ip_address(ip).version for ip in ips)
    is_pool = any(count > 1 for count in families.values())
    geoip_records = [r for r in info.get('records', []) if r.get('status') == 'ok']
    cf_loc = normalize_country_code(cf.get('loc')) if cf.get('status') == 'ok' and cf.get('ip') in ips else None
    records = list(geoip_records)
    if cf_loc and (not info.get('ip') or cf.get('ip') in ips):
        records.append({"provider": "cloudflare", "cc": cf_loc, "status": "ok"})
    consensus = geo_consensus(records)
    # 旧 google_multi_signals 缓存不能复用：只接收已校验的显式地区来源。
    g_cc = normalize_country_code(google.get('country_code')) if google.get('source') in ('gemini_page', 'youtube_premium') else None

    geographic_cc = consensus['country_code']
    restricted = 'CN' if google.get('is_sent_to_china') else g_cc if g_cc in RESTRICTED_POISON_COUNTRIES else None
    poisoned = bool(restricted and geographic_cc != 'UNK' and geographic_cc not in RESTRICTED_POISON_COUNTRIES)

    countries = {r['cc'] for r in records if normalize_country_code(r.get('cc'))}
    if g_cc:
        countries.add(g_cc)
    conflict = len(countries) > 1 or bool(google.get('conflict'))
    is_inconsistent = bool(
        conflict
        or (g_cc and geographic_cc not in ('UNK', g_cc))
        or bool(google.get('conflict'))
        or (len(countries) > 1)
    )

    if poisoned:
        # 沿用送中/受限地区污染方案：保留实际属地，另行标记服务污染
        cc, basis = geographic_cc, 'geoip_with_google_poisoning'
    elif is_inconsistent and (geoip_records or g_cc):
        # 规则核心升级：属地认定分歧不再以谷歌兜底，不一致时以票数最多的为准
        voting_records = list(records)
        if g_cc:
            voting_records.append({"provider": "google", "family": "google", "cc": g_cc, "status": "ok"})

        vote_families = defaultdict(set)
        for item in voting_records:
            item_cc = normalize_country_code(item.get('cc'))
            if item_cc and item.get('status', 'ok') == 'ok':
                vote_families[item.get('family') or item['provider']].add(item_cc)
        votes = Counter(next(iter(codes)) for codes in vote_families.values() if len(codes) == 1)
        ranked_votes = votes.most_common()

        # 只要存在严格多数（票数最多且大于第二名），即以票数最多为准
        if ranked_votes and (len(ranked_votes) == 1 or ranked_votes[0][1] > ranked_votes[1][1]):
            cc = ranked_votes[0][0]
            basis = 'majority_vote'
        else:
            # 出现平票 (Tie)
            if geographic_cc != 'UNK':
                cc = geographic_cc
                basis = 'geoip_cf_consensus'
            elif g_cc:
                # 数据库各源平票僵持且无共识时，以 Google 观测实测服务地区定国
                cc = g_cc
                basis = f'google_fallback_{google.get("source")}'
            else:
                cc = 'UNK'
                basis = 'google_geoip_conflict' if (g_cc and geographic_cc != 'UNK') else 'conflicting_evidence_tie'
    else:
        # 无分歧或无 GeoIP 数据：正常按共识或 Google 显式地区定国
        if geographic_cc != 'UNK':
            cc = geographic_cc
            basis = 'geoip_cf_consensus'
        elif g_cc:
            cc = g_cc
            basis = google.get('source')
        else:
            cc = 'UNK'
            basis = 'insufficient_or_conflicting_evidence'

    candidate_cc = cc if cc != 'UNK' else (g_cc or geographic_cc)
    confidence = 'high' if (not is_inconsistent and not is_pool and cc != 'UNK') else 'medium' if (cc != 'UNK' and not is_pool) else 'low'
    if conflict or is_pool or is_inconsistent:
        confidence = 'low'
    if poisoned and not is_pool and google.get('status') != 'unstable':
        confidence = consensus['confidence']
    needs_review = cc == 'UNK' or confidence != 'high' or is_inconsistent
    geo_cc = info.get('country_code', 'UNK')

    return {"cc": cc, "country_zh": country_name_zh(cc), "flag": flag_emoji(cc),
            "basis": basis, "candidate_cc": candidate_cc,
            "scope": 'google_service_region' if (g_cc and cc == g_cc and not poisoned) else 'ip_geolocation',
            "confidence": confidence,
            "needs_review": needs_review, "conflict": conflict, "is_inconsistent": is_inconsistent,
            "is_pool": is_pool, "observed_ips": ips,
            "cf_loc": cf_loc, "cf_colo": cf.get('colo'), "google_cc": g_cc, "geoip_cc": geo_cc,
            "votes": consensus['votes'], "is_poisoned": poisoned, "poisoned_cc": restricted if poisoned else None,
            "poison_tag": f'_⚠️{restricted}' if poisoned else None}


def google_fallback_region(google):
    """未知属地的兜底地区: Gemini 优先于 YouTube，最近一次观测优先；只取已校验的显式地区码。"""
    google = google or {}
    observations = [google.get('confirmation'), google, google.get('initial_observation')]
    for source in ('gemini', 'youtube'):
        for obs in observations:
            if not obs:
                continue
            cc = normalize_country_code(((obs or {}).get('details') or {}).get(source))
            if cc:
                return cc, source
    # 进一步从 signals 观测信号兜底 (Gemini candidates / YouTube INNERTUBE_CONTEXT_GL)
    for source in ('gemini', 'youtube'):
        for obs in observations:
            if not obs:
                continue
            signals = obs.get('signals') or {}
            if source == 'gemini':
                gem = signals.get('gemini') or {}
                cands = [normalize_country_code(c) for c in gem.get('candidates') or [] if normalize_country_code(c)]
                valid_cands = [c for c in cands if c not in RESTRICTED_POISON_COUNTRIES]
                if len(set(valid_cands)) == 1:
                    return valid_cands[0], 'gemini'
            elif source == 'youtube':
                yt = signals.get('youtube') or {}
                gls = [normalize_country_code(c) for c in yt.get('gl') or [] if normalize_country_code(c)]
                valid_gls = [c for c in gls if c not in RESTRICTED_POISON_COUNTRIES]
                if len(set(valid_gls)) == 1:
                    return valid_gls[0], 'youtube'
    return None, None


def apply_google_fallback(decision, google):
    """所有判为未知的节点在无分歧时以 Google/Gemini 观测地区兜底。属地分歧节点严禁以谷歌兜底。"""
    if decision['cc'] != 'UNK':
        return
    # 属地认定分歧不再以谷歌兜底：若存在分歧/冲突（且有实际证据参与冲突），绝不以谷歌兜底
    if decision.get('unknown_basis') in ('google_geoip_conflict', 'cross_ip_country_conflict') or decision.get('basis') in ('google_geoip_conflict', 'cross_ip_country_conflict'):
        return
    if decision.get('is_inconsistent') and decision.get('geoip_cc') != 'UNK':
        return
    cc, source = google_fallback_region(google)
    if not cc:
        return
    decision.update(cc=cc, country_zh=country_name_zh(cc), flag=flag_emoji(cc), scope='google_service_region',
                    basis=f'google_fallback_{source}', unknown_basis=decision['basis'], needs_review=True,
                    confidence='low' if decision['confidence'] != 'none' else 'none')


def probe_geolocation(proxies, *, egress=None, timeout=(3.0, 6.0)):
    """两条服务流水线和抽查工具共用；检测前后出口，分别查询每个实际出口。"""
    before = egress if egress is not None else probe_egress(proxies, timeout)
    google = probe_google_region(proxies, timeout)
    after = probe_egress(proxies, timeout)
    ips = list(dict.fromkeys(before.get('observed_ips', []) + after.get('observed_ips', [])))
    info_by_ip = {ip: query_ip_info(ip, timeout) for ip in ips}
    primary = before['ipv4']['ip'] or before['ipv6']['ip']
    info = info_by_ip.get(primary, empty_ip_info())
    initial_google_cc = google.get('country_code')
    if (not initial_google_cc or google.get('conflict')
            or info['country_code'] not in ('UNK', initial_google_cc)):
        # 仅冲突/缺失时再读一次；两次显式地区变化则撤销 Google 定国资格。
        repeated = probe_google_region(proxies, timeout)
        old_google = google
        if not initial_google_cc:
            google = {**repeated, 'initial_observation': old_google}
        else:
            google = {**old_google, 'confirmation': repeated}
            if repeated.get('country_code') and repeated['country_code'] != initial_google_cc:
                google.update(country_code=None, source=None, status='unstable', conflict=True,
                              region_candidates=sorted({initial_google_cc, repeated['country_code']}))
            elif not repeated.get('country_code'):
                google['confirmation_failed'] = True
        google['is_sent_to_china'] = bool(old_google.get('is_sent_to_china') or repeated.get('is_sent_to_china'))
        if google['is_sent_to_china']:
            google['gemini_available'] = False
        after = probe_egress(proxies, timeout)
        ips = list(dict.fromkeys(ips + after.get('observed_ips', [])))
        for ip in ips:
            if ip not in info_by_ip:
                info_by_ip[ip] = query_ip_info(ip, timeout)
    decision = arbitrate_geo(before.get('cf_trace'), google, info, ips)
    if google.get('confirmation_failed'):
        decision.update(confidence='low', needs_review=True)
    before_ips, after_ips = set(before.get('observed_ips', [])), set(after.get('observed_ips', []))
    stable = bool(before_ips and after_ips and before_ips == after_ips)
    per_ip_countries = {i['country_code'] for i in info_by_ip.values() if i['country_code'] != 'UNK'}
    if not primary:
        decision.update(cc='UNK', country_zh='未知', flag='🏳️', basis='egress_unverified', confidence='none', needs_review=True)
    if not stable or len(per_ip_countries) > 1 or decision['is_pool']:
        decision.update(confidence='low', needs_review=True)
        if len(per_ip_countries) > 1:
            decision['conflict'] = True
            decision['is_inconsistent'] = True
            if not decision['google_cc']:
                decision.update(cc='UNK', country_zh='未知', flag='🏳️', basis='cross_ip_country_conflict')
    apply_google_fallback(decision, google)
    decision['egress_stable'] = stable
    reputation = reputation_for_exits(info_by_ip, ips)
    if not stable:
        reputation.update(score=None, status='unknown', reason='egress_unstable')
    return {"cc": decision['cc'], "exit_ip": primary, "egress": before, "egress_after": after,
            "google_region": google, "ip_info": info, "ip_info_by_ip": info_by_ip,
            "ip_reputation": reputation, "geo_decision": decision,
            "is_geo_inconsistent": decision.get('is_inconsistent', False)}


def is_ip_region_inconsistent(row):
    """属地认定是否存在分歧：只读本轮仲裁结果，用于编号顺位与报告。"""
    dec = (row or {}).get("geo_decision") or {}
    if dec.get("is_inconsistent") or dec.get("conflict"):
        return True
    if "cross_ip_country_conflict" in (dec.get("basis"), dec.get("unknown_basis")):
        return True
    g_cc, geo_cc = dec.get("google_cc"), dec.get("geoip_cc")
    return bool(g_cc and geo_cc and geo_cc != "UNK" and g_cc != geo_cc)
