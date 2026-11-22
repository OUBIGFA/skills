# 检测流水线全量重写设计

> 状态：待用户审批。审批前不改代码。

## 1. 目标与成功标准

用户目标：测活准确、测速正确、打标准确；在不降低判定质量的前提下缩短单轮耗时。用户已选择全量重写（方案 2）。

成功标准：

1. 第 3 节列出的 12 项已核实问题全部消除，每项都有回归测试。
2. 对外契约不变：CLI 参数、命名结构、编号规则、策略组成员、母版原文渲染、报告顶层字段（见第 4 节）。
3. 同一批输入的总耗时显著下降。以 anew（1121 节点，6592 s）为基准，目标是降到 1/3 以内。这是推断目标，以重写后的实测为准。

## 2. 重写范围

| 范围 | 处理 | 理由 |
|---|---|---|
| 调度器、内核适配（mihomo / sing-box、网卡绑定、端口分配） | 重写 | 用户要求 |
| 测活、出口、属地仲裁、AI、流媒体、免盾、YouTube、测速 | 重写 | 正确性问题集中在这些模块 |
| 判定（徽章、Key、🏠、命名、编号、排序） | 重写为单一判定层 | 消除两套 🏠 规则与旧名覆盖实测 |
| 渲染（母版原文替换、17 个策略组、sing-box 导出） | 重写，输出逐字节对齐现有行为测试 | 用户要求 |
| 输入侧：`parsers`、`sub_filter`、FoFa/Quake/Gist、`merger`、`clash_to_singbox` | 保留，只改导入路径 | 不属于检测流程，无已知正确性问题 |
| 外部信誉数据客户端：Scamalytics、DNSBL、AbuseIPDB、Net.Coffee、SQLite 缓存 | 保留取数函数，判定逻辑移入判定层 | 取数本身无已知问题 |
| 独立旧工具：`probe.py`、`recheck.py`、`verdict.py`、`rename.py`、`sort_nodes.py`、`latency_arbiter.py`、`audit_geolocation.py` | 本次不动 | 仅在用户点名时使用；是否并入新模块另行决定 |

## 3. 已核实问题

证据来源：代码阅读、本机在线请求（2026-11-22）、`_temp` 三份真实运行报告。

| # | 维度 | 问题 | 证据 |
|---|---|---|---|
| 1 | 测活 | `generate_204` 接受任意 2xx，劫持页也判活 | `liveness.py` 第 84 行 |
| 2 | 测活 | Key 复核只采 4 个样本并与首轮取 `max`，1 次失败即记 25% 丢包，节点同时丢 Key 与 ✨️ | `probe_flow.py` 第 823–839 行 |
| 3 | 测活 | `jitter_ms` 混合新建连接与复用连接，数值反映的是握手开销 | `liveness.py` 第 110 行 |
| 4 | 打标 | Netflix 禁止跟随跳转且只认 200；非美国地区固定返回 301，几乎拿不到 `_NF`；样本 80018499 是自制剧 | 本机实测 4 个片源全部 301；报告 122 个节点中 22 个有 NF |
| 5 | 打标 | Disney+ 不检查跳转到 `unavailable`/`preview` 页 | 报告 122 个节点中 112 个有 D+；lmc999 用跳转地址判定 |
| 6 | 打标 | Gemini 缺可用性标记时按地区码推断可用，香港等不支持地区也会通过 | `egress_geo.py` 第 293 行、`ai_probe.py` 第 95 行 |
| 7 | 打标 | Sentinel 请求需登录的 `backend-api`，固定 401；WAF 最高 80 分；降智剥离 ❇️ 从未生效；✨️ 的 WAF 条件因 `has_browser_shield` 恒真而从未检查 | 报告 188 次 Sentinel 全为 401；本机实测 `backend-anon` + `oai-device-id` 返回 200 与 `difficulty`，响应约 90 KB |
| 8 | 打标 | 原名中的 `_GOAI`、`[⚡WARP]`、`🏠` 先于本轮实测结果生效 | `egress_geo.py` 第 781、886 行；`key_evaluator.py` 第 126 行；`tagger.py` 第 229 行 |
| 9 | 打标 | 🏠 在 Key 评选与打标中各算一次，规则不同 | `key_evaluator.is_true_residential` 对比 `tagger` 第 431–481 行；旧报告出现 `🏠Key` |
| 10 | 打标 | YouTube 总超时 50 s 短于 3 个视频最长等待；前 2 个失败后仍跑第 3 个 | 报告 41/122 为 `playwright_unavailable:TimeoutError` |
| 11 | 速度 | 死节点首轮 5 次 × 4.5 s，第二轮 5 次 × 6.5 s 且仅 4 并发 | anew 第二轮 4149 s，只救回 1 个直连保留节点 |
| 12 | 速度 | 单节点服务检测串行，每节点启动 2 次 Chromium | 报告单节点服务耗时中位数 67–98 s |

