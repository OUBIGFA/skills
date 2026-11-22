# 检测流水线全量重写实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用新的 `scripts/engine` 包替换现有检测流水线，消除设计文档第 3 节的 12 项问题并缩短单轮耗时。

**Architecture:** 结构化证据 → 统一判定层 → 结构化徽章 → 命名/渲染。命名可双向解析（`format_name` / `parse_name`），渲染、合流、排序全部基于解析出的徽章，不再用分散的正则推断。经核对正确的算法（稳态测速、流量干扰判定、母版原文替换、Win32 网卡探测、内核二分隔离）按原逻辑迁移，结构重写。

**Tech Stack:** Python 3.11（兼容 3.9），requests、curl_cffi、PyYAML、pycountry、Playwright；测试用 `unittest`。

**Spec:** `docs/superpowers/specs/2026-11-22-probe-pipeline-rewrite-design.md`

## Global Constraints

- 对外契约按设计文档第 4 节：CLI 参数全部保留；命名结构 `[国旗] [✨️] [🏠 / ♥️] [❇️] [Key / Free / Fast] [国家][_城市]_[编号][_IPLC 或 _ISP][落地][流媒体][来源][污染标记]`；17 个标准策略组名称不变。
- 测试命令：`PYTHONIOENCODING=utf-8 python -m unittest discover -s tests`（项目无 pytest）。
- 单测不访问外网；需要网络行为时在 `127.0.0.1` 起本地 HTTP 服务。
- 不改注册表与路由；`trust_env=False`；端口避让 `BLACKLIST_PORTS`。
- 每个任务结束时全量测试通过后提交，提交信息用 `type(scope): 摘要`。
- 注释写意图与取舍；不写逐行复述。

## Review Focus

1. 输入节点原名带旧徽章（`🏠Key`、`_GOAI`、`[⚡WARP]`、`_Lnd`），本轮实测结论相反 → 输出以实测为准（Task 3 `test_measured_overrides_stale_name`）。
2. 只跑部分维度（`--tests ip`、`--no-browser`）→ 未测维度继承原名标记，已测维度不继承（Task 3 `test_untested_dimension_inherits_prior`）。
3. 合流底库里只有名字、没有证据的节点 → 渲染与排序结果与旧实现一致（Task 4 `test_name_only_nodes_render_like_before`）。
4. 全部节点在门禁失败 → 仍写报告、返回 1、不导出空配置（Task 11 `test_all_dead_writes_report_and_exits_1`）。
5. 检查点来自旧版本（v3）→ 忽略并从头测（Task 11 `test_old_checkpoint_ignored`）。

---

### Task 1: 地区与国家数据模块

**Files:**
- Create: `scripts/engine/__init__.py`, `scripts/engine/regions.py`
- Modify: `scripts/core/fofa.py`（导入改为 `engine.regions`）
- Test: `tests/test_engine_regions.py`

**Interfaces:**
- Produces: `CATEGORY_ORDER`, `FOCUS_REGIONS`, `FOCUS_FAST_DIRECT_REGIONS`, `FOCUS_HIGH_QUALITY_REGIONS`, `RESTRICTED_POISON_COUNTRIES`, `normalize_country_code(value) -> str|None`, `alpha3_to_alpha2(a3) -> str|None`, `flag_emoji(cc) -> str`, `country_name_zh(cc) -> str`, `flag_to_cc(flag) -> str`, `region_sort_key(cc) -> tuple`, `classify_candidate_focus(name)`, `summarize_candidate_focus(proxies)`。数值与 `core/egress_geo.py` 现有定义逐项相同。

- [ ] 迁移 `tests/test_probe.py` 中 `alpha3_to_alpha2`、`country_name_zh`、`flag_emoji` 用例到新文件，导入改为 `engine.regions`，运行确认失败。
- [ ] 实现 `regions.py`，运行通过。
- [ ] `fofa.py` 改导入，`tests/test_fofa_search.py` 通过。
- [ ] 提交 `refactor(engine): add regions module`。

### Task 2: 可双向解析的命名与编号

