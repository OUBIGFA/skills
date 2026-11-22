# -*- coding: utf-8 -*-
"""
Key (优质前置跳板) 节点判定、评分与优选模块 (移植自 freenode 核心)。

核心准入原则:
1. 严禁 HTTP/HTTPS 与 SOCKS 协议作为 Key 前置跳板 (无加密易被干扰，且 CONNECT 无法中转非标端口落地节点)。
2. 落地节点 (_Lnd, _USAI, dialer-proxy) 绝不可作为前置跳板。
3. 必须具备可核实的真实代理出网出口，绝不可与本地跑机基线出口重合。
4. 必须通过完整持续下载测速 (默认: 稳态速度 >= 12 Mbps 且 2 秒滑动最低 >= 6 Mbps)。
5. 高速直连核心地区 (HK/TW/JP/SG) 首选，次级亚太地区 (KR) 次之，TLS-TCP 强加密协议优先。
"""
import math

from .egress_geo import FOCUS_FAST_DIRECT_REGIONS, valid_reputation_score
from .speed_probe import DEFAULT_MIN_FLOOR_MBPS, DEFAULT_MIN_STABLE_MBPS, speed_qualified

# 严禁作为前置跳板的协议 (无法胜任落地中转)
KEY_DISALLOWED_PROTOCOLS = frozenset({"http", "https", "socks", "socks5"})

FOCUS_DIRECT_CORE = FOCUS_FAST_DIRECT_REGIONS
ASIA_CORE = FOCUS_DIRECT_CORE | frozenset({"KR"})
SECONDARY_ASIA_BONUS = 5.0
DEFAULT_KEY_MAX_LOSS_RATE = 20.0  # Key 优质跳板丢包率硬门槛: >= 20% 严禁充当前置

PROTOCOL_CLASS_SCORE = {
    "tls-tcp": 10,     # vless/vmess/trojan + TLS/Reality/gRPC, anytls
    "self-enc": 6,     # ss/shadowsocks, 无 TLS 的 vmess
    "udp": 3,          # hysteria2 / tuic
    "cdn-plain": 4,    # 无 TLS 的 vless ws
}


def is_key_protocol_allowed(proxy):
    """判定节点协议是否具备作为前置跳板的资格。"""
    if not isinstance(proxy, dict):
        return False
    proto = (proxy.get("type") or "").strip().lower()
    if proto in KEY_DISALLOWED_PROTOCOLS:
        return False
    # vless 未开 TLS 时仅允许 ws/grpc/http 等传输层
    if proto == "vless" and not proxy.get("tls") and not proxy.get("reality-opts"):
        network = (proxy.get("network") or "").lower()
        return network in ("ws", "grpc", "http")
    return True


def protocol_class(proxy):
    """计算协议类别"""
    t = (proxy.get("type") or "").lower()
    if t in ("hysteria2", "hysteria", "tuic"):
        return "udp"
    if t in ("ss", "shadowsocks"):
        return "self-enc"
    if t == "vmess":
        return "tls-tcp" if (proxy.get("tls") or proxy.get("reality-opts")) else "self-enc"
    if t == "vless":
        return "tls-tcp" if (proxy.get("tls") or proxy.get("reality-opts")) else "cdn-plain"
    return "tls-tcp"


def is_landing_role(proxy):
    """判断节点是否为落地角色 (需通过前置中转出网，不可作为直连或前置跳板)。"""
    if not isinstance(proxy, dict):
        return False
    if proxy.get("_is_landing") is False or proxy.get("is_landing") is False or proxy.get("path") == "direct":
        return False
    if proxy.get("_is_landing") is True or proxy.get("is_landing") is True or proxy.get("path") == "front":
        return True
    name = proxy.get("name", "")
    # 注意: 有 USAI 后缀但为直连节点的不是落地角色，只有 _Lnd、明确配置 dialer-proxy/detour 或显式标记才作为落地
    return bool(
        "_Lnd" in name or
        proxy.get("dialer-proxy") or
        proxy.get("detour")
    )


def _norm_server_host(proxy):
    return str((proxy or {}).get("server") or "").strip().lower().rstrip(".")


def is_warp_wrapped(proxy, row=None):
    """判定节点是否为 WARP 套壳出口。"""
    p = proxy if isinstance(proxy, dict) else {}
    r = row if isinstance(row, dict) else {}
    name = str(p.get("name") or p.get("tag") or r.get("final_name") or "")
    shield_det = r.get("shield_details") or p.get("_shield_details") or {}
    waf_eval = shield_det.get("waf_evaluation") or {}
    return bool(
        r.get("is_warp")
        or p.get("_is_warp")
        or p.get("is_warp")
        or shield_det.get("is_warp_wrapped")
        or waf_eval.get("is_warp_wrapped")
        or "[⚡WARP]" in name
    )


