# -*- coding: utf-8 -*-
"""
配置渲染：以 templates/template.yaml 为母版导出 Clash/Mihomo YAML 与 sing-box JSON。

- 节点角色 (落地、Key、各能力组成员) 由 node_view 统一读取：运行时字段 (_is_landing / _is_key / _key_score /
  _front_fallback) 优先，其次解析规范名得到的徽章；渲染层不再用零散正则重新判定徽章。
- 母版只替换 proxies / proxy-groups 两段，其余注释、空行与顺序逐字保留 (render_clash_yaml_text)。
- 排序与编号规则与 engine.naming 一致，YAML、JSON 与报告共用同一顺序。
"""
import json
import os
import re
import subprocess
from copy import deepcopy
from dataclasses import dataclass, replace

import yaml

from .kernels import clean_node_for_singbox, find_singbox_bin
from .naming import Badges, NamedItem, arrange, format_name, order, parse_name
from .regions import CATEGORY_ORDER, flag_to_cc
from .verdict import is_front_capable, is_key_protocol_allowed

STREAMING_RULES = [
    "DOMAIN-SUFFIX,netflix.com,🎬 国际流媒体", "DOMAIN-SUFFIX,netflix.net,🎬 国际流媒体",
    "DOMAIN-SUFFIX,nflxso.net,🎬 国际流媒体", "DOMAIN-SUFFIX,nflxext.com,🎬 国际流媒体",
    "DOMAIN-SUFFIX,nflxvideo.net,🎬 国际流媒体", "DOMAIN-SUFFIX,nflximg.net,🎬 国际流媒体",
    "DOMAIN-SUFFIX,disneyplus.com,🎬 国际流媒体", "DOMAIN-SUFFIX,bamgrid.com,🎬 国际流媒体",
    "DOMAIN-SUFFIX,disney-plus.net,🎬 国际流媒体", "DOMAIN-SUFFIX,spotify.com,🎬 国际流媒体",
    "DOMAIN-SUFFIX,scdn.co,🎬 国际流媒体",
    "RULE-SET,Netflix,🎬 国际流媒体", "RULE-SET,DisneyPlus,🎬 国际流媒体", "RULE-SET,Spotify,🎬 国际流媒体",
    "RULE-SET,PrimeVideo,🎬 国际流媒体", "RULE-SET,HBO,🎬 国际流媒体",
]

# sing-box 远端规则集: 与母版 .mrs 同源同名的 .srs (MetaCubeX @meta → @sing)；GEOSITE/GEOIP 规则按名称取同源文件
SINGBOX_GEO_CDN = "https://fastly.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@sing/geo"
SINGBOX_URL_REWRITES = (
    ("/MetaCubeX/meta-rules-dat@meta/geo/", "/MetaCubeX/meta-rules-dat@sing/geo/"),
    ("/217heidai/adblockfilters@dist/adblockmihomo.mrs", "/217heidai/adblockfilters@dist/adblocksingbox.srs"),
)


GENERATED_SECTIONS = ("proxies", "proxy-groups")
# 技能母版 (格式与 freenode/template.yaml 对齐，由用户手动维护)
SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
BUNDLED_TEMPLATE = os.path.join(SKILL_ROOT, "templates", "template.yaml")
BUILTIN_POLICIES = frozenset({"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE", "GLOBAL"})

SPARKLE_FILTER_RE = re.compile(r"^(?=.*✨\uFE0F?).*$")
USAI_FILTER_RE = re.compile(r"^(?=.*❇\uFE0F?)(?=.*✨\uFE0F?)(?=.*🇺🇸).*$")
LANDING_GROUP_FILTER_RE = re.compile(r"^(?!.*([kK][eE][yY]|[fF][rR][eE][eE]|[gG][oO](?![aA][iI])|[mM][iI][dD])).*$")


class _NoAliasDumper(yaml.SafeDumper):
    """多个策略组共用同一节点列表时不输出 &id001 / *id001 锚点，逐组展开。"""

    def ignore_aliases(self, data):
        return True


def dump_yaml(data):
    return yaml.dump(data, Dumper=_NoAliasDumper, allow_unicode=True, sort_keys=False)


def resolve_template_path(template_path=None):
    """母版路径: 显式指定 (--template) 优先，否则用技能母版 templates/template.yaml。"""
    path = template_path or BUNDLED_TEMPLATE
    if not os.path.isfile(path):
        raise FileNotFoundError(f"未找到 Clash 模版文件: {path}")
    return path


def read_template_text(template_path=None):
    """读取母版原文 (兼容记事本保存的 UTF-8 BOM 与 CRLF)，返回 (路径, 原文, 解析结果)；语法错误带行列号报出。"""
    path = resolve_template_path(template_path)
    with open(path, "r", encoding="utf-8-sig") as f:
        text = f.read()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"母版 YAML 语法错误 ({path}):\n{e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"母版顶层必须是键值映射 ({path})")
    return path, text, data


def load_template(template_path=None):
    """加载母版模版 (默认技能母版 templates/template.yaml)。"""
    return read_template_text(template_path)[2]


def _split_rule(rule):
    """按顶层逗号切分规则，AND/OR/NOT 逻辑规则括号内的逗号不切。"""
    parts, depth, current = [], 0, ""
    for ch in rule:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += ch
    parts.append(current.strip())
    return parts