**Files:**
- Create: `scripts/engine/naming.py`
- Test: `tests/test_engine_naming.py`

**Interfaces:**
- Produces:
  - `@dataclass Badges`: `cc: str`, `slot: int|None`, `city: str = ""`, `sparkle/residential/high_quality/ai/key/fast/iplc/isp/landing/usai/goai/nf/dp/chromego/warp: bool = False`, `poison: str|None = None`（如 `"CN"`）。
  - `normalize(b: Badges) -> Badges`：应用互斥与剥离规则（送中剥 ❇️ ✨️ ♥️ 🏠 `_ISP` `_USAI` `_GOAI`；WARP 剥 ✨️ ♥️ 🏠 `_ISP`，保留 AI；🏠 与 ♥️ 互斥，🏠 优先；Key 与 Fast 互斥；落地、🏠、WARP 不可 Key；`_IPLC` 与 `_ISP` 互斥，`_IPLC` 优先；`usai` 仅 `cc == "US"`，`goai` 仅 `cc != "US"`）。
  - `format_name(b: Badges) -> str`：Free 仅在 `cc == "US" and usai and key` 时替代 Key。
  - `parse_name(name: str) -> Badges|None`：只解析规范名（国旗与国家中文名一致），否则 `None`。
  - `class SlotAllocator(claimed: set[int])`、`.next_slot() -> int`。
  - `assign_slots(items: list[NamedItem], resort: bool) -> None`，`NamedItem` 为 `(badges, prior_slot, inconsistent, orig_index, reputation_score)` 的数据类，就地写 `badges.slot`。
  - `order(items, resort: bool) -> list`：地区位阶 → 主池/沉底池 → 组内规则，规则按 `references/naming-and-sorting.md` §6、§7（含“首个地区仅 1 个落地节点时后移”）。

- [ ] 写失败用例：
  - `test_examples_round_trip`：`references/naming-and-sorting.md` §9 七个示例逐个 `format_name(parse_name(x)) == x`。
  - `test_poison_strips_badges`：`Badges(cc="KR", slot=1, ai=True, sparkle=True, high_quality=True, poison="CN")` → `"🇰🇷 韩国_1_⚠️CN"`。
  - `test_warp_keeps_ai`：`ai=True, usai=True, cc="US", warp=True, sparkle=True` → 名字含 `❇️` 与 `_USAI`，不含 `✨️`，结尾 `[⚡WARP]`。
  - `test_residential_never_key`：`residential=True, key=True, fast=False` → 不含 `Key`。
  - `test_free_only_for_us_usai`：US 非 usai 的 Key 节点显示 `Key`。
  - `test_default_order_keeps_slots` 与 `test_resort_order`：取自 `tests/test_sort_nodes.py`、`tests/test_probe.py` 现有排序用例的期望值。
- [ ] 运行确认失败；实现；运行通过；提交 `feat(engine): add reversible naming`。

### Task 3: 统一判定层

**Files:**
- Create: `scripts/engine/verdict.py`
- Test: `tests/test_engine_verdict.py`

**Interfaces:**
- Consumes: `Badges`, `normalize`（Task 2）；`classify_residential`（`core/residential_judge.py`，保留）。
- Produces:
  - `@dataclass Evidence`：`cc`, `city`, `geo: dict`（`geo_decision`），`path: "direct"|"front"`, `loss_rate: float|None`, `ai: dict|None`（各平台布尔，`None` 表示未测），`youtube: bool|None`, `shield: dict|None`（含 `passed`, `waf_score`, `pass_count`, `sentinel_level`, `warp: bool|None`, `cf_mitigated: bool`），`media: dict|None`（`nf`, `dp`），`reputation: dict|None`, `ip_info: dict|None`, `speed_qualified: bool|None`, `protocol_ok: bool`, `iplc: bool`, `chromego: bool`。
  - `@dataclass Options`：`key_max_loss_rate: float = 20.0`。
  - `residential_tier(ev: Evidence) -> tuple[bool, bool, bool]`：返回 `(residential, isp, high_quality)`，全流程唯一的 🏠/♥️/`_ISP` 判定。
  - `decide(ev: Evidence, prior: Badges|None, opts: Options) -> Badges`：不含 Key/Fast/slot。
  - `key_eligibility(ev: Evidence, badges: Badges, opts) -> tuple[bool, str]` 与 `key_score(ev, proxy) -> float`（评分公式照搬 `core/key_evaluator.evaluate_key_node`）。
  - `apply_speed_badges(badges, eligible: bool, speed_qualified: bool) -> None`：达标且合格 → Key；达标不合格 → Fast。