## 4. 保留的对外契约

- CLI：`probe_services.py`、`probe_singbox.py` 现有参数全部保留，含义不变；`--alive-workers` 改为快速门禁并发，默认值由 16 调到 64。
- 命名结构、徽章顺序、后缀顺序、默认编号与 `--resort` 规则：按 `references/naming-and-sorting.md`。
- 策略组：按 `references/config-rendering.md`，17 个标准组、Front 前置规则、`dialer-proxy` / `detour` 注入规则不变。
- 母版只替换 `proxies` / `proxy-groups`，其余逐字保留。
- 报告顶层字段保留；逐节点字段保留现有键，新增 `evidence` 子对象存放原始证据。检查点版本升到 4，旧检查点自动忽略。
- 安全隔离：不改注册表与路由、避让客户端端口、内核关闭 TUN、绑定物理网卡、`trust_env=False`。
- 本机未提交改动中的 Key 规则（不设配额，全部达标直连节点授 Key）作为新判定层的规则。

## 5. 新流程

```mermaid
flowchart TD
  L[加载节点 + 母版校验] --> K[内核分片启动 每片 64 个监听]
  K --> G[快速门禁 64 并发 单次 204 探测 5s]
  G -->|通过| S[丢包采样 10 次 三端点]
  G -->|失败| R[慢速单次复测 8 并发 10s]
  G -->|失败 且本地| C[经前置探测 最多 3 个前置并行 单次]
  R -->|通过| S
  R -->|失败| X{经前置通过?}
  C --> X
  X -->|是| SF[落地丢包采样]
  X -->|否| D1[淘汰 不可达]
  S --> E[出口核验 + 基线比对]
  SF --> E
  E -->|无出口或与本机重合| D2[淘汰]
  E --> V[证据采集 并行]
  E -->|开测速 且为直连| SP[测速线 本地串行]
  V --> J[统一判定层]
  SP --> J
  J --> KEY[Key 复核与评选]
  KEY --> N[命名 编号 排序]
  N --> O[渲染导出 + 报告]
```

箭头表示数据流向。直连节点出口核验后同时进入证据采集与测速线；同一节点不同时被两条线占用（沿用现有隔离规则，避免服务流量把测速测低）。落地节点在直连测速全部结束后，经测速达标的前置测速（规则同现有 §5.5）。

### 5.1 测活

- **快速门禁**：每个节点 1 次请求 `gstatic generate_204`，要求状态码正好 204，超时 5 s。这一步只决定节点是否继续，不计入丢包率。
- **慢速单次复测**：门禁失败的节点以 8 并发、10 s 超时再试 1 次，补救高并发误伤（UDP 类节点为主）。用户已确认这一取舍。
- **经前置探测**：仅本地。与慢速复测同时进行；每个前置只请求 1 次，前置按丢包率、延迟择优，规则同现有。直连复测通过者优先判直连，确认直连不通且经前置测通才判落地。
- **丢包采样**：通过者采 10 次，轮换 3 个端点，每个端点校验预期响应：Google / Cloudflare 必须 204，Apple 必须 200 且正文含 `Success`。分别记录新建连接耗时与复用连接 RTT。
  - `delay_ms`：复用连接 RTT 中位数。
  - `handshake_ms`：新建连接耗时中位数。
  - `jitter_ms`：复用连接 RTT 的四分位距。
  - `loss_rate`：失败次数 / 总次数。
- **淘汰线**：`--max-loss-rate`（默认 50%）与 `--key-max-loss-rate`（默认 20%）不变。
- **Key 复核**：再采 10 次，与首轮样本合并计算丢包率（不再取两者最大值）；复核本身全部失败则判链路失效。

### 5.2 出口与属地

- 出口核验在所有服务检测之前完成；未验证出口、与本机基线或前置出口重合的节点立即淘汰，不再进入证据采集和测速。
- 属地仲裁规则保持 `references/geolocation.md`：全源严格多数、平票 GeoIP 共识优先、Google 兜底、送中保留实际属地并标 `_⚠️CN`。
- GeoIP 与信誉查询走本机直连，与经节点的请求并行执行。

### 5.3 服务探针

所有探针在出口核验后并行执行。