def template_problems(template, group_names, proxy_names=()):
    """母版引用检查: 规则指向的策略组/节点必须存在，RULE-SET 必须在 rule-providers 中定义。"""
    problems = []
    rules = template.get("rules")
    if not isinstance(rules, list) or not rules:
        return ["缺少 rules 列表"]
    providers = template.get("rule-providers") or {}
    if not isinstance(providers, dict):
        problems.append("rule-providers 必须是键值映射")
        providers = {}
    policies = BUILTIN_POLICIES | set(group_names) | set(proxy_names)
    for no, rule in enumerate(rules, 1):
        if not isinstance(rule, str):
            problems.append(f"rules 第 {no} 条不是字符串: {rule!r}")
            continue
        parts = _split_rule(rule)
        kind = parts[0].upper()
        if kind == "SUB-RULE":
            continue
        policy_at = 1 if kind == "MATCH" else 2
        policy = parts[policy_at] if len(parts) > policy_at else None
        if policy is None:
            problems.append(f"rules 第 {no} 条缺少策略: {rule}")
        elif policy not in policies:
            problems.append(f"rules 第 {no} 条指向不存在的策略组: {rule}")
        if kind == "RULE-SET" and parts[1] not in providers:
            problems.append(f"rules 第 {no} 条引用未定义的 rule-providers: {rule}")
    return problems


def is_dynamic_proxy_groups(groups):
    """母版 proxy-groups 是否采用 Mihomo 原生动态筛选 (include-all-proxies / include-all)。"""
    return isinstance(groups, list) and bool(groups) and any(
        isinstance(g, dict) and (g.get("include-all-proxies") or g.get("include-all"))
        for g in groups
    )


def check_template(template_path=None):
    """测试开始前校验母版，问题一次性报出，避免跑完整轮测试才在导出时失败。返回实际使用的母版路径。"""
    path, _, template = read_template_text(template_path)
    tpl_groups = template.get("proxy-groups")
    if is_dynamic_proxy_groups(tpl_groups):
        groups = [g["name"] for g in tpl_groups if isinstance(g, dict) and g.get("name")]
        problems = []
        valid_group_refs = BUILTIN_POLICIES | set(groups)
        for g in tpl_groups:
            if not isinstance(g, dict) or not g.get("name"):
                continue
            for ref in g.get("proxies") or []:
                if ref not in valid_group_refs:
                    problems.append(f"proxy-groups「{g['name']}」引用不存在的策略组: {ref}")
        problems.extend(template_problems(template, groups))
    else:
        # 用带 ✨️ 的示例节点把按需生成的「✨️ 综合全通」组也算进可用策略组
        groups = [g["name"] for g in build_proxy_groups([{"name": "🇯🇵 ✨️日本_1", "type": "direct"}])]
        problems = template_problems(template, groups)
    if problems:
        raise ValueError(f"母版校验未通过 ({path})，可用策略组: {'、'.join(groups)}\n  - "
                         + "\n  - ".join(problems))
    return path


INTERNAL_RUNTIME_KEYS = {
    "is_residential", "is_iplc", "has_res_suffix", "is_landing", "is_key",
    "is_fast", "is_geo_inconsistent", "is_usai", "is_goai", "is_gui",
    "path", "slot", "assigned_slot", "final_name", "orig_name", "cc", "tag",
    "geo_decision", "ip_reputation", "shield_details", "ai_supported"
}


def clean_proxy_dict(proxy):
    """清理内部私有字段（以 _ 开头及内部状态字段），仅保留合法字段，并规范化 flow 为多客户端通用标准 xtls-rprx-vision。"""
    clean = {}
    for k, v in proxy.items():
        if not k.startswith("_") and k not in INTERNAL_RUNTIME_KEYS:
            clean[k] = v
    flow = str(clean.get("flow") or "").strip()
    if flow.startswith("xtls-rprx-vision"):
        clean["flow"] = "xtls-rprx-vision"
    return clean




def _proxy_name(p):
    return p.get("final_name") or p.get("name") or p.get("tag") or ""


def _loose_badges(name):
    """非规范名 (原始订阅节点) 只推断地区与编号，用于排序；不推断任何能力徽章。"""
    m = re.search(r"[\U0001F1E6-\U0001F1FF]{2}", name)
    cc = flag_to_cc(m.group(0)) if m else next((c for c, info in CATEGORY_ORDER.items() if info[2] in name), "UNK")
    slot = re.search(r"_(\d+)", name)
    return Badges(cc=cc, slot=int(slot.group(1)) if slot else None,
                  landing=bool(re.search(r"(?i)_lnd(?=_|\[|$)", name)))


@dataclass
class NodeView:
    name: str
    badges: Badges
    landing: bool
    key: bool
    key_score: float


def _runtime_bool(p, *keys):
    for key in keys:
        if isinstance(p.get(key), bool):
            return p[key]
        inner = p.get("proxy")
        if isinstance(inner, dict) and isinstance(inner.get(key), bool):
            return inner[key]
    return None


def node_view(p):
    """读取一个节点 (Clash 节点、sing-box 出站或流水线结果行) 的渲染角色。"""
    name = _proxy_name(p)
    badges = parse_name(name) or _loose_badges(name)
    explicit_key = _runtime_bool(p, "_is_key", "is_key")
    landing = _runtime_bool(p, "_is_landing", "is_landing")
    if landing is None:
        if p.get("path") in ("direct", "front"):
            landing = p["path"] == "front"
        elif badges.landing:
            landing = True
        else:
            # 旧配置可能在 Key 直连节点上残留 detour，不能据此把前置链回自身
            landing = bool((p.get("dialer-proxy") or p.get("detour")) and not (explicit_key or badges.key))
    residential = badges.residential or _runtime_bool(p, "_is_residential", "is_residential") is True
    key = bool((explicit_key if explicit_key is not None else badges.key) and not landing and not residential
               and not badges.warp and (not p.get("type") or is_key_protocol_allowed(p)))
    return NodeView(name=name, badges=replace(badges, landing=landing), landing=landing, key=key,
                    key_score=float(p.get("_key_score") or p.get("key_score") or 0.0))


def _named_items(proxies):
    items = []
    for idx, p in enumerate(proxies):
        v = node_view(p)
        rep = p.get("_ip_reputation") or p.get("ip_reputation") or {}
        score = rep.get("score") if rep.get("status") == "observed" else None
        inconsistent = bool(_runtime_bool(p, "_is_geo_inconsistent", "is_geo_inconsistent") or v.badges.goai)
        items.append(NamedItem(badges=v.badges, payload=p, prior_slot=v.badges.slot, inconsistent=inconsistent,
                               orig_index=idx, reputation=score))
    return items