def _has_geo_poison(proxy, row=None):
    p = proxy if isinstance(proxy, dict) else {}
    r = row if isinstance(row, dict) else {}
    name = str(p.get("name") or p.get("tag") or r.get("final_name") or "")
    geo_dec = r.get("geo_decision") or p.get("_geo_decision") or {}
    poison_tag = str(geo_dec.get("poison_tag") or "").replace("[⚡WARP]", "")
    return bool(poison_tag or "_⚠️" in name)


def is_true_residential(proxy, ip_reputation=None, ip_info=None, row=None):
    """
    判定节点是否为真家宽 (🏠) 节点（必须在 tag_and_rename_nodes 执行前也能从 ip_reputation 准确识别）。
    真家宽专作高纯净终端出口，一律排除在 Key 前置跳板评选之外；
    注意: 商用双 ISP (Level 2) 或因低信誉/WARP/地理污染降级为 _ISP 的节点不是 🏠，可正常参评。
    """
    p = proxy if isinstance(proxy, dict) else {}
    r = row if isinstance(row, dict) else {}
    name = str(p.get("name") or p.get("tag") or r.get("final_name") or "")

    if is_warp_wrapped(p, r) or _has_geo_poison(p, r):
        return False

    # 显式布尔标记或既有规范 🏠 徽章
    if r.get("is_residential") is False or p.get("_is_residential") is False or p.get("is_residential") is False:
        return False
    if r.get("is_residential") is True or p.get("_is_residential") is True or p.get("is_residential") is True:
        return True
    if "🏠" in name:
        return True

    rep = ip_reputation or r.get("ip_reputation") or p.get("_ip_reputation") or {}
    info = ip_info or r.get("ip_info") or p.get("_ip_info") or {}
    res_level = (
        r.get("residential_level")
        or info.get("residential_level")
        or rep.get("residential_level")
        or (rep.get("details") or {}).get("residential_level")
    )
    if res_level == "Level 1: True Residential":
        sc = valid_reputation_score(rep.get("score"))
        if rep.get("status") == "observed" and sc is not None and sc < 80:
            return False
        # 检查是否有 cf-mitigated 硬拦截（硬拦截节点在 tagger 中会剥夺 🏠 降为 _ISP）
        shield_det = r.get("shield_details") or p.get("_shield_details") or {}
        waf_eval = shield_det.get("waf_evaluation") or {}
        has_cf_mitigated = bool(
            r.get("any_cf_mitigated")
            or p.get("_any_cf_mitigated")
            or shield_det.get("any_cf_mitigated")
            or waf_eval.get("any_cf_mitigated")
            or any(item.get("cf_mitigated") for item in (waf_eval.get("probes") or {}).values())
        )
        if has_cf_mitigated:
            return False
        return True
    return False


