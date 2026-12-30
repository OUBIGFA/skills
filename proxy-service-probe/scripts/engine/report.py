# -*- coding: utf-8 -*-
"""运行报告、断点检查点与汇总表输出。报告逐节点保留原始证据，便于复核每个徽章的依据。"""
import hashlib
import json
import os
import threading
import time
from dataclasses import asdict

from .egress import is_ip_region_inconsistent
from .regions import FOCUS_FAST_DIRECT_REGIONS, FOCUS_HIGH_QUALITY_REGIONS, flag_emoji

CHECKPOINT_VERSION = 6  # v6：YouTube 升级为结构化 playabilityStatus + 双层预检/实播验证，旧检查点不可复用
CHECKPOINT_INTERVAL = 30.0  # 每次全量重写 (数百节点约 10 MB)；中断最多重测 30 秒内完成的节点


class Checkpoint:
    """
    逐节点断点：已完成全部阶段的节点结果按输入指纹保存，续测时直接复用，未完成的节点从测活重新开始。
    检查点记录所用内核，换内核 (mihomo / sing-box) 续测时不复用另一内核的结论。
    """

    def __init__(self, path, proxies, kernel="mihomo"):
        self.path = path
        self.kernel = kernel
        digest = hashlib.sha256()
        for p in proxies:
            digest.update(json.dumps([p.get("name"), p.get("server"), p.get("port"), p.get("type")],
                                     ensure_ascii=False).encode("utf-8"))
        self.fingerprint = digest.hexdigest()
        self.rows = {}
        self._lock = threading.Lock()
        self._last = 0.0

    def load(self):
        if not self.path or not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            print(f"      [警告] 读取检查点失败: {e}")
            return {}
        if (data.get("version") != CHECKPOINT_VERSION or data.get("fingerprint") != self.fingerprint
                or data.get("kernel", "mihomo") != self.kernel):
            print("      [提示] 检查点与本次输入、内核或版本不一致，忽略并从头测试")
            return {}
        self.rows = {int(k): v for k, v in (data.get("rows") or {}).items()}
        return dict(self.rows)

    def record(self, row, force=False):
        if not self.path:
            return
        with self._lock:
            if row is not None:
                self.rows[row["idx"]] = row
            now = time.monotonic()
            if not force and now - self._last < CHECKPOINT_INTERVAL:
                return
            self._last = now
            payload = {"version": CHECKPOINT_VERSION, "kernel": self.kernel, "fingerprint": self.fingerprint,
                       "rows": {str(k): v for k, v in self.rows.items()}}
            tmp = f"{self.path}.tmp"
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, default=str)
                os.replace(tmp, self.path)
            except (OSError, TypeError, ValueError) as e:
                print(f"      [警告] 写入检查点失败: {e}")


def default_checkpoint_path(args, kernel_label):
    """默认开启断点保护：未显式禁用或指定路径时，按输出目标生成稳定的 _temp 检查点路径。"""
    if getattr(args, "no_checkpoint", False):
        return None
    if getattr(args, "checkpoint", None):
        return args.checkpoint
    target = getattr(args, "output", None) or getattr(args, "merge_into", None) or "default"
    key = os.path.abspath(target) if target != "default" else "default"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    scripts_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(scripts_dir, "_temp", "checkpoints", f"ckpt_{kernel_label}_{digest}.json")


REPORT_KEYS = (
    "orig_name", "final_name", "cc", "google_region", "geo_decision", "egress", "egress_after", "exit_ip", "path",
    "is_landing", "front_node", "speed_front_node", "front_attempts", "liveness", "chain_liveness", "delay",
    "loss_rate", "alive", "service_done", "services_skipped", "speed_final", "ip_info_by_ip", "ip_reputation",
    "is_key", "is_fast", "is_go", "is_mid", "key_score", "speed_mbps", "speed_kbs", "speed_result", "key_reason", "service_seconds",
    "ai_supported", "ai_details", "ai_observations", "ai_summary", "youtube_passed", "youtube_details",
    "shield_passed", "shield_details", "media_details", "media_observations", "ip_info", "direct_recheck",
)