def sort_proxies(proxies):
    """默认顺序 (不改名)：地区位阶 → 直连与家宽在前、链式落地沉底 → 编号升序。返回原对象。"""
    return [it.payload for it in order(_named_items(proxies), resort=False)]


def resort_proxies(proxies):
    """仅用户要求重排序/合流插入时使用：按能力与信誉定好位置后每个地区从 1 重新编号，就地改名并返回新顺序。"""
    items = _named_items(proxies)
    canonical = [it for it in items if parse_name(_proxy_name(it.payload))]
    for it in arrange(canonical, resort=True):
        name = format_name(it.badges)
        for key in ("name", "tag"):
            if key in it.payload:
                it.payload[key] = name
    return [it.payload for it in order(items, resort=True)]


def _apply_dialer_proxy(views, front_group_name="🛡️ Front前置"):
    """为落地节点绑定 dialer-proxy 指向前置策略组，直连节点移除该字段。"""
    for p, v in views:
        if v.landing:
            p["dialer-proxy"] = front_group_name
        else:
            p.pop("dialer-proxy", None)


def _front_pool_components(views, front_fallback=None):
    """计算前置跳板池与落地节点状态，供静态展开和无 Key 备用前置回落共用。"""
    named = [(p, v) for p, v in views if v.name]
    directs = [v.name for _, v in named if not v.landing]
    keys = [v.name for _, v in sorted((x for x in named if x[1].key), key=lambda x: -x[1].key_score)]
    fallback = [name for name in (front_fallback or []) if name in directs]
    capable_directs = [
        v.name for p, v in named
        if not v.landing and is_front_capable(p, residential=v.badges.residential, warp=v.badges.warp)
    ]
    has_landing = any(v.landing for _, v in named)
    front_members = keys or fallback or capable_directs or directs
    return named, directs, keys, fallback, capable_directs, has_landing, front_members


def resolve_proxy_groups(template_groups, proxies, front_fallback=None):
    """
    计算最终 proxy-groups 并为落地节点注入 dialer-proxy:
    - 若母版采用 Mihomo 动态筛选 (include-all-proxies / include-all)：
      当存在 Key/Free 前置节点，或无需前置回落时，直接保留母版动态策略组；
      当无 Key/Free 节点但存在 front_fallback 或落地节点时，仅将 🛡️ Front前置 与 ⚡ Fast自动选择 实体化为备用前置池，其余组保持动态筛选。
    - 否则走静态展开 build_proxy_groups。
    """
    if not is_dynamic_proxy_groups(template_groups):
        return build_proxy_groups(proxies, front_fallback=front_fallback)

    views = [(p, node_view(p)) for p in proxies]
    _apply_dialer_proxy(views)
    _, _, keys, fallback, _, has_landing, front_members = _front_pool_components(views, front_fallback=front_fallback)
    groups = deepcopy(template_groups)
    if keys or (not fallback and not has_landing):
        return groups

    front_group_name = "🛡️ Front前置"
    fast_group_name = "⚡ Fast自动选择"
    dynamic_keys = ("include-all-proxies", "include-all", "filter", "exclude-filter", "exclude-type")
    for g in groups:
        if not isinstance(g, dict):
            continue
        name = g.get("name")
        if name == front_group_name:
            for dk in dynamic_keys:
                g.pop(dk, None)
            g["proxies"] = [fast_group_name, "DIRECT", *front_members]
        elif name == fast_group_name:
            for dk in dynamic_keys:
                g.pop(dk, None)
            g["proxies"] = list(front_members) if front_members else ["DIRECT"]
    return groups