- [ ] 写失败用例：
  - `test_sparkle_requires_waf`：AI 全通 + Groq + YT + 免盾通过但 `waf_score=80` → 无 ✨️；`waf_score=90, pass_count=4` → 有 ✨️。
  - `test_sentinel_heavy_strips_ai`。
  - `test_sparkle_loss_uses_option`：`loss_rate=15`、`key_max_loss_rate=10` → 无 ✨️。
  - `test_measured_overrides_stale_name`：prior 含 `goai/warp/residential/key/landing`，证据显示 Google=JP、`warp=False`、Level 4、直连 → 结果全部为 False。
  - `test_untested_dimension_inherits_prior`：`media=None` 且 prior `nf=True` → `nf=True`；`media={"nf": False}` → False。
  - `test_residential_single_source`：同一证据下 `residential_tier` 与 `key_eligibility` 一致（🏠 → 不可 Key，原因 `真家宽`；Level 1 但信誉未观测 → `_ISP`、可 Key）。
  - `test_goai_rules`：cc=MX、Google=US、AI 全通 → `goai`；cc=US → `usai`；无 AI → 都没有。
- [ ] 运行确认失败；实现；运行通过；提交 `feat(engine): add single verdict layer`。

### Task 4: 渲染

**Files:**
- Create: `scripts/engine/render.py`
- Test: `tests/test_engine_render.py`（迁移 `test_render_template_text.py`、`test_landing_front.py` 渲染部分、`test_speed_and_key.py` 策略组部分、`test_probe.py` 渲染部分，期望值不改）

**Interfaces:**
- Consumes: `parse_name`、`order`（Task 2）。
- Produces: `check_template(path=None) -> str`, `read_template_text(path=None)`, `build_proxy_groups(proxies, front_fallback=None) -> list`, `render_clash_config(proxies, template_path=None) -> dict`, `render_clash_yaml_text(cfg, template_path=None) -> str`, `export_clash_yaml(proxies, output_path, template_path=None) -> str`, `convert_singbox_to_clash_yaml(...)`, `singbox_wireguard_endpoint_to_clash(endpoint)`, `make_standard_singbox_config(...)`, `export_singbox_json(...)`。节点角色读取顺序：运行时字段（`_is_landing`、`_is_key`、`_key_score`、`_front_fallback`）→ `parse_name(name)`。

- [ ] 迁移用例并运行确认失败；新增 `test_name_only_nodes_render_like_before`（只有名字的节点组成员与旧实现一致）。
- [ ] 实现：策略组从徽章构造；母版原文替换、流媒体规则插入、sing-box 规则与策略组转换按原逻辑迁移。
- [ ] 运行通过；提交 `feat(engine): add renderer`。

### Task 5: 内核适配

**Files:**
- Create: `scripts/engine/kernels.py`
- Test: `tests/test_engine_kernels.py`（迁移 `test_speed_and_key.py` 中端口/网卡/监听配置用例与 `test_singbox_landing.py` 中监听配置用例）

**Interfaces:**
- Produces: `BLACKLIST_PORTS`, `get_free_port(avoid=None) -> int`, `find_mihomo_bin(path=None)`, `find_singbox_bin(path=None)`, `detect_physical_interface(refresh=False)`, `detect_active_tun()`, `resolve_physical_interface(explicit=None)`, `clear_physical_interface_cache()`, `KernelStartError`, `class MihomoKernel(binary, iface)`, `class SingboxKernel(binary, relay)`，两者都有 `label`、`node(proxy) -> dict`、`start(stack, entries, monitor=None, shard_size=64) -> (ports, failed)`；`entries` 为 `[(key, proxy, front_proxy|None)]`；`direct_listener(iface, mihomo_bin)` 上下文管理器；`start_physical_relay(stack, iface, mihomo_bin) -> (host, port)|None`；`clean_node_for_singbox(node)`。