def report_row(r):
    row = {k: r.get(k) for k in REPORT_KEYS}
    row["is_geo_inconsistent"] = bool(is_ip_region_inconsistent(r))
    row["jitter_ms"] = (r.get("liveness") or {}).get("jitter_ms")
    row["handshake_ms"] = (r.get("liveness") or {}).get("handshake_ms")
    row["is_front_fallback"] = r.get("is_front_fallback", False)
    row["speed_note"] = r.get("speed_note") or r.get("speed_skipped")
    row["badges"] = asdict(r["badges"]) if r.get("badges") is not None else None
    for flag in ("alive", "service_done", "speed_final", "is_key", "is_fast", "is_go", "is_mid"):
        row[flag] = bool(row[flag])
    return row


def summarize_focus_targets(results):
    """默认重点地区统计：高质量美国节点 (US) 与高速直连亚太节点 (HK/TW/JP/SG)。"""
    def b(r):
        return r.get("badges")
    us_rows = [r for r in results if (r.get("cc") or "") in FOCUS_HIGH_QUALITY_REGIONS]
    us = {
        "total": len(us_rows),
        "direct": sum(1 for r in us_rows if not r.get("is_landing")),
        "landing": sum(1 for r in us_rows if r.get("is_landing")),
        "sparkle": sum(1 for r in us_rows if b(r) and b(r).sparkle),
        "residential": sum(1 for r in us_rows if b(r) and b(r).residential),
        "isp": sum(1 for r in us_rows if b(r) and b(r).isp),
        "high_quality": sum(1 for r in us_rows if b(r) and b(r).high_quality),
        "ai_all": sum(1 for r in us_rows if b(r) and b(r).ai),
        "usai": sum(1 for r in us_rows if b(r) and b(r).usai),
        "key_or_free": sum(1 for r in us_rows if r.get("is_key")),
        "fast": sum(1 for r in us_rows if r.get("is_fast")),
        "top_nodes": [r.get("final_name") for r in us_rows[:5] if r.get("final_name")],
    }
    apac = {}
    for cc in sorted(FOCUS_FAST_DIRECT_REGIONS, key=("HK", "TW", "JP", "SG").index):
        rows = [r for r in results if (r.get("cc") or "") == cc]
        direct = [r for r in rows if not r.get("is_landing")]
        speeds = [float(r["speed_mbps"]) for r in direct if r.get("speed_mbps") is not None]
        delays = [float(r["delay"]) for r in direct if r.get("delay") is not None]
        apac[cc] = {
            "total": len(rows), "direct": len(direct), "landing": len(rows) - len(direct),
            "key": sum(1 for r in direct if r.get("is_key")), "fast": sum(1 for r in direct if r.get("is_fast")),
            "sparkle": sum(1 for r in direct if b(r) and b(r).sparkle),
            "best_direct_mbps": round(max(speeds), 1) if speeds else None,
            "min_direct_delay_ms": round(min(delays)) if delays else None,
        }
    return {"policy": {"us_high_quality": sorted(FOCUS_HIGH_QUALITY_REGIONS), "apac_fast_direct": ["HK", "TW", "JP", "SG"]},
            "us": us, "apac_direct": apac}


def print_focus_summary(summary):
    us = summary["us"]
    print("[重点地区] 默认关注: 高质量美国 (US) + 高速直连 (HK/TW/JP/SG)")
    print(f"      🇺🇸 高质量美国 (US): 共 {us['total']} 个 (直连 {us['direct']} / 落地 {us['landing']} | "
          f"✨️:{us['sparkle']} 🏠:{us['residential']} _ISP:{us['isp']} ♥️:{us['high_quality']} ❇️:{us['ai_all']} "
          f"_USAI:{us['usai']} Free/Key:{us['key_or_free']} Fast:{us['fast']})")
    parts = []
    for cc, st in summary["apac_direct"].items():
        spd = f"最高{st['best_direct_mbps']}Mbps" if st["best_direct_mbps"] is not None else "未测速"
        dly = f"最低{st['min_direct_delay_ms']}ms" if st["min_direct_delay_ms"] is not None else "-"
        parts.append(f"{cc}:直连{st['direct']}(Key{st['key']}/Fast{st['fast']},{spd},{dly})")
    print("      🌏 高速直连亚太: " + " | ".join(parts))