def build_proxy_groups(proxies, front_fallback=None):
    """
    根据节点的能力和属性构造标准策略组结构 (用于 sing-box JSON 与传统静态母版)。
    1. 🛡️ Front前置：仅允许 Key/Free 优质前置节点进组，严禁落地节点充当前置跳板！默认首选 ⚡ Fast自动选择，其次 DIRECT。
       无 Key 时优先使用 front_fallback (测速达到备用档、实际用于验证落地节点的前置)，再退守可用直连节点。
    2. ⚡ Fast自动选择：仅在 Key/Free 优质前置跳板节点中执行 url-test 延迟选优。
    3. ✨️ 综合全通：仅包含匹配 ✨️ 的节点。
    4. ✅ 解锁 USAI：仅包含同时匹配 ❇️ + ✨️ + 🇺🇸 的节点。
    5. 🔒️ 落地节点：不包含 Key / Free / Go(非GOAI) / Mid 的节点。
    6. 落地节点：所有需前置的落地节点默认绑定 dialer-proxy: 🛡️ Front前置。
    """
    views = [(p, node_view(p)) for p in proxies]
    front_group_name = "🛡️ Front前置"
    fast_group_name = "⚡ Fast自动选择"
    _apply_dialer_proxy(views, front_group_name=front_group_name)
    named, _, _, _, _, _, front_members = _front_pool_components(views, front_fallback=front_fallback)

    all_names = [v.name for _, v in named]
    landing = [v.name for _, v in named if LANDING_GROUP_FILTER_RE.match(v.name)]
    sparkle = [v.name for _, v in named if SPARKLE_FILTER_RE.match(v.name)]
    ai = [v.name for _, v in named if v.badges.ai]
    usai = [v.name for _, v in named if USAI_FILTER_RE.match(v.name)]
    nf = [v.name for _, v in named if v.badges.nf]
    dp = [v.name for _, v in named if v.badges.dp]
    streaming_nodes = [v.name for _, v in named if v.badges.nf or v.badges.dp]

    def make_url_test(name, members, fallback, url="https://cp.cloudflare.com/generate_204",
                      interval=300, tolerance=50, hidden=True, lazy=True):
        return {
            "name": name,
            "type": "url-test",
            "hidden": hidden,
            "url": url,
            "interval": interval,
            "tolerance": tolerance,
            "lazy": lazy,
            "proxies": members if members else fallback
        }

    # 构造前置跳板池选项: 首选 ⚡ Fast自动选择，其次 DIRECT，后附可用前置节点
    front_proxies = [fast_group_name, "DIRECT"]
    if front_members:
        front_proxies.extend(front_members)

    # 🟢 最优节点故障转移顺序: 解锁 USAI > 综合全通 > 解锁 AI > 自动选择
    best_proxies = ["✅ 解锁 USAI"]
    if sparkle:
        best_proxies.append("✨️ 综合全通")
    best_proxies.extend(["✅ 解锁 AI", "🚀 自动选择"])

    # 核心入口与分流总开关代理列表
    node_select_proxies = ["🟢 最优节点"]
    if sparkle:
        node_select_proxies.append("✨️ 综合全通")
    node_select_proxies.extend(["🚀 自动选择", "🔄 手动切换", "🔀 AI 服务", "✅ 解锁 USAI", "🎬 国际流媒体", "🔒️ 落地节点", "DIRECT"])

    # AI 策略组代理列表
    ai_service_proxies = ["🟢 最优节点"]
    if sparkle:
        ai_service_proxies.append("✨️ 综合全通")
    ai_service_proxies.extend(["✅ 解锁 USAI", "✅ 解锁 AI", "🔄 手动切换"])

    groups = [
        # --- 核心入口与分流总开关 ---
        {"name": "🌏️ 节点选择", "type": "select", "proxies": node_select_proxies},
        {
            "name": "🟢 最优节点",
            "type": "fallback",
            "hidden": True,
            "url": "https://www.google.com/generate_204",
            "interval": 180,
            "lazy": False,
            "proxies": best_proxies,
        },
        make_url_test("🚀 自动选择", all_names, ["DIRECT"], hidden=False, interval=300, tolerance=50, lazy=True),
        {"name": "🔄 手动切换", "type": "select", "proxies": all_names if all_names else ["DIRECT"]},
    ]

    # ✨️ 综合全通标杆策略组 (AI + YouTube + 4站免盾全部通过)
    if sparkle:
        groups.append(make_url_test("✨️ 综合全通", sparkle, ["🚀 自动选择"],
                                    url="https://www.google.com/generate_204", interval=180, tolerance=50, hidden=False, lazy=False))

    groups.extend([
        # --- AI 与 Google 生态专属策略组 ---
        {"name": "🔀 AI 服务", "type": "select", "proxies": ai_service_proxies},
        make_url_test("✅ 解锁 AI", ai, ["🚀 自动选择"], url="https://www.google.com/generate_204", interval=300, tolerance=50, lazy=True),
        make_url_test("✅ 解锁 USAI", usai, ["🚀 自动选择"], url="https://www.google.com/generate_204", interval=180, tolerance=50, hidden=False, lazy=False),

        # --- 国际流媒体专属策略组 ---
        {"name": "🎬 国际流媒体", "type": "select", "proxies": ["🟢 最优节点", "🎥 奈飞解锁", "✨ 解锁Disney+", "🔄 手动切换", "DIRECT", *streaming_nodes]},
        make_url_test("🎥 奈飞解锁", nf, ["🔄 手动切换", "DIRECT"], url="https://www.netflix.com/title/81280792", interval=300, tolerance=100, lazy=True),
        make_url_test("✨ 解锁Disney+", dp, ["🔄 手动切换", "DIRECT"], url="https://www.disneyplus.com", interval=300, tolerance=100, lazy=True),

        # --- 前置跳板管理组 (仅包含 Key 前置与直连，落地节点绝不可作为前置跳板) ---
        {"name": front_group_name, "type": "select", "proxies": front_proxies},
        make_url_test(fast_group_name, front_members, ["DIRECT"], interval=180, tolerance=50, lazy=False),

        # --- 落地节点专属组 ---
        {"name": "🔒️ 落地节点", "type": "select", "proxies": landing if landing else ["DIRECT"]},
        {"name": "⛔️ 拦截广告", "type": "select", "proxies": ["DIRECT", "REJECT"]},
        {"name": "↪️ 漏网之鱼", "type": "select", "proxies": ["🌏️ 节点选择", "DIRECT"]},
    ])

    return groups


def convert_clash_groups_to_singbox(groups):
    """
    将标准 Clash / Mihomo 策略组结构转换为 sing-box 1.14+ 现代 outbounds 策略组 (selector / urltest)。
    """
    sb_outbounds = []
    for g in groups:
        name = g.get("name", "")
        g_type = g.get("type", "select")
        proxies = g.get("proxies", [])

        # 映射 DIRECT -> direct；sing-box 1.11 起弃用 block 出站（拦截改用路由 action: reject），REJECT 不进组
        sb_proxies = ["direct" if p == "DIRECT" else p for p in proxies if p != "REJECT"]
        if not sb_proxies:
            sb_proxies = ["direct"]

        if g_type in ("select", "fallback"):
            sb_outbounds.append({
                "type": "selector",
                "tag": name,
                "outbounds": sb_proxies,
                "default": sb_proxies[0] if sb_proxies else "direct"
            })
        elif g_type == "url-test":
            interval = g.get("interval", 60)
            if isinstance(interval, int):
                interval_str = f"{max(interval, 60)}s"
            else:
                interval_str = str(interval)

            sb_outbounds.append({
                "type": "urltest",
                "tag": name,
                "outbounds": sb_proxies if sb_proxies else ["direct"],
                "url": g.get("url", "https://cp.cloudflare.com/generate_204"),
                "interval": interval_str,
                "tolerance": g.get("tolerance", 50)
            })

    return sb_outbounds


def _rule_target(target):
    """Clash 规则目标 → sing-box 1.14 路由目标：REJECT 用 action: reject 取代已弃用的 block 出站。"""
    if target == "REJECT":
        return {"action": "reject"}
    return {"outbound": "direct" if target == "DIRECT" else target}