| 探针 | 新判据 | 依据 |
|---|---|---|
| Netflix | 跟随跳转；授权片 81280792（LEGO Ninjago）或 70143836（Breaking Bad）任一返回 200、落地路径含 `/title/` 且正文无 `Oh no!` → `_NF`；两部都含 `Oh no!` → 仅自制剧，不授 `_NF`；403/451 → 封锁 | lmc999 `MediaUnlockTest_Netflix` |
| Disney+ | 跟随跳转；最终地址含 `unavailable` 或 `preview` → 不可用；403 → 封锁；其余 200 → `_D+` | lmc999 `previewcheck`；用户已选择这一精度 |
| Gemini | 只有可用性标记 `45631641` 为 true 才通过；标记缺失记 `unknown`，不通过 | lmc999 `WebTest_Gemini`；本机实测标记存在 |
| OpenAI / Claude / Groq / HF / Grok | 判据不变 | 本机实测端点行为与现有判据一致 |
| Sentinel | 改用 `backend-anon/sentinel/chat-requirements`，带随机 `oai-device-id`，读取上限 256 KB；难度分级不变 | 本机实测 |
| WAF 其余 4 站 | 判据不变 | — |
| YouTube | 判据不变（2 个视频各健康播放 ≥ 10 s，前后出口一致）；按剩余预算分配每个视频的等待时间；2 个失败即停止；总预算 75 s | 修复问题 10 |
| 浏览器免盾 | 5 站并行开页；与 YouTube 共用同一 Chromium 实例 | 修复问题 12 |

浏览器：每个服务工作线程持有 1 个常驻 Chromium，每个节点新建独立 context（代理按 context 设置），节点间不共享 Cookie。

### 5.4 测速

- 稳态算法保持不变：单连接、10–20 s 观测、最后 6 s 窗口、中位数 2 倍封顶、2 秒滑动最低值、贴近门槛重测、并行流量干扰时空闲重测。现有实现经核对正确，只按新结构迁移。
- 新增前置条件：只测出口已验证且未被淘汰的节点，避免为稍后会被淘汰的节点测速。

### 5.5 统一判定层

一个纯函数：输入本轮证据和原名解析出的旧标记，输出全部徽章。规则：

1. **实测优先**：某一维度本轮测过，就只用本轮证据；只有本轮没测该维度时（如 `--tests ip` 或 `--no-browser`），才继承原名中的对应标记。
2. **🏠 只算一次**：家宽等级、信誉分、cf-mitigated、WARP、送中污染一起决定 🏠 / `_ISP` / ♥️；Key 评选直接读取这个结果。
3. **✨️**：AI 五项全通 + Groq + YouTube 通过 + 免盾通过 + WAF ≥ 85 且 ≥ 4 站 PASS + 丢包率 < `--key-max-loss-rate` + 非 WARP + 非送中。
4. **❇️**：AI 五项全通 + 出口稳定 + 非轮换池 + 非送中 + Sentinel 不是 `DEGRADED_HEAVY`。
5. **Key / Free / Fast**：沿用现有规则与评分；Free 只用于 `_USAI` 美国 Key。
6. **WARP**：只看本轮 trace 结果；本轮 trace 失败时才继承原名标记。

## 6. 模块结构

```text
scripts/
  probe_services.py   入口（mihomo），只解析参数与导出
  probe_singbox.py    入口（sing-box）
  engine/
    kernels.py        内核适配、网卡绑定、端口分配、分片启动与二分隔离
    scheduler.py      阶段调度：门禁池、服务池、测速池、节点级互斥
    liveness.py       门禁、复测、经前置探测、丢包采样
    egress.py         出口、基线、属地仲裁
    services.py       AI、流媒体、WAF、Sentinel
    browser.py        常驻 Chromium、YouTube、浏览器免盾
    speed.py          持续测速与快检
    verdict.py        统一判定层
    naming.py         命名、编号、排序
    render.py         母版渲染、策略组、sing-box 导出
    report.py         报告与检查点
  core/               保留输入侧与信誉取数模块
```

`scripts/core` 中被替换的模块（`probe_flow`、`pipeline`、`liveness`、`speed_probe`、`traffic_monitor`、`egress_geo`、`ai_probe`、`media_probe`、`shield_probe`、`waf_shield_probe`、`youtube_probe`、`key_evaluator`、`tagger`、`renderer`、`mihomo_runner`、`singbox_runner`）在新实现通过验收后删除；被保留模块与独立旧工具改为从 `engine` 导入它们仍需要的函数。

## 7. 验证

1. 先为第 3 节每个问题写失败用例，再实现。
2. 现有测试中描述对外行为的用例（命名、排序、渲染、策略组、母版校验、合流）迁移为新模块的验收测试，期望值不改。只测旧内部函数的用例随模块删除。
3. 端到端：用 `_temp` 中的真实节点输入（不入库）各跑一轮 mihomo 与 sing-box 流水线，对比新旧报告的存活数、徽章分布与阶段耗时；用 `mihomo -t` 校验导出配置。
4. 在线探针（Netflix、Disney+、Gemini、Sentinel）用本机直连做一次冒烟。

## 8. 风险

| 风险 | 应对 |
|---|---|
| 门禁 64 并发误伤慢节点 | 慢速单次复测兜底；端到端对比新旧存活数 |
| 常驻 Chromium 内存占用 | 每个服务工作线程 1 个实例，默认 4 个；每 50 个节点重启一次 |
| Netflix / Disney+ / Sentinel 页面再次变化 | 判据集中在 `services.py`，报告保留原始证据便于复核 |
| 渲染重写导致输出变化 | 现有渲染行为测试作为逐字节验收 |