- [ ] 迁移用例并确认失败；实现（Win32 网卡探测、二分隔离、`kernel_process` 生命周期原样迁移）；运行通过；提交 `feat(engine): add kernel adapters`。

### Task 6: 测活

**Files:**
- Create: `scripts/engine/liveness.py`
- Test: `tests/test_engine_liveness.py`（本地 HTTP 服务模拟端点与代理）

**Interfaces:**
- Produces:
  - `Target(url, expect_status, body_marker=None)`；`DEFAULT_TARGETS`：gstatic 204、cloudflare 204、apple 200 + `Success`。
  - `gate(proxy_url, target=DEFAULT_TARGETS[0], timeout=5.0) -> GateResult(ok: bool, ms: float|None, error: str|None)`。
  - `sample(proxy_url, samples=10, targets=DEFAULT_TARGETS, timeout=4.5, max_loss_rate=50.0) -> Liveness`，字段：`alive`, `loss_count`, `total`, `loss_rate`, `delay_ms`（复用连接 RTT 中位数）, `handshake_ms`（新建连接中位数）, `jitter_ms`（复用连接 RTT 四分位距）, `attempts`, `reason`。
  - `merge(a: Liveness, b: Liveness) -> Liveness`：合并计数后重算。
  - `pick_chain_fronts(rows, landing_proxy, limit=3)`（规则照旧）。
- [ ] 写失败用例：`test_200_on_204_endpoint_is_failure`、`test_apple_requires_success_body`、`test_loss_counts_and_rate`、`test_merge_pools_samples`（10 次 0 失败 + 10 次 1 失败 → 5%）、`test_jitter_ignores_handshake`、`test_gate_timeout_fast`（无响应端点 1 s 超时内返回）。
- [ ] 实现；运行通过；提交 `feat(engine): add liveness probing`。

### Task 7: 出口与属地

**Files:**
- Create: `scripts/engine/egress.py`
- Test: `tests/test_engine_egress.py`（迁移 `test_egress_geo.py` 中仲裁、解析、共识用例）

**Interfaces:**
- Consumes: `regions`（Task 1）；`core/reputation_engine.evaluate_ip_reputation`（保留）。
- Produces: `public_ip(v)`, `fetch_evidence(url, proxies=None, timeout=...)`, `probe_egress(proxies, timeout=...)`, `parse_gemini_region(text)`（不再从地区码推断可用）, `parse_youtube_region(text)`, `probe_google_region(proxies)`, `geo_consensus(records)`, `query_ip_info(ip)`, `arbitrate_geo(...)`, `probe_geolocation(proxies, egress) -> dict`（键同现有）, `reputation_for_exits(info_by_ip, ips)`。`is_ip_region_inconsistent` 与 `is_google_recognized_us` 只读 `geo_decision`，不读名字。
- [ ] 迁移用例并新增 `test_gemini_missing_marker_unknown`（只有 `,2,1,200,"HKG"` 无标记 → `gemini_available is None`）；确认失败；实现；通过；提交 `feat(engine): add egress and geolocation`。

### Task 8: 服务探针

**Files:**
- Create: `scripts/engine/services.py`
- Test: `tests/test_engine_services.py`（迁移 `test_ai_probe.py`、`test_waf_shield_probe.py`；新增流媒体与 Sentinel）