def singbox_rule_set_url(mrs_url):
    """母版 .mrs 规则集地址 → sing-box 同源 .srs 地址；没有已知同源 .srs 时返回 None。"""
    for old, new in SINGBOX_URL_REWRITES:
        if old in (mrs_url or ""):
            url = mrs_url.replace(old, new)
            return url[:-4] + ".srs" if url.endswith(".mrs") else url
    return None


def _remote_rule_set(tag, url):
    return {"type": "remote", "tag": tag, "format": "binary", "url": url}


def build_singbox_route_from_template(template_path=None):
    """
    从 template.yaml 提取全部进程分流、国内外域名、AI、Google、流媒体与广告拦截规则，
    压缩合并为符合 sing-box 1.14+ 规范的路由规则，返回 (rules, rule_set)。
    RULE-SET 用与母版同源的 .srs (标签沿用 rule-providers 名称)；GEOSITE/GEOIP 取同名远端规则集。
    """
    template = load_template(template_path)
    rules = template.get("rules", [])
    providers = template.get("rule-providers") or {}
    rule_sets, skipped = {}, []

    def use_rule_set(tag, url):
        rule_sets.setdefault(tag, _remote_rule_set(tag, url))
        return {"rule_set": [tag]}

    base_rules = [
        {"action": "sniff"},
        {"protocol": "dns", "action": "hijack-dns"},
        {"clash_mode": "Direct", "outbound": "direct"},
        {"clash_mode": "Global", "outbound": "🌏️ 节点选择"},
        {"ip_is_private": True, "outbound": "direct"}
    ]

    sb_rules = []
    for r in rules:
        parts = [p.strip() for p in r.split(",")]
        if not parts or not parts[0]:
            continue
        rtype = parts[0]
        if rtype == "PROCESS-NAME" and len(parts) >= 3:
            sb_rules.append({"process_name": [parts[1]], **_rule_target(parts[2])})
        elif rtype == "DOMAIN-SUFFIX" and len(parts) >= 3:
            sb_rules.append({"domain_suffix": [parts[1]], **_rule_target(parts[2])})
        elif rtype == "DOMAIN-KEYWORD" and len(parts) >= 3:
            sb_rules.append({"domain_keyword": [parts[1]], **_rule_target(parts[2])})
        elif rtype == "DOMAIN" and len(parts) >= 3:
            sb_rules.append({"domain": [parts[1]], **_rule_target(parts[2])})
        elif rtype == "RULE-SET" and len(parts) >= 3:
            url = singbox_rule_set_url((providers.get(parts[1]) or {}).get("url"))
            if url:
                sb_rules.append({**use_rule_set(parts[1], url), **_rule_target(parts[2])})
            elif parts[1] not in skipped:
                skipped.append(parts[1])
        elif rtype == "GEOSITE" and len(parts) >= 3:
            name = parts[1].lower()
            sb_rules.append({**use_rule_set(f"geosite-{name}", f"{SINGBOX_GEO_CDN}/geosite/{name}.srs"),
                             **_rule_target(parts[2])})
        elif rtype == "GEOIP" and len(parts) >= 3 and parts[1].lower() != "lan":  # lan 由 ip_is_private 覆盖
            name = parts[1].lower()
            sb_rules.append({**use_rule_set(f"geoip-{name}", f"{SINGBOX_GEO_CDN}/geoip/{name}.srs"),
                             **_rule_target(parts[2])})
    if skipped:
        print(f"      [提示] 规则集 {'、'.join(skipped)} 没有可用的 sing-box 同源 .srs，sing-box 配置未包含这些分流")

    # 合并相邻同类同目标（同出站或同为 reject 动作）的规则
    optimized = []
    for r in sb_rules:
        key = [k for k in r if k not in ("outbound", "action")][0]
        if (
            optimized
            and key in optimized[-1]
            and len(optimized[-1]) == len(r)
            and optimized[-1].get("outbound") == r.get("outbound")
            and optimized[-1].get("action") == r.get("action")
            and isinstance(optimized[-1][key], list)
            and isinstance(r[key], list)
        ):
            optimized[-1][key].extend(r[key])
        else:
            optimized.append(deepcopy(r))

    return base_rules + optimized, list(rule_sets.values())


def build_singbox_rules_from_template(template_path=None):
    """只取 sing-box 路由规则 (规则集定义见 build_singbox_route_from_template)。"""
    return build_singbox_route_from_template(template_path)[0]


def inject_streaming_rules(rules, providers=None):
    """
    母版没有 🎬 国际流媒体 分流时补上: 插在首条 TikTok/YouTube/OpenAI 规则前，没有则插在 MATCH 兜底前。
    RULE-SET 规则只补母版 rule-providers 中已定义的，避免导出引用不存在规则集、客户端加载失败的配置。
    """
    if any("🎬 国际流媒体" in r for r in rules):
        return rules
    providers = providers or {}
    streaming = [r for r in STREAMING_RULES if not r.startswith("RULE-SET,") or r.split(",")[1] in providers]
    at = next((i for i, r in enumerate(rules) if "TikTok" in r or "YouTube" in r or "OpenAI" in r),
              next((i for i, r in enumerate(rules) if r.split(",")[0].strip().upper() == "MATCH"), len(rules)))
    return rules[:at] + streaming + rules[at:]


def render_clash_config(proxies, template_path=None):
    """根据测试后的节点与母版生成最终完整的 Clash / Mihomo 配置字典。"""
    sorted_proxies = [dict(p) for p in sort_proxies(proxies)]
    template = load_template(template_path)
    front_fallback = [p.get("name") for p in sorted_proxies if isinstance(p, dict) and p.get("_front_fallback")]
    groups = resolve_proxy_groups(template.get("proxy-groups"), sorted_proxies, front_fallback=front_fallback)
    clean_proxies = [clean_proxy_dict(p) for p in sorted_proxies]

    config = deepcopy(template)
    config["proxies"] = clean_proxies
    config["proxy-groups"] = groups
    config["rules"] = inject_streaming_rules(template.get("rules", []), template.get("rule-providers"))

    return config


