# -*- coding: utf-8 -*-
"""
规范命名：结构化徽章 (Badges) 与节点名之间的双向转换，以及编号分配与排序。

命名结构 (references/naming-and-sorting.md):
  [国旗] [✨️] [🏠 / ♥️] [❇️] [Key / Free / Fast / Go / Mid] [国家][_城市]_[编号][_IPLC 或 _ISP][落地][流媒体][来源][污染标记]

设计取舍:
- 徽章只由判定层 (engine.verdict) 决定；命名、渲染、合流、重排都从 Badges 读取，不再各自用正则推断。
- 只有名字的节点 (合流底库、转换输入) 通过 parse_name 还原成 Badges，再走同一条格式化路径，
  因此 format_name(parse_name(x)) == x 对所有规范名成立。
- 落地属性在名字里只体现为 _Lnd；_USAI / _GOAI 落地需由运行时字段 (_is_landing) 补充。
"""
import re
from dataclasses import dataclass, replace
from typing import Any, Optional

from .regions import country_name_zh, flag_emoji, flag_to_cc, normalize_country_code, region_sort_key

SPARKLE, HOME, HEART, AI = "\u2728\ufe0f", "\U0001F3E0", "\u2665\ufe0f", "\u2747\ufe0f"
WARP_TAG = "[⚡WARP]"

_FLAG_RE = re.compile(r"^([\U0001F1E6-\U0001F1FF]{2}|\U0001F3F3\ufe0f?)\s*")
# 前缀徽章允许任意顺序与缺失的变体选择符 (FE0F)，格式化时统一为规范顺序
_PREFIX_RE = re.compile(r"^(?:\u2728\ufe0f?|\U0001F3E0|\u2665\ufe0f?|\u2747\ufe0f?|Key|Free|Fast|Go|Mid)+")
_CITY_SLOT_RE = re.compile(r"^(?:_([^_\d\s\[]+))?_(\d+)(?!\d)")
_SUFFIX_TOKEN_RE = re.compile(r"\[⚡WARP\]|_⚠️([A-Z]{2})|_([^_\[]+)")


@dataclass
class Badges:
    cc: str
    slot: Optional[int] = None
    city: str = ""
    sparkle: bool = False
    residential: bool = False
    high_quality: bool = False
    ai: bool = False
    key: bool = False
    fast: bool = False
    go: bool = False
    mid: bool = False
    iplc: bool = False
    isp: bool = False
    landing: bool = False
    usai: bool = False
    goai: bool = False
    nf: bool = False
    dp: bool = False
    yt: bool = False
    chromego: bool = False
    warp: bool = False
    poison: Optional[str] = None  # 送中/受限地区污染的国家码，如 "CN"


def normalize(b: Badges) -> Badges:
    """应用互斥与剥离规则，返回新对象 (不修改入参)。"""
    b = replace(b)
    if b.poison:
        # 送中/受限地区污染：服务能力与纯净度徽章全部不可信
        b.ai = b.sparkle = b.usai = b.goai = b.high_quality = b.residential = b.isp = b.yt = False
    if b.warp:
        # WARP 套壳：出口不是节点自身网络，剥纯净度相关徽章，AI 解锁仍真实可用故保留
        b.sparkle = b.high_quality = b.residential = b.isp = False
    if b.residential:
        b.high_quality = False
    if b.key and (b.residential or b.landing or b.warp):
        b.key = False
    # 速度档前缀互斥：Key/Free > Fast (仅落地) > Go (直连达标但协议不能作前置) > Mid (其余直连)；落地没有 Go/Mid
    if b.landing:
        b.go = b.mid = False
    if b.key:
        b.fast = b.go = b.mid = False
    elif b.fast:
        b.go = b.mid = False
    elif b.go:
        b.mid = False
    if b.iplc:
        b.isp = False
    if b.sparkle:
        b.yt = False
    b.usai = bool(b.usai and b.ai and b.cc == "US")
    b.goai = bool(b.goai and b.ai and b.cc != "US")
    return b


def format_name(b: Badges) -> str:
    prefix = SPARKLE if b.sparkle else ""
    prefix += HOME if b.residential else HEART if b.high_quality else ""
    prefix += AI if b.ai else ""
    if b.key:
        prefix += "Free" if (b.cc == "US" and b.usai) else "Key"
    elif b.fast:
        prefix += "Fast"
    elif b.go:
        prefix += "Go"
    elif b.mid:
        prefix += "Mid"
    city = f"_{b.city}" if b.city else ""
    line = "_IPLC" if b.iplc else "_ISP" if b.isp else ""
    lnd = "_USAI" if b.usai else "_GOAI" if b.goai else "_Lnd" if b.landing else ""
    media = ("_NF" if b.nf else "") + ("_D+" if b.dp else "") + ("_YT" if b.yt else "")
    source = "_ChromeGo" if b.chromego else ""
    poison = f"_⚠️{b.poison}" if b.poison else ""
    warp = WARP_TAG if b.warp else ""
    return f"{flag_emoji(b.cc)} {prefix}{country_name_zh(b.cc)}{city}_{b.slot}{line}{lnd}{media}{source}{poison}{warp}"