**Interfaces:**
- Consumes: `core/tls_fingerprint.request_streaming`（保留）。
- Produces: 每个探针拆成纯函数 `classify_*` + 取数函数：
  - `classify_netflix(responses: list[(status, final_url, text)]) -> {"status": "passed"|"originals_only"|"blocked"|"failed"}`；`probe_netflix(proxies)` 依次请求 81280792、70143836，跟随跳转。
  - `classify_disney(status, final_url, text)`；`probe_disney(proxies)`。
  - `probe_gemini(google_region)`：只认 `gemini_available is True`。
  - `probe_openai/claude/groq/huggingface/grok`（判据照旧），`probe_all_ai(proxies, google_region)`。
  - `probe_openai_sentinel(proxy)`：POST `https://chatgpt.com/backend-anon/sentinel/chat-requirements`，头 `oai-device-id: uuid4()`，`max_body_bytes=262144`。
  - `evaluate_waf_shield(proxy)`（其余四站照旧），`shield_passed(results)`。
  - `probe_services(proxies, google_region) -> dict`：AI、流媒体、WAF 三组并行。
- [ ] 写失败用例：`test_netflix_redirect_then_200_passes`、`test_netflix_oh_no_both_originals_only`、`test_netflix_403_blocked`、`test_disney_unavailable_redirect_blocked`、`test_disney_preview_redirect_blocked`、`test_gemini_requires_marker`、`test_sentinel_parses_difficulty_beyond_16kb`（本地服务返回 90 KB JSON，`difficulty: "07a120"` → `DEGRADED_LIGHT`）。
- [ ] 实现；通过；提交 `feat(engine): add service probes`。

### Task 9: 浏览器检测

**Files:**
- Create: `scripts/engine/browser.py`
- Test: `tests/test_engine_browser.py`（迁移 `test_browser_evidence.py`）

**Interfaces:**
- Produces: `class BrowserPool(size)`：每个工作线程持有一个常驻 Chromium（独立事件循环线程），`run_youtube(proxy_url, expected_ip, budget=75.0) -> dict`，`run_shield(proxy_url) -> dict`，每处理 50 个节点重启实例，`close()`。`plan_video_wait(remaining: float, videos_left: int, passes_needed: int) -> float|None`：剩余预算不足以完成所需通过数时返回 `None`（提前停止）。浏览器免盾 5 站并行开页。
- [ ] 写失败用例：`test_stop_when_two_cannot_pass`（已失败 2 个、剩 1 个 → `None`）、`test_wait_fits_budget`；迁移证据用例。
- [ ] 实现；通过；提交 `feat(engine): add shared browser checks`。

### Task 10: 测速

**Files:**
- Create: `scripts/engine/speed.py`
- Test: `tests/test_engine_speed.py`（迁移 `test_speed_stream.py`、`test_pipeline_flow.py` 中测速与流量监测用例）

**Interfaces:**
- Produces: 与 `core/speed_probe.py`、`core/traffic_monitor.py`、`core/run_profile.py` 现有公开名相同（`RateMeter`, `measure_download_sustained`, `measure_node_speed`, `measure_with_retry`, `better_measurement`, `apply_speed_result`, `speed_options`, `speed_qualified`, `describe_speed`, `measure_speed_and_stall`, `FRONT_FALLBACK_TIER`, `TrafficMonitor`, `assess_contention`, `PROFILES`, `apply_profile`, `add_speed_arguments`, `validate_speed_options`）。
- [ ] 迁移用例并确认失败；按原算法实现；通过；提交 `feat(engine): add speed measurement`。

### Task 11: 调度、流程、报告与入口

**Files:**
- Create: `scripts/engine/scheduler.py`, `scripts/engine/flow.py`, `scripts/engine/report.py`
- Modify: `scripts/probe_services.py`, `scripts/probe_singbox.py`
- Test: `tests/test_engine_scheduler.py`（迁移 `test_pipeline_flow.py` 调度用例），`tests/test_engine_flow.py`

**Interfaces:**
- Consumes: Task 1–10 全部接口。
- Produces:
  - `scheduler.LineScheduler`：语义同 `DualLineScheduler`（资源互斥、quiet 任务、生产者计数、`service_busy`）。
  - `flow.add_flow_arguments(parser)`、`flow.prepare_run(args, check_output)`、`flow.dry_run(args, proxies, export)`、`flow.run_probe(args, profile_name, profile, kernel, proxies, export, mihomo_bin=None, started=None) -> int`。
  - `flow.Probes`：把门禁、采样、出口、属地、服务、浏览器、测速函数作为可替换字段，默认指向真实实现；流程测试用本地函数替换，不打外网。
  - `report.write_report(...)`、`report.Checkpoint`（`CHECKPOINT_VERSION = 4`）。
