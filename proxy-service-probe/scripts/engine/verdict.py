# -*- coding: utf-8 -*-
"""
统一判定层：由本轮证据推出全部徽章，是全流程唯一的徽章来源。

规则 (references/naming-and-sorting.md、references/testing-criteria.md):
1. 实测优先：某一维度本轮测过就只用本轮证据；本轮没测该维度 (证据为 None) 时才继承原名标记。
2. 🏠 / ♥️ / _ISP 只在 residential_tier 中计算一次，Key 资格直接读取其结果。
3. ✨️ = AI 五项全通 (含 Hugging Face 完整访问与内容下载) + Groq + YouTube + 免盾通过 + WAF >= 85 且 >= 4 站 PASS + 丢包率 < Key 丢包门槛 + 非 WARP + 非送中。
4. ❇️ = AI 五项全通 + 出口稳定 + 非轮换池 + 非送中 + Sentinel 不是重度降智。
5. Key：直连、非 🏠、协议可作前置、非 WARP、出口已验证、复核稳定、丢包 < 门槛、测速达标；不设配额。
"""
import math
from dataclasses import dataclass, field
from typing import Optional

from .naming import Badges, normalize
from .regions import FOCUS_FAST_DIRECT_REGIONS

AI_CORE = ("openai", "claude", "gemini", "huggingface", "grok")
KEY_DISALLOWED_PROTOCOLS = frozenset({"http", "https", "socks", "socks5"})
SECONDARY_ASIA = frozenset({"KR"})
PROTOCOL_CLASS_SCORE = {"tls-tcp": 10, "self-enc": 6, "cdn-plain": 4, "udp": 3}
HOME_SCORE_MIN = 80  # 🏠 / ♥️ 的综合信誉门槛
SPARKLE_WAF_MIN = 85
SPARKLE_PASS_MIN = 4


@dataclass
class Options:
    key_max_loss_rate: float = 20.0
    min_stable_mbps: float = 12.0


@dataclass
class Evidence:
    """一个节点本轮的全部证据。维度字段为 None 表示本轮没有测该维度。"""
    proxy: dict
    cc: str = "UNK"
    geo: dict = field(default_factory=dict)       # geo_decision
    path: str = "direct"                          # direct / front
    exit_ip: Optional[str] = None
    loss_rate: Optional[float] = None
    delay: Optional[float] = None
    ai: Optional[dict] = None                     # {平台: bool}
    youtube: Optional[bool] = None
    shield: Optional[dict] = None                 # passed / waf_score / pass_count / sentinel_level / warp / cf_mitigated
    media: Optional[dict] = None                  # nf / dp
    reputation: Optional[dict] = None             # ip_reputation (status / score / residential_level)
    ip_info: Optional[dict] = None
    speed: Optional[dict] = None
    speed_qualified: Optional[bool] = None
    direct_unstable: bool = False
    iplc: bool = False                            # 原名含 IPLC/专线 (规范要求按名字保留)
    chromego: bool = False


def is_key_protocol_allowed(proxy) -> bool:
    proto = str((proxy or {}).get("type") or "").strip().lower()
    if proto in KEY_DISALLOWED_PROTOCOLS:
        return False
    # 无 TLS 的 vless 只有走 ws/grpc/http 传输层时才可前置 (裸 vless 明文易被干扰)
    if proto == "vless" and not proxy.get("tls") and not proxy.get("reality-opts"):
        return str(proxy.get("network") or "").lower() in ("ws", "grpc", "http")
    return True


def protocol_class(proxy) -> str:
    t = str(proxy.get("type") or "").lower()
    if t in ("hysteria2", "hysteria", "tuic"):
        return "udp"
    if t in ("ss", "shadowsocks"):
        return "self-enc"
    tls = bool(proxy.get("tls") or proxy.get("reality-opts"))
    if t == "vmess":
        return "tls-tcp" if tls else "self-enc"
    if t == "vless":
        return "tls-tcp" if tls else "cdn-plain"
    return "tls-tcp"