def print_summary_table(results, speed_tested=False):
    print("\n" + "=" * 130)
    print(f"{'序号':<4} | {'最终命名':<32} | {'出口IP':<15} | {'延迟':<6} | {'丢包':<5} | {'信誉':<5} | {'AI':<4} | "
          f"{'免盾':<4} | {'YT':<4} | {'流媒体':<6} | {'稳态带宽' if speed_tested else '带宽':<12} | 角色")
    print("-" * 130)
    for idx, r in enumerate(results, 1):
        name = r.get("final_name", r["proxy"].get("name", "unk"))
        name = name[:28] + ".." if len(name) > 30 else name
        delay = f"{r['delay']:.0f}ms" if r.get("delay") else "-"
        loss = r.get("loss_rate")
        rep = r.get("ip_reputation") or {}
        badges = r.get("badges")
        media = "+".join(x for x, ok in (("NF", badges and badges.nf), ("D+", badges and badges.dp)) if ok) or "-"
        if speed_tested and r.get("speed_result"):
            speed = f"{r.get('speed_mbps') or 0.0:.1f} Mbps"
        else:
            speed = f"{r.get('speed_kbs')} KB/s" if r.get("speed_kbs") else "-"
        role = ("Key跳板" if r.get("is_key") else "备用前置" if r.get("is_front_fallback") else
                "Fast" if r.get("is_fast") else "Go" if r.get("is_go") else "Mid" if r.get("is_mid") else "落地" if r.get("is_landing") else "直连")
        print(f"{idx:<4} | {name:<32} | {r.get('exit_ip') or '未知':<15} | {delay:<6} | "
              f"{(f'{loss:.0f}%' if loss is not None else '-'):<5} | {str(rep.get('score', '-')):<5} | "
              f"{'✓' if badges and badges.ai else '✗':<4} | {'✓' if r.get('shield_passed') else '✗':<4} | "
              f"{'✓' if r.get('youtube_passed') else '✗':<4} | {media:<6} | {speed:<12} | {role}")
    print("=" * 130 + "\n")


def write_report(path, run, profile, results, eliminated, total, start_time):
    args = run.args
    data = {
        "timestamp": time.time(),
        "kernel": run.kernel.label,
        "test_dimensions": {"ip": True, **run.dims, "speed": args.speed_test},
        "pipeline": {"alive_workers": args.alive_workers, "service_workers": args.workers,
                     "speed_workers": args.speed_concurrency if args.speed_test else 0,
                     "landing_speed_workers": run.landing_speed_workers if args.speed_test else 0,
                     "max_chain_fronts": run.max_chain_fronts, "chain_enabled": run.chain_enabled},
        "speed_test_enabled": args.speed_test,
        "speed_profile": {"profile": run.profile_name, "vantage": profile["vantage"], "targets": run.speed_targets,
                          "concurrency": args.speed_concurrency, **run.speed_opts,
                          "landing_rate_limit_mbps": run.landing_speed_opts["rate_limit_mbps"]} if args.speed_test else None,
        "timeline_seconds": {**run.timeline, "total": round(time.time() - start_time, 1)},
        "total_candidates": total,
        "qualified_count": len(results),
        "eliminated_count": len(eliminated),
        "key_count": sum(1 for r in results if r.get("is_key")),
        "focus_summary": summarize_focus_targets(results),
        "landing_speed_fronts": [
            {"kind": f["kind"], "orig_name": f["name"], "final_name": run.rows[f["idx"]].get("final_name"),
             "is_key": bool(run.rows[f["idx"]].get("is_key")), "speed_result": run.rows[f["idx"]].get("speed_result")}
            for f in run.landing_speed_fronts],
        "results": [report_row(r) for r in results],
        "eliminated": [{**report_row(e), "name": e["proxy"].get("name"), "reason": e.get("eliminated_reason")}
                       for e in eliminated],
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    print(f"      已保存详细测试报告: {path}")


def flag_of(row):
    return flag_emoji(row.get("cc"))