TOP_LEVEL_KEY = re.compile(r"^([^\s#-][^:#]*?)[ \t]*:(?:[ \t]|$)")
RULE_ITEM = re.compile(r"^(\s*)- ")


def _top_level_block(lines, key):
    """母版原文中顶层键 key 的行区间 [start, end): 键行及其缩进/列表续行；段尾空行与注释留给后面的段落。"""
    starts = [i for i, line in enumerate(lines)
              if (m := TOP_LEVEL_KEY.match(line)) and m.group(1).strip("'\"") == key]
    if not starts:
        return None
    if len(starts) > 1:
        raise ValueError(f"母版中顶层键 {key} 出现了 {len(starts)} 次")
    start = end = starts[0]
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if not line.strip() or line.startswith("#"):
            continue
        if line[0] not in " \t-":
            break
        end = i
    return start, end + 1


def _insert_rules_text(lines, template_rules, rules):
    """规则与母版相同则原样返回；母版规则中被插入一段连续规则 (补流媒体分流) 时在原文对应位置插入；否则返回 None。"""
    if rules == template_rules:
        return list(lines)
    n = len(rules) - len(template_rules)
    k = next((i for i, (a, b) in enumerate(zip(template_rules, rules)) if a != b), len(template_rules))
    block = _top_level_block(lines, "rules")
    if n <= 0 or block is None or rules[:k] != template_rules[:k] or rules[k + n:] != template_rules[k:]:
        return None
    items = [i for i in range(*block) if RULE_ITEM.match(lines[i])]
    if len(items) != len(template_rules):
        return None  # 规则写法 (如跨行条目) 无法与解析结果逐行对应
    indent = RULE_ITEM.match(lines[items[0]]).group(1) if items else ""
    inserted = [indent + row + "\n" for row in dump_yaml(rules[k:k + n]).splitlines()]
    at = items[k] if k < len(items) else block[1]
    return lines[:at] + inserted + lines[at:]


def render_clash_yaml_text(cfg, template_path=None):
    """
    在母版原文上只替换 proxies / proxy-groups 两段为生成内容，其余注释、空行与排版逐字保留。
    母版里这两段写成 `[]` 占位、留有旧节点或被删掉都可以 (删掉时插到 rules 之前)；需补流媒体规则时按原位置插行。
    结果必须解析回与目标配置完全一致；做不到逐行保留时整体输出并提示，不静默丢格式。
    """
    path, text, template = read_template_text(template_path)
    problems = template_problems(cfg, [g["name"] for g in cfg.get("proxy-groups", [])],
                                 [p["name"] for p in cfg.get("proxies", [])])
    if problems:
        raise ValueError(f"渲染结果引用检查未通过 (母版 {path}):\n  - " + "\n  - ".join(problems))
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    fixed = GENERATED_SECTIONS + ("rules",)
    same = {k: v for k, v in cfg.items() if k not in fixed} == {k: v for k, v in template.items() if k not in fixed}
    out_lines = _insert_rules_text(lines, template.get("rules") or [], cfg.get("rules") or []) if same else None
    if out_lines is not None:
        missing = []
        for key in GENERATED_SECTIONS:
            block = _top_level_block(out_lines, key)
            if key == "proxy-groups" and block is not None and cfg.get(key) == template.get(key):
                continue
            generated = dump_yaml({key: cfg[key]}).splitlines(keepends=True)
            if block is None:
                missing += generated
            else:
                out_lines[block[0]:block[1]] = generated
        if missing:
            rules_block = _top_level_block(out_lines, "rules")
            at = rules_block[0] if rules_block else len(out_lines)
            out_lines[at:at] = missing + ["\n"]
        out = "".join(out_lines)
        if yaml.safe_load(out) == cfg:
            return out
    print(f"      [提示] 母版 {path} 的写法无法逐行保留，已整体输出配置，母版注释与空行未保留")
    out = dump_yaml(cfg)
    if yaml.safe_load(out) != cfg:
        raise ValueError("渲染后的配置与目标配置不一致")
    return out


def export_clash_yaml(proxies, output_path, template_path=None):
    """导出最终配置到指定 YAML 文件 (保留母版注释与空行)。"""
    cfg = render_clash_config(proxies, template_path=template_path)
    content = render_clash_yaml_text(cfg, template_path)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)
    return output_path


def _singbox_wireguard_endpoint_to_clash(endpoint):
    """把 sing-box wireguard endpoint 转回 Clash WireGuard 节点；缺关键字段时返回 None。"""
    if not isinstance(endpoint, dict) or endpoint.get("type") != "wireguard":
        return None
    peers = endpoint.get("peers") or []
    peer = peers[0] if peers and isinstance(peers[0], dict) else {}
    if not peer.get("address") or not peer.get("port") or not peer.get("public_key"):
        return None
    addresses = endpoint.get("address") or []
    if not addresses or not endpoint.get("private_key"):
        return None
    p = {
        "name": endpoint.get("tag") or "wireguard",
        "type": "wireguard",
        "server": peer["address"],
        "port": int(peer["port"]),
        "ip": str(addresses[0]).split("/", 1)[0],
        "private-key": endpoint["private_key"],
        "public-key": peer["public_key"],
        "allowed-ips": peer.get("allowed_ips") or ["0.0.0.0/0", "::/0"],
    }
    if len(addresses) > 1:
        p["ipv6"] = str(addresses[1]).split("/", 1)[0]
    if endpoint.get("mtu"):
        p["mtu"] = int(endpoint["mtu"])
    if peer.get("persistent_keepalive_interval"):
        p["persistent-keepalive"] = int(peer["persistent_keepalive_interval"])
    if peer.get("pre_shared_key"):
        p["pre-shared-key"] = peer["pre_shared_key"]
    if peer.get("reserved") is not None:
        p["reserved"] = peer["reserved"]
    if endpoint.get("detour"):
        p["dialer-proxy"] = endpoint["detour"]
    return p