def is_landing_proxy(proxy) -> bool:
    """配置层面的落地角色：运行时实测标记优先，其次显式 dialer-proxy / detour。"""
    p = proxy or {}
    for key in ("_is_landing", "is_landing"):
        if isinstance(p.get(key), bool):
            return p[key]
    if p.get("path") in ("direct", "front"):
        return p["path"] == "front"
    return bool(p.get("dialer-proxy") or p.get("detour"))


def is_front_capable(proxy, residential=False, warp=False) -> bool:
    """可充当前置跳板 (不看测速)：非落地、协议允许、非 🏠、非 WARP。"""
    return not is_landing_proxy(proxy) and is_key_protocol_allowed(proxy) and not residential and not warp


def _score(rep):
    value = (rep or {}).get("score")
    observed = (rep or {}).get("status") == "observed"
    ok = type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100
    return value if (observed and ok) else None


def _poison(ev):
    tag = str((ev.geo or {}).get("poison_tag") or "").replace("[⚡WARP]", "")
    return tag.replace("_⚠️", "") or None


def _warp(ev, prior):
    if ev.shield is not None and ev.shield.get("warp") is not None:
        return bool(ev.shield["warp"])
    return bool(prior and prior.warp)


def _residential_level(ev):
    rep = ev.reputation or {}
    info = ev.ip_info or {}
    level = rep.get("residential_level") or info.get("residential_level")
    if level or not (info.get("asn") or info.get("isp") or info.get("ptr") or info.get("flags")):
        return level
    from core.residential_judge import classify_residential
    return classify_residential(ip=str(ev.exit_ip or ""), ptr=info.get("ptr"), asn_raw=info.get("asn"),
                                isp_name=info.get("isp") or "", ipinfo_flags=info.get("flags") or {}).get("level")


def residential_tier(ev: Evidence, prior: Optional[Badges] = None):
    """返回 (residential 🏠, isp _ISP, high_quality ♥️)。全流程唯一的家宽与纯净度判定。"""
    if _poison(ev) or _warp(ev, prior):
        return False, False, False
    if ev.reputation is None:
        p = prior or Badges(cc=ev.cc)
        return p.residential, p.isp and not ev.iplc, p.high_quality
    cf = bool((ev.shield or {}).get("cf_mitigated"))
    sc = _score(ev.reputation)
    clean = sc is not None and sc >= HOME_SCORE_MIN and not cf
    level = _residential_level(ev)
    if level == "Level 1: True Residential":
        # 原生家宽：信誉达标授 🏠，否则降为 _ISP (专线只留 _IPLC)
        return clean, (not clean) and not ev.iplc, clean
    if level == "Level 2: Commercial Dual-ISP":
        return False, not ev.iplc, clean
    if level == "Level 3: Residential Proxy":
        return False, False, False
    return False, False, clean


def _ai_all(ev):
    return all(bool(ev.ai.get(k)) for k in AI_CORE)


def decide(ev: Evidence, prior: Optional[Badges], opts: Options) -> Badges:
    """由证据得出徽章 (不含 Key / Fast / 编号)。prior 为原名解析结果，仅用于本轮未测的维度。"""
    p = prior or Badges(cc=ev.cc)
    geo = ev.geo or {}
    poison = _poison(ev)
    warp = _warp(ev, prior)
    heavy = (ev.shield or {}).get("sentinel_level") == "DEGRADED_HEAVY"
    if ev.ai is not None:
        ai = (_ai_all(ev) and geo.get("egress_stable", True) and not geo.get("is_pool") and not heavy)
        groq = bool(ev.ai.get("groq"))
    else:
        ai, groq = p.ai and not heavy, p.ai

    # ✨️：已测的组成项必须全部通过；任一组成项未测时，只有原名带 ✨️ 才保留
    parts = [ai and groq if ev.ai is not None else None, ev.youtube]
    if ev.shield is not None:
        s = ev.shield
        parts.append(bool(s.get("passed")) and (s.get("waf_score") or 0) >= SPARKLE_WAF_MIN
                     and (s.get("pass_count") or 0) >= SPARKLE_PASS_MIN)
    else:
        parts.append(None)
    measured = [x for x in parts if x is not None]
    loss_ok = ev.loss_rate is None or ev.loss_rate < opts.key_max_loss_rate
    sparkle = all(measured) and loss_ok and (len(measured) == len(parts) or p.sparkle)

    residential, isp, hq = residential_tier(ev, prior)
    google_cc = geo.get("google_cc") if geo else None
    google_us = google_cc == "US" if geo else p.goai
    media = ev.media if ev.media is not None else {"nf": p.nf, "dp": p.dp}
    yt_ok = bool(ev.youtube) if ev.youtube is not None else bool(p.yt or p.sparkle)
    b = Badges(cc=ev.cc, city=p.city if p.cc == ev.cc else "", sparkle=sparkle, residential=residential,
               high_quality=hq, ai=ai, iplc=ev.iplc, isp=isp, landing=ev.path == "front",
               usai=ev.cc == "US" and ai, goai=ev.cc != "US" and ai and bool(google_us),
               nf=bool(media.get("nf")), dp=bool(media.get("dp")), yt=yt_ok and not sparkle,
               chromego=ev.chromego, warp=warp, poison=poison)
    return normalize(b)