def parse_name(name: str) -> Optional[Badges]:
    """解析规范名 (国旗与国家中文名一致且编号 >= 1)；非规范名返回 None。未知后缀词忽略。"""
    if not isinstance(name, str):
        return None
    text = name.strip()
    m = _FLAG_RE.match(text)
    if not m:
        return None
    cc = flag_to_cc(m.group(1))
    if cc != "UNK" and not normalize_country_code(cc):
        return None
    rest = text[m.end():]
    pm = _PREFIX_RE.match(rest)
    prefix = pm.group(0) if pm else ""
    rest = rest[len(prefix):]
    cname = country_name_zh(cc)
    if not rest.startswith(cname):
        return None
    sm = _CITY_SLOT_RE.match(rest[len(cname):])
    if not sm or int(sm.group(2)) <= 0:
        return None
    b = Badges(cc=cc, slot=int(sm.group(2)), city=sm.group(1) or "")
    b.sparkle = "\u2728" in prefix
    b.residential = HOME in prefix
    b.high_quality = "\u2665" in prefix
    b.ai = "\u2747" in prefix
    b.key = "Key" in prefix or ("Free" in prefix and cc == "US")
    b.fast = "Fast" in prefix
    b.go = "Go" in prefix
    b.mid = "Mid" in prefix
    for tm in _SUFFIX_TOKEN_RE.finditer(rest[len(cname) + sm.end():]):
        token = tm.group(0)
        if token == WARP_TAG:
            b.warp = True
        elif tm.group(1):
            b.poison = tm.group(1)
        else:
            word = tm.group(2)
            if word == "IPLC":
                b.iplc = True
            elif word == "ISP":
                b.isp = True
            elif word == "USAI":
                b.usai = True
            elif word in ("GOAI", "GUI"):
                b.goai = True
            elif word.lower() == "lnd":
                b.landing = True
            elif word == "NF":
                b.nf = True
            elif word == "D+":
                b.dp = True
            elif word == "YT":
                b.yt = True
            elif word == "ChromeGo":
                b.chromego = True
    return b


class SlotAllocator:
    """跳过已认领编号，从 1 起分配最小空号。"""

    def __init__(self, claimed=()):
        self.claimed = set(claimed)
        self.next_new = 1

    def next_slot(self) -> int:
        while self.next_new in self.claimed:
            self.next_new += 1
        self.claimed.add(self.next_new)
        return self.next_new


@dataclass
class NamedItem:
    """参与编号与排序的一个节点。payload 为调用方对象 (行或节点字典)，本模块不读取。"""
    badges: Badges
    payload: Any = None
    prior_slot: Optional[int] = None  # 原规范名中的编号，且属地未变时才填
    inconsistent: bool = False        # 属地认定存在分歧
    orig_index: int = 0
    reputation: Optional[float] = None  # 已观测的综合信誉分，未观测为 None


def _sinks(b: Badges) -> bool:
    # 只有普通机房链式落地沉底；家宽 (🏠 / _ISP) 即使是落地也留在主排序池
    return b.landing and not (b.residential or b.isp)


def _resort_key(it: NamedItem):
    b = it.badges
    home_line = b.residential or b.isp
    head = (int(it.inconsistent), int(not b.sparkle), int(not b.residential), int(not b.ai), int(not b.key),
            int(not b.fast), int(not b.go), int(not b.mid), int(not (b.iplc or home_line)), int(not b.iplc))
    if home_line:
        # 家宽节点内部保持原顺序，不被测速、流媒体或信誉打乱
        return head + (it.orig_index, 0, 0, 0, 0, 0, 0, it.orig_index, "")
    has_score = it.reputation is not None
    return head + (0, int(not b.nf), int(not b.dp), int(bool(b.poison or b.warp)), int(not b.high_quality),
                   int(not has_score), -(it.reputation or 0.0), it.orig_index, format_name(b))


def _ordered(items, resort):
    buckets = {}
    for it in items:
        buckets.setdefault(it.badges.cc, []).append(it)
    countries = sorted(buckets, key=region_sort_key)
    if len(countries) >= 2:
        first = buckets[countries[0]]
        # 首个节点必须可直连：首个地区只有 1 个落地节点时与下一地区互换 (不越过中国与未知)
        if len(first) == 1 and first[0].badges.landing and countries[1] not in ("CN", "UNK"):
            countries[0], countries[1] = countries[1], countries[0]
    key = _resort_key if resort else (lambda it: (it.badges.slot or 9999, int(it.inconsistent), format_name(it.badges)))
    out = []
    for cc in countries:
        group = buckets[cc]
        out.append([*sorted((it for it in group if not _sinks(it.badges)), key=key),
                    *sorted((it for it in group if _sinks(it.badges)), key=key)])
    return out


def arrange(items, resort=False):
    """
    分配编号并返回最终顺序 (同时写入每个 item.badges.slot)。
    - 默认：同一国家内先按出现顺序认领原编号 (每个编号只认领一次)，其余节点按“属地一致优先、出现顺序”补最小空号；
      再按地区位阶、主池在前沉底池在后、编号升序排列。
    - resort：按能力标签与信誉定好位置后，每个国家从 1 连续编号。
    """
    if resort:
        groups = _ordered(items, resort=True)
        for group in groups:
            for slot, it in enumerate(group, start=1):
                it.badges.slot = slot
        return [it for group in groups for it in group]
    claimed = {}
    pending = []
    for it in items:
        taken = claimed.setdefault(it.badges.cc, set())
        if it.prior_slot and it.prior_slot not in taken:
            taken.add(it.prior_slot)
            it.badges.slot = it.prior_slot
        else:
            pending.append(it)
    allocators = {cc: SlotAllocator(slots) for cc, slots in claimed.items()}
    for it in sorted(pending, key=lambda it: (int(it.inconsistent), it.orig_index)):
        it.badges.slot = allocators[it.badges.cc].next_slot()
    return [it for group in _ordered(items, resort=False) for it in group]


def order(items, resort=False):
    """只排序、不改编号：地区位阶 → 主池在前沉底池在后 → 默认按编号 / resort 按能力与信誉。"""
    return [it for group in _ordered(items, resort) for it in group]