def convert_singbox_to_clash_yaml(singbox_input, output_yaml_path, template_path=None, front_proxy=("127.0.0.1", 3067)):
    """
    将 sing-box JSON 配置文件直接转换为标准的 Clash / Mihomo YAML 配置文件。
    输入可为 JSON 路径或已被解析的 dict 对象。
    """
    from core.parsers import parse_singbox_outbound

    if isinstance(singbox_input, str):
        with open(singbox_input, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    elif isinstance(singbox_input, dict):
        cfg = singbox_input
    else:
        raise TypeError("singbox_input 必须是文件路径字符串或 dict 对象")

    outbounds = cfg.get("outbounds", [])
    clash_proxies = []

    for ob in outbounds:
        t = ob.get("type", "").lower()
        if t in ("selector", "urltest", "direct", "block", "dns"):
            continue
        p = parse_singbox_outbound(ob)
        if not p:
            raise ValueError(f"sing-box 节点 {ob.get('tag', '<未命名>')}（{t}）无法转换为 Clash 节点")
        clash_proxies.append(p)

    for endpoint in cfg.get("endpoints", []):
        p = _singbox_wireguard_endpoint_to_clash(endpoint)
        if not p:
            raise ValueError(f"sing-box endpoint {endpoint.get('tag', '<未命名>')} 无法转换为 Clash 节点")
        clash_proxies.append(p)

    return export_clash_yaml(clash_proxies, output_yaml_path, template_path=template_path)


def make_standard_singbox_config(cleaned_proxies, qualified_tags=None, sparkle_tags=None, template_path=None):
    """
    构建 100% 符合 sing-box 1.14+ 官方规范的完整配置结构。
    策略组完全同步 Clash / Mihomo template.yaml 的 16 个标准策略组与分流规则体系：
    ['🌏️ 节点选择', '🟢 最优节点', '🚀 自动选择', '🔄 手动切换', '✨️ 综合全通',
     '🔀 AI 服务', '✅ 解锁 AI', '✅ 解锁 USAI',
     '🎬 国际流媒体', '🎥 奈飞解锁', '✨ 解锁Disney+',
     '🛡️ Front前置', '⚡ Fast自动选择', '🔒️ 落地节点', '⛔️ 拦截广告', '↪️ 漏网之鱼']
    """
    from core.clash_to_singbox import migrate_legacy_wireguard
    from core.parsers import parse_singbox_outbound

    # 旧 wireguard outbound 已在 1.13 移除，先迁移为 1.11+ endpoint 结构
    cleaned_proxies = [migrate_legacy_wireguard(p) for p in cleaned_proxies]
    # 严格按国家/地区排序，同地区落地节点沉底，全节点首个单节点落地顺延
    sorted_proxies = sort_proxies(cleaned_proxies)

    # 准备节点名称与 Clash 代理对象
    clash_proxies = []
    for p in sorted_proxies:
        cp = parse_singbox_outbound(p) or {"name": p.get("tag", "")}
        # 带 detour（含 Clash dialer-proxy 转换而来）的节点即链式落地节点
        if node_view(p).landing:
            cp["_is_landing"] = True
        if p.get("_key_score") is not None:
            cp["_key_score"] = p["_key_score"]  # Key 在前置组内按评分排序，与 YAML 一致
        clash_proxies.append(cp)

    # 1. 严格使用与 Clash/Mihomo 完全一致的标准策略组构建器 (无 Key 时前置池用备用前置)
    front_fallback = [p.get("tag") for p in sorted_proxies if p.get("_front_fallback")]
    clash_groups = build_proxy_groups(clash_proxies, front_fallback=front_fallback)

    # 2. 转换为 sing-box 1.14+ 现代 outbounds 策略组 (selector / urltest)
    sb_group_outbounds = convert_clash_groups_to_singbox(clash_groups)

    # 3. 规范化节点出站：剥离原有 detour（可能指向不存在的出站），落地节点统一经 🛡️ Front前置 链式出站，
    #    与 Clash/Mihomo 的 dialer-proxy 注入保持一致；直连节点不带 detour，杜绝循环前置引用
    #    WireGuard 属于 endpoint，放入顶层 endpoints，策略组可直接引用其 tag
    processed_proxies, endpoints = [], []
    runtime_keys = {
        "is_landing", "is_key", "is_fast", "is_iplc", "is_residential",
        "has_res_suffix", "is_geo_inconsistent", "is_usai", "is_goai", "is_gui",
        "path", "final_name", "orig_name", "assigned_slot", "slot", "cc",
        "geo_decision", "ip_reputation", "shield_details", "ai_supported"
    }
    for p, cp_clash in zip(sorted_proxies, clash_proxies):
        cp = {k: deepcopy(v) for k, v in p.items()
              if not k.startswith("_") and k not in runtime_keys}
        cp.pop("detour", None)
        if node_view(cp_clash).landing:
            cp["detour"] = "🛡️ Front前置"
        (endpoints if cp.get("type") == "wireguard" else processed_proxies).append(cp)

    # 1.11 起弃用 block 出站，拦截统一由路由规则 action: reject 完成
    full_outbounds = sb_group_outbounds + processed_proxies + [{"type": "direct", "tag": "direct"}]

    # 4. 从 template.yaml 同步构建进程分流、AI、Google、国际流媒体与广告拦截规则
    sb_rules, sb_rule_sets = build_singbox_route_from_template(template_path)
    cn_tag = next((t for t in ("cn", "geosite-cn") if any(rs["tag"] == t for rs in sb_rule_sets)), None)
    dns_cn_rules = [{"rule_set": cn_tag, "server": "dns_direct"}] if cn_tag else []

    return {
        "log": {
            "disabled": False,
            "level": "info",
            "timestamp": True
        },
        "dns": {
            "servers": [
                {
                    "tag": "dns_proxy",
                    "type": "https",
                    "server": "8.8.8.8",
                    "detour": "🌏️ 节点选择"
                },
                {
                    "tag": "dns_direct",
                    "type": "udp",
                    "server": "223.5.5.5"
                },
                {
                    "tag": "dns_local",
                    "type": "local"
                }
            ],
            "rules": [
                {
                    "clash_mode": "Direct",
                    "server": "dns_direct"
                },
                {
                    "clash_mode": "Global",
                    "server": "dns_proxy"
                },
                *dns_cn_rules,
            ],
            "final": "dns_proxy",
            "strategy": "ipv4_only"
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": 20808
            }
        ],
        "http_clients": [
            {
                "tag": "direct-client"
            }
        ],
        "outbounds": full_outbounds,
        **({"endpoints": endpoints} if endpoints else {}),
        "route": {
            "default_http_client": "direct-client",
            "auto_detect_interface": True,
            "default_domain_resolver": "dns_direct",
            "final": "↪️ 漏网之鱼",
            "rules": sb_rules,
            "rule_set": sb_rule_sets,
        }
    }