def evaluate_key_node(proxy, speed_result=None, egress_result=None, delay=None,
                      min_stable_mbps=DEFAULT_MIN_STABLE_MBPS, min_floor_mbps=DEFAULT_MIN_FLOOR_MBPS,
                      is_landing=False, loss_rate=None, max_loss_rate=DEFAULT_KEY_MAX_LOSS_RATE,
                      ip_reputation=None, ip_info=None, direct_unstable=False, is_warp=None):
    """
    对单个节点进行 Key 前置跳板资格判定与综合打分。
    is_landing: 流水线实测的落地角色 (直连不通、经前置才连通)；这类节点名称与配置里未必带落地标记，同样不能作前置。
    loss_rate: 测活阶段测得的丢包率 (%)，>= max_loss_rate (默认 20%) 严禁充当前置跳板。
    返回: (eligible: bool, score: float, reason: str)
    """
    row_ctx = egress_result if isinstance(egress_result, dict) else {}
    if is_landing or is_landing_role(proxy):
        return False, 0.0, "落地节点不能作为前置跳板"

    if is_true_residential(proxy, ip_reputation=ip_reputation, ip_info=ip_info, row=row_ctx):
        return False, 0.0, "真家宽节点专作高纯净出口，不作为前置跳板"

    if direct_unstable or row_ctx.get("direct_unstable"):
        return False, 0.0, "直连复核未通过(链路不稳定)"

    proto = (proxy.get("type") or "").strip().lower()
    if not is_key_protocol_allowed(proxy):
        return False, 0.0, f"{proto.upper()}协议不支持作前置跳板"

    warp = is_warp if is_warp is not None else is_warp_wrapped(proxy, row_ctx)
    if warp:
        return False, 0.0, "WARP套壳节点不支持作前置跳板"

    # 出口核验
    if egress_result:
        if egress_result.get("runner_ip_match"):
            return False, 0.0, "代理出口与跑机基线重合"
        if not egress_result.get("exit_ip") and not egress_result.get("observed_ips"):
            return False, 0.0, "代理出网未确认"

    # 丢包率硬门槛: Key 节点作为前置跳板要求极高稳定性，丢包率 >= max_loss_rate (默认 20%) 严禁充当 Key
    if loss_rate is not None and loss_rate >= max_loss_rate:
        return False, 0.0, f"丢包率过高({loss_rate:.0f}% >= {max_loss_rate:.0f}%)"

    # 测速硬门槛
    speed_mbps = 0.0
    if speed_result is not None:
        if not speed_qualified(speed_result, min_stable_mbps, min_floor_mbps):
            return False, 0.0, f"测速未达标(稳态 {speed_result.get('stable_mbps')}Mbps)"
        speed_mbps = float(speed_result.get("stable_mbps") or 0.0)
    else:
        # 未开启测速时不支持评选为 Key (必须有实测带宽证据)
        return False, 0.0, "缺少下载测速达标证据"

    # 综合质量评分 (满分约 55)
    score = 0.0

    # 1. 协议类别分 (3 ~ 10 分)
    p_class = protocol_class(proxy)
    score += PROTOCOL_CLASS_SCORE.get(p_class, 5)

    # 2. 高速直连核心地区加分 (HK/TW/JP/SG 首选 +8.0，次级亚太 KR +5.0)
    cc = proxy.get("_country_code") or ((egress_result.get("cc") or egress_result.get("country")) if egress_result else "")
    if cc in FOCUS_DIRECT_CORE:
        score += 8.0
    elif cc in ASIA_CORE:
        score += SECONDARY_ASIA_BONUS

    # 3. 带宽速率对数分 (按超出合格门槛的倍数计分，0 ~ 15 分)
    if speed_mbps > 0:
        rate_ratio = speed_mbps / min_stable_mbps
        score += 15.0 * min(1.0, math.log10(rate_ratio + 1) / math.log10(20.0))

    # 4. 延迟加分 (0 ~ 10 分)
    if delay is not None and delay > 0:
        # 延迟低于 100ms 满分，350ms 以上 0 分
        score += 10.0 * max(0.0, min(1.0, 1.0 - (delay - 50.0) / 300.0))

    # 5. 丢包与稳定性加分 (0 ~ 5 分)
    if loss_rate is not None and max_loss_rate > 0:
        score += 5.0 * max(0.0, min(1.0, 1.0 - (loss_rate / max_loss_rate)))

    # 6. 送中/地理污染轻微降权 (-2.0)，相近性能下优先干净出口
    if _has_geo_poison(proxy, row_ctx):
        score -= 2.0

    score = round(score, 1)
    return True, score, "ok"