- 阶段顺序按设计文档 §5：门禁（`--alive-workers`，默认 64）→ 失败者慢速复测（8 并发、10 s）∥ 经前置单次探测 → 采样 → 出口核验 → 服务 ∥ 测速 → Key 复核（再采 10 次并合并）→ 判定 → 命名 → 导出。
- [ ] 写失败用例：`test_dead_node_costs_one_gate_and_one_recheck`（计数 gate/recheck 调用各 1 次）、`test_recheck_rescues_direct`、`test_landing_only_after_direct_recheck_fails`、`test_services_skip_when_egress_unverified`、`test_speed_skipped_for_dropped`、`test_key_recheck_pools_loss`、`test_all_dead_writes_report_and_exits_1`、`test_old_checkpoint_ignored`。
- [ ] 实现；入口改用 `engine`；全量测试通过；提交 `feat(engine): add pipeline flow and entry points`。

### Task 12: 迁移调用方、清理旧模块与旧工具

**Files:**
- Modify: `scripts/core/merger.py`, `scripts/convert_dual.py`, `scripts/merge_configs.py`, `scripts/audit_geolocation.py`, `scripts/core/parsers.py`, `scripts/fofa_search.py`, `scripts/gist_search.py`
- Delete（git rm，可从历史恢复）：`scripts/core/{probe_flow,pipeline,liveness,speed_probe,traffic_monitor,run_profile,egress_geo,ai_probe,media_probe,shield_probe,waf_shield_probe,youtube_probe,key_evaluator,tagger,renderer,mihomo_runner,singbox_runner}.py` 及只测这些内部函数的旧测试
- 旧工具：逐个判断是否提供新流水线没有的能力。有独立能力就保留并改用 `engine`；与新流水线重复就删除，并同步删掉引用它的文档段落。判断结果写进最终报告。

- [ ] `rg "core\.(probe_flow|pipeline|liveness|speed_probe|traffic_monitor|run_profile|egress_geo|ai_probe|media_probe|shield_probe|waf_shield_probe|youtube_probe|key_evaluator|tagger|renderer|mihomo_runner|singbox_runner)"` 无结果。
- [ ] 全量测试通过；提交 `refactor: migrate callers and remove legacy pipeline`。

### Task 13: 文档

**Files:**
- Modify: `SKILL.md`, `references/testing-criteria.md`, `references/naming-and-sorting.md`, `references/config-rendering.md`, `references/runner-environment.md`, `references/egress-probing.md`, `references/local-operations.md`, `references/troubleshooting.md`
- Create: `AGENTS.md`（测试命令、模块职责）

- [ ] 文档中的模块路径、判据（Netflix、Disney+、Gemini、Sentinel、测活分级、YouTube 预算）与代码一致；`rg "scripts/core/(tagger|key_evaluator|renderer|speed_probe|liveness)"` 在文档中无结果。
- [ ] 提交 `docs: describe rewritten pipeline`。

### Task 14: 端到端验证

- [ ] 在线冒烟：本机直连调用 `probe_netflix`、`probe_disney`、`probe_google_region`、`probe_openai_sentinel`，结果与本机实际状态一致。
- [ ] 用 `_temp/probe_input_batch2.yaml`（199 节点）分别跑 `probe_services.py --speed-test` 与 `probe_singbox.py`，输出与报告写到 `_temp/rewrite_e2e/`。
- [ ] 对比 `_temp/anew_report_batch2.json`：存活数、徽章分布、各阶段耗时；差异逐项解释。
- [ ] `core/mihomo.exe -t` 校验导出 YAML；sing-box `check` 校验导出 JSON。
- [ ] 清理 `_temp/audit`、`_temp/rewrite_e2e` 中本次临时文件（报告摘要写进最终回复）。