def key_eligibility(ev: Evidence, badges: Badges, opts: Options):
    """Key 资格：返回 (是否合格, 原因)。"""
    if ev.path != "direct" or badges.landing:
        return False, "落地节点不能作为前置跳板"
    if badges.residential:
        return False, "真家宽节点专作高纯净出口，不作为前置跳板"
    if ev.direct_unstable:
        return False, "直连复核未通过(链路不稳定)"
    if not is_key_protocol_allowed(ev.proxy):
        return False, f"{str(ev.proxy.get('type') or '').upper()}协议不支持作前置跳板"
    if badges.warp:
        return False, "WARP套壳节点不支持作前置跳板"
    if not ev.exit_ip:
        return False, "代理出口未确认"
    if ev.loss_rate is not None and ev.loss_rate >= opts.key_max_loss_rate:
        return False, f"丢包率过高({ev.loss_rate:.0f}% >= {opts.key_max_loss_rate:.0f}%)"
    if not ev.speed_qualified:
        return False, f"测速未达标(稳态 {(ev.speed or {}).get('stable_mbps')}Mbps)"
    return True, "ok"


def key_score(ev: Evidence, opts: Options) -> float:
    """前置排序评分 (满分约 48)：协议 + 核心区 + 速度 + 延迟 + 低丢包，地理污染轻微降权。"""
    score = float(PROTOCOL_CLASS_SCORE.get(protocol_class(ev.proxy), 5))
    if ev.cc in FOCUS_FAST_DIRECT_REGIONS:
        score += 8.0
    elif ev.cc in SECONDARY_ASIA:
        score += 5.0
    speed = float((ev.speed or {}).get("stable_mbps") or 0.0)
    if speed > 0:
        score += 15.0 * min(1.0, math.log10(speed / opts.min_stable_mbps + 1) / math.log10(20.0))
    if ev.delay:
        score += 10.0 * max(0.0, min(1.0, 1.0 - (ev.delay - 50.0) / 300.0))
    if ev.loss_rate is not None and opts.key_max_loss_rate > 0:
        score += 5.0 * max(0.0, min(1.0, 1.0 - ev.loss_rate / opts.key_max_loss_rate))
    if _poison(ev):
        score -= 2.0
    return round(score, 1)


def apply_speed_badges(badges: Badges, eligible: bool, speed_qualified: bool, protocol_ok: bool = True) -> None:
    """
    速度档前缀 (四选一，就地修改)：
    - Key：具备资格且测速达标；
    - Fast：落地节点测速达标 (落地没有 Go/Mid)；
    - Go：直连、测速达标，但协议不能作前置 (http/https/socks/socks5、无 TLS 且非 ws/grpc/http 的 vless)；
    - Mid：其余直连节点 (测速未达标、家宽、WARP、复核不稳定、高丢包等)，保证每个直连节点都有关键词。
    """
    direct = not badges.landing
    badges.key = bool(eligible and speed_qualified)
    badges.fast = bool(not direct and speed_qualified and not badges.key)
    badges.go = bool(direct and speed_qualified and not protocol_ok and not badges.key)
    badges.mid = bool(direct and not badges.key and not badges.go)