def select_key_nodes(results, max_keys=None, per_country_cap=None, min_stable_mbps=DEFAULT_MIN_STABLE_MBPS,
                     min_floor_mbps=DEFAULT_MIN_FLOOR_MBPS, max_loss_rate=DEFAULT_KEY_MAX_LOSS_RATE,
                     per_server_cap=None):
    """
    从一组检测结果中评选 Key 节点。
    默认不设总量/国家/服务器配额上限：只要是直连、非真家宽 (🏠)、非禁入协议 (HTTP/HTTPS/SOCKS)、
    非 WARP、低丢包且测速达标的节点（包含带有 _⚠️CN 等地理污染标记的节点）全部授予 Key。
    若调用方显式传入 max_keys / per_country_cap / per_server_cap，则按对应配额截断。
    results 列表中每个 dict 应包含:
      - proxy: 节点字典
      - speed_result: 持续测速结果
      - egress_result: 出口检测结果
      - delay: 握手延迟
      - loss_rate / liveness: 丢包率 (可选)
    """
    candidates = []
    for r in results:
        p = r["proxy"]
        loss_val = r.get("loss_rate") if r.get("loss_rate") is not None else (r.get("liveness") or {}).get("loss_rate")
        eligible, score, reason = evaluate_key_node(
            proxy=p,
            speed_result=r.get("speed_result"),
            egress_result=r.get("egress_result") or r,
            delay=r.get("delay"),
            min_stable_mbps=min_stable_mbps,
            min_floor_mbps=min_floor_mbps,
            is_landing=bool(r.get("is_landing")),
            loss_rate=loss_val,
            max_loss_rate=max_loss_rate,
            ip_reputation=r.get("ip_reputation"),
            ip_info=r.get("ip_info"),
            direct_unstable=bool(r.get("direct_unstable")),
            is_warp=r.get("is_warp"),
        )
        r["is_key"] = False
        p["_is_key"] = False
        p.pop("_key_score", None)
        r["key_score"] = score
        r["key_reason"] = reason
        if eligible:
            candidates.append(r)

    # 优选排序: 评分降序 -> 测速中位数降序 -> 延迟升序
    candidates.sort(
        key=lambda item: (
            -float(item.get("key_score") or 0.0),
            -float((item.get("speed_result") or {}).get("stable_mbps") or 0.0),
            float(item.get("delay") or 9999.0)
        )
    )

    chosen = []
    country_counts = {}
    server_counts = {}
    cc_server_counts = {}
    deferred = []

    def _accept(r):
        cc = r.get("cc") or r["proxy"].get("_country_code") or "UNK"
        srv = _norm_server_host(r["proxy"])
        country_counts[cc] = country_counts.get(cc, 0) + 1
        if srv:
            server_counts[srv] = server_counts.get(srv, 0) + 1
            cc_server_counts[(cc, srv)] = cc_server_counts.get((cc, srv), 0) + 1
        r["is_key"] = True
        r["key_reason"] = "ok"
        p = r["proxy"]
        p["_is_key"] = True
        p["_key_score"] = r["key_score"]
        chosen.append(r)

    for r in candidates:
        if max_keys is not None and len(chosen) >= max_keys:
            r["key_reason"] = "总量配额已满"
            continue
        cc = r.get("cc") or r["proxy"].get("_country_code") or "UNK"
        if per_country_cap is not None and country_counts.get(cc, 0) >= per_country_cap:
            r["key_reason"] = f"国家 {cc} 配额已满"
            continue
        srv = _norm_server_host(r["proxy"])
        if srv and per_server_cap is not None and (cc_server_counts.get((cc, srv), 0) >= 1 or server_counts.get(srv, 0) >= per_server_cap):
            r["key_reason"] = f"同服务器 {srv} 配额已满"
            deferred.append(r)
            continue
        _accept(r)

    # 若受服务器多样性限制后名额仍未满，按评分从 deferred 中补齐，仍遵守总量与单国上限
    for r in deferred:
        if max_keys is not None and len(chosen) >= max_keys:
            if r.get("key_reason", "").startswith("同服务器"):
                r["key_reason"] = "总量配额已满"
            continue
        cc = r.get("cc") or r["proxy"].get("_country_code") or "UNK"
        if per_country_cap is not None and country_counts.get(cc, 0) >= per_country_cap:
            r["key_reason"] = f"国家 {cc} 配额已满"
            continue
        _accept(r)

    return chosen


def is_front_capable(proxy, row=None):
    """协议、角色与纯净要求上可以充当前置跳板 (不看测速)，排除落地、禁入协议、真家宽与 WARP。"""
    return (
        not is_landing_role(proxy)
        and is_key_protocol_allowed(proxy)
        and not is_true_residential(proxy, row=row)
        and not is_warp_wrapped(proxy, row=row)
    )


def rank_front_candidates(results, min_stable_mbps, min_floor_mbps, max_loss_rate=DEFAULT_KEY_MAX_LOSS_RATE):
    """按 Key 评分规则给达到指定测速档的可前置节点排序 (只读，不改动 results)；返回 [(评分, 稳态速度, row)] 降序。"""
    ranked = []
    for r in results:
        loss_val = r.get("loss_rate") if r.get("loss_rate") is not None else (r.get("liveness") or {}).get("loss_rate")
        eligible, score, _ = evaluate_key_node(
            proxy=r["proxy"], speed_result=r.get("speed_result"), egress_result=r.get("egress_result") or r,
            delay=r.get("delay"), min_stable_mbps=min_stable_mbps, min_floor_mbps=min_floor_mbps,
            is_landing=bool(r.get("is_landing")), loss_rate=loss_val, max_loss_rate=max_loss_rate,
            ip_reputation=r.get("ip_reputation"), ip_info=r.get("ip_info"),
            direct_unstable=bool(r.get("direct_unstable")), is_warp=r.get("is_warp"))
        if eligible:
            ranked.append((score, float((r.get("speed_result") or {}).get("stable_mbps") or 0.0), r))
    ranked.sort(key=lambda item: (-item[0], -item[1]))
    return ranked


def pick_front_nodes(results, fallback_tier, max_count=10):
    """
    为"直连不可达、需经前置"的节点挑选测试前置与配置前置池。
    优先已评出的 Key (按评分)；没有 Key 时，从达到备用档 (fallback_tier=(稳态, 最低)，约 1080p 流畅) 且
    具备前置资格的直连节点中按同一评分规则取前 max_count 个。
    返回 (前置行列表, "key" | "fallback" | None)，列表首个即测试用前置。
    """
    keys = [r for r in results if r.get("is_key")]
    if keys:
        keys.sort(key=lambda item: -float(item.get("key_score") or 0.0))
        return keys, "key"

    ranked = rank_front_candidates(results, *fallback_tier)
    if not ranked:
        return [], None
    return [r for _, _, r in ranked[:max_count]], "fallback"