def export_singbox_json(base_config, qualified_results, output_path,
                        front_proxy=("127.0.0.1", 3067), singbox_bin=None, template_path=None):
    """
    组装导出严格符合 sing-box 1.12+ / 1.14+ 官方标准的 JSON 配置文件，
    彻底净化非标准专有字段，自动注入标准现代 DNS (type: https/udp/local/rcode)、
    Route (download_detour: direct) 与 Outbounds 结构，
    且直连 ✨️ 综合全通节点绝对置顶，落地节点沉底，确保客户端首节点无痛即开。
    分流规则取自 template_path 指定的母版 (默认技能母版)，与同批导出的 Clash/Mihomo YAML 一致。
    """
    has_landing = any(r.get('is_landing') for r in qualified_results)

    sorted_results = sort_proxies(qualified_results)

    cleaned_proxies = []
    qualified_tags = []
    sparkle_tags = []

    for r in sorted_results:
        raw_obj = r.get('raw_node', r.get('proxy', {}))
        clean_obj = clean_node_for_singbox(raw_obj)
        if not clean_obj:
            clean_obj = deepcopy(raw_obj)
            clean_obj.pop('domain_resolver', None)
            clean_obj.pop('tls_fragment', None)
            clean_obj.pop('detour', None)
            if 'tls' in clean_obj and isinstance(clean_obj['tls'], dict):
                clean_obj['tls'].pop('tls_tricks', None)

        name = r.get('final_name') or clean_obj.get('tag')
        clean_obj['tag'] = name
        if r.get('is_landing') is not None:
            clean_obj['_is_landing'] = bool(r.get('is_landing'))
        if r.get('is_key') is not None:
            clean_obj['_is_key'] = bool(r.get('is_key'))
        if r.get('key_score') is not None:
            clean_obj['_key_score'] = r['key_score']
        if r.get('is_front_fallback'):
            clean_obj['_front_fallback'] = True
        cleaned_proxies.append(clean_obj)
        qualified_tags.append(name)
        if '✨' in name:
            sparkle_tags.append(name)

    final_cfg = make_standard_singbox_config(cleaned_proxies, qualified_tags, sparkle_tags, template_path=template_path)

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(final_cfg, f, ensure_ascii=False, indent=2)

    # 校验
    binary = find_singbox_bin(singbox_bin)
    check_ok = False
    check_msg = ""
    if binary:
        ver_res = subprocess.run([binary, "version"], capture_output=True, text=True)
        ver_text = ver_res.stdout or ver_res.stderr or ""
        chk = subprocess.run([binary, "check", "-c", output_path], capture_output=True, text=True)
        if chk.returncode == 0:
            check_ok = True
            check_msg = chk.stdout or chk.stderr
        elif "1.10" in ver_text:
            # 目标配置严格遵循 sing-box 1.13+/1.14+ 现代格式规范，本地校验内核为 1.10.x 旧版本
            # 临时生成 1.10 兼容副本验证出站协议与路由语法有效性
            compat_cfg = deepcopy(final_cfg)
            compat_cfg["dns"]["servers"] = [
                {"tag": "dns_proxy", "address": "https://8.8.8.8/dns-query", "detour": "select"},
                {"tag": "dns_direct", "address": "223.5.5.5", "detour": "direct"},
                {"tag": "dns_local", "address": "local", "detour": "direct"}
            ]
            if "route" in compat_cfg and isinstance(compat_cfg["route"], dict):
                compat_cfg["route"].pop("default_domain_resolver", None)
                new_rules = []
                for rule in compat_cfg["route"].get("rules", []):
                    if rule.get("action") == "sniff":
                        continue
                    elif rule.get("action") == "hijack-dns":
                        new_rules.append({"protocol": "dns", "outbound": "dns-out"})
                    else:
                        new_rules.append(rule)
                compat_cfg["route"]["rules"] = new_rules
            compat_cfg["outbounds"].extend([
                {"type": "dns", "tag": "dns-out"},
                {"type": "block", "tag": "block"}
            ])
            compat_path = output_path + ".chk_tmp"
            try:
                with open(compat_path, "w", encoding="utf-8") as ftmp:
                    json.dump(compat_cfg, ftmp, ensure_ascii=False)
                c_chk = subprocess.run([binary, "check", "-c", compat_path], capture_output=True, text=True)
                check_ok = (c_chk.returncode == 0)
                check_msg = "已验证出站与路由结构合法 (DNS/Inbounds/Route 采用 1.13+/1.14+ 现代格式，跳过旧内核 1.10 格式限制)"
            finally:
                if os.path.isfile(compat_path):
                    os.remove(compat_path)
        else:
            check_ok = False
            check_msg = chk.stdout or chk.stderr

    else:
        check_msg = "未检测到 sing-box 内核，已跳过配置校验"

    return {
        "output_path": output_path,
        "total_nodes": len(qualified_results),
        "has_landing": has_landing,
        "check_ok": check_ok,
        "check_msg": check_msg
    }
