# Clash / Mihomo 配置渲染规范 (同步 freenode 规则体系)

本文档详述如何将经由服务测试筛选、重命名打标后的代理节点安全注入到母版模版（`template.yaml`）中，生成高可用、防泄露、具备 Key 优质前置分流的最终 Clash / Mihomo 配置文件。

---

## 1. 策略组结构 (Proxy Groups Hierarchy)

导出的配置继承 `template.yaml` 的基础框架，并基于实测打标结果自动构建以下专业分流策略组：

```mermaid
flowchart TD
    Inbound["用户流量入口"] --> NodeSelect["🌏️ 节点选择 (总开关)"]
    
    NodeSelect --> BestFallback["🟢 最优节点 (hidden fallback)"]
    NodeSelect --> Sparkle["✨️ 综合全通 (AI+YT+免盾 顶尖优选)"]
    NodeSelect --> AutoSelect["🚀 自动选择 (全量延迟选优)"]
    NodeSelect --> ManualSelect["🔄 手动切换 (全量节点列表)"]
    NodeSelect --> AIService["🔀 AI 服务"]
    NodeSelect --> USAI["✅ 解锁 USAI (Google/YouTube/Gemini/美国AI)"]
    NodeSelect --> Streaming["🎬 国际流媒体 (含分流子组 + _NF/_D+ 节点)"]
    NodeSelect --> LandingGroup["🔒️ 落地节点"]
    NodeSelect --> Direct["DIRECT"]

    BestFallback --> USAI
    BestFallback --> Sparkle
    BestFallback --> AIUnlock["✅ 解锁 AI (url-test)"]
    BestFallback --> AutoSelect

    AIService --> BestFallback
    AIService --> Sparkle
    AIService --> USAI
    AIService --> AIUnlock
    AIService --> ManualSelect

    Streaming --> NFUnlock["🎥 奈飞解锁 (url-test)"]
    Streaming --> DPUnlock["✨ 解锁Disney+ (url-test)"]
    Streaming --> ManualSelect
    Streaming --> Direct

    LandingNodes["落地节点群 (需前置的 _Lnd / 需前置的 _USAI)"] -.->|dialer-proxy 链式前置| FrontGroup["🛡️ Front前置"]
    FrontGroup --> FastSelect["⚡ Fast自动选择 (首选, 仅优选 Key/Free)"]
    FrontGroup --> Direct["DIRECT (备用直连)"]
    FrontGroup --> KeyNodes["Key / Free 优质前置跳板列表"]
```

---

## 2. 策略组成员分配规则

1. **`🛡️ Front前置` 与 `⚡ Fast自动选择`**：
   - 专为落地节点提供第一跳（Jump Host）中转能力。
   - **`🛡️ Front前置`**：首选项固定为 `⚡ Fast自动选择`（自动测优），其次 `DIRECT`；使用 `include-all-proxies: true` 配合 `filter: '^(?=.*([kK][eE][yY]|[fF][rR][eE][eE])).*$'`、`exclude-filter: '(?i)_lnd|🏠|⚡WARP'`、`exclude-type: 'http|socks5'` 仅纳入合格直连 Key / Free 前置节点。
   - **`⚡ Fast自动选择`**：`url-test` 自动测优，筛选条件与 `🛡️ Front前置` 一致，仅在 Key / Free 优质前置节点间测速选优。
   - **绝不允许落地节点充当跳板**：任何标记为 `_Lnd`、需前置的 `_USAI` / `_GOAI` 或带有 `dialer-proxy` 的真实落地节点严禁进入前置组（直连 USAI / GOAI 节点不属于此类）。
   - 未评出 Key 但 `probe_services.py` 选出了备用前置（测速未被淘汰的可前置节点，即实际用于验证落地节点的前置）时，`resolve_proxy_groups` 会仅把 `🛡️ Front前置` 与 `⚡ Fast自动选择` 实体化为备用前置池；再无则退守为可用直连节点或 `DIRECT`。
2. **`🟢 最优节点`、`✨️ 综合全通`、`✅ 解锁 AI` 与 `✅ 解锁 USAI`**：
   - `🟢 最优节点`：隐藏的 `fallback` 故障转移组，按 `✅ 解锁 USAI` → `✨️ 综合全通` → `✅ 解锁 AI` → `🚀 自动选择` 顺序自动顺延切换与恢复，作为 `🌏️ 节点选择` 与 `🔀 AI 服务` 的首选默认项。
   - `✨️ 综合全通`：通过 `filter: '^(?=.*✨\uFE0F?).*$'` 仅纳入带 `✨️` 综合全通徽章的节点。
   - `✅ 解锁 AI`：通过 `filter: '^(?=.*❇\uFE0F?).*$'` 纳入所有带 `❇️`（AI 五平台全通）的节点，执行低延迟自动选优。
   - `✅ 解锁 USAI`：通过 `filter: '^(?=.*❇\uFE0F?)(?=.*✨\uFE0F?)(?=.*🇺🇸).*$'` 仅纳入同时具备 `❇️`、`✨️` 与 `🇺🇸` 的顶尖美国节点。
   - 若无可达节点，自动回落至 `🚀 自动选择`。
3. **`🎬 国际流媒体`（奈飞与迪士尼）**：
   - `🎬 国际流媒体`：首选 `🟢 最优节点`，并包含 `🎥 奈飞解锁`、`✨ 解锁Disney+`、`🔄 手动切换`、`DIRECT`，同时通过 `filter: '_(?:NF|D\+)(?:_|$|\[)'` 列出所有支持奈飞或迪士尼解锁的节点，支持选组或直接点选单节点。
   - `🎥 奈飞解锁`：通过 `filter: '_NF(?:_|$|\[)'` 纳入带 `_NF` 的节点，针对 `https://www.netflix.com/title/81280792` 自动测优。
   - `✨ 解锁Disney+`：通过 `filter: '_D\+(?:_|$|\[)'` 纳入带 `_D+` 的节点，针对 `https://www.disneyplus.com` 自动测优。
4. **`🔒️ 落地节点`**：
   - 通过 `filter: '^(?!.*([kK][eE][yY]|[fF][rR][eE][eE]|[gG][oO](?![aA][iI])|[mM][iI][dD])).*$'` 纳入非 `Key` / `Free` / `Go`(非 `GOAI`) / `Mid` 的节点。
   - 只有链式落地注入 `dialer-proxy`；直连的 USAI / GOAI 与直连家宽节点进组但不注入。

---

## 3. 落地节点链式跳板注入 (Dialer-Proxy)

对于所有链式落地节点（`_Lnd` 或实测需前置的 `_USAI` / `_GOAI`；直连 `_USAI` / `_GOAI` 与直连家宽 `🏠` / `_ISP` 不注入），渲染器会自动设置链式前置字段：
- Clash/Mihomo 设置 `dialer-proxy`，sing-box 设置 `detour`，均指向 `🛡️ Front前置` 策略组（原有 `detour` 可能指向不存在的出站，一律先剥离再注入）；
- 若直连前置发生变动或测速后动态调度，落地节点统一通过 `🛡️ Front前置` 建立连接；
- 直连节点自动剔除任何 `dialer-proxy` / `detour` 属性，杜绝循环前置引用。
- 流水线汇总会核对最终保留前置与实测链路：唯一验证过的前置已淘汰时，该落地不导出，不能仅因配置语法合法就声称链路可用。
- 中国排在所有已知国家/地区之后，未知最后；同地区落地沉底。该顺序同时用于 JSON、YAML 与报告，默认仍保留原编号。

---

## 4. 国际流媒体分流规则注入

母版已有 `🎬 国际流媒体` 分流时原样使用；没有时渲染器补上标准流媒体规则（插在首条 TikTok/YouTube/OpenAI 规则前，没有则插在 `MATCH` 兜底前），其中 `RULE-SET` 只补母版 `rule-providers` 已定义的规则集：
```yaml
rules:
  # 国际流媒体专属域名与规则集
  - DOMAIN-SUFFIX,netflix.com,🎬 国际流媒体
  - DOMAIN-SUFFIX,netflix.net,🎬 国际流媒体
  - DOMAIN-SUFFIX,nflxso.net,🎬 国际流媒体
  - DOMAIN-SUFFIX,nflxext.com,🎬 国际流媒体
  - DOMAIN-SUFFIX,nflxvideo.net,🎬 国际流媒体
  - DOMAIN-SUFFIX,nflximg.net,🎬 国际流媒体
  - DOMAIN-SUFFIX,disneyplus.com,🎬 国际流媒体
  - DOMAIN-SUFFIX,bamgrid.com,🎬 国际流媒体
  - DOMAIN-SUFFIX,disney-plus.net,🎬 国际流媒体
  - DOMAIN-SUFFIX,spotify.com,🎬 国际流媒体
  - DOMAIN-SUFFIX,scdn.co,🎬 国际流媒体
  - RULE-SET,Netflix,🎬 国际流媒体
  - RULE-SET,DisneyPlus,🎬 国际流媒体
  - RULE-SET,Spotify,🎬 国际流媒体
  - RULE-SET,PrimeVideo,🎬 国际流媒体
  - RULE-SET,HBO,🎬 国际流媒体
```

Hulu 已包含在 `DisneyPlus`（v2fly `disney` 引入 `hulu`）中，Max 已包含在 `HBO` 中，不再单独设规则集。

### 远端规则集来源

- 分流统一使用 `RULE-SET`，不再混用内核 `GEOSITE` / `GEOIP`；DNS 的 `fake-ip-filter`、`nameserver-policy` 也用 `rule-set:` 引用同一批规则集。
- 域名与 IP 规则集来自 MetaCubeX/meta-rules-dat（https://github.com/MetaCubeX/meta-rules-dat），每日由 v2fly/domain-list-community 与 GeoIP 数据构建；mihomo 用 `@meta` 分支 `.mrs`，sing-box 用 `@sing` 分支的同名 `.srs`，标签沿用 `rule-providers` 名称。
- 广告规则集来自 217heidai/adblockfilters（https://github.com/217heidai/adblockfilters）`dist` 分支，合并 AdGuard、EasyList、EasyPrivacy、OISD、HaGeZi、AWAvenue 等，每 8 小时更新；mihomo 用 `adblockmihomo.mrs`，sing-box 用 `adblocksingbox.srs`。
- CDN 使用 jsDelivr 正式线路 `fastly.jsdelivr.net`，不用不保证可用的 `testingcf` 测试线路。
- 新增规则集时须有同源 `.srs`（见 `engine/render.py` 的 `SINGBOX_URL_REWRITES`），否则 sing-box 导出会跳过该分流并打印提示。
- 不使用 ACL4SSR 与 blackmatrix7/ios_rule_script：后者已归档，前者多数分类列表一两年未更新。Karing 路由组里的 `geosite:`/`geoip:` 与母版同源同名；`acl:` 列表按用途对应到母版规则集（如 `acl:BanAD` → `AdBlock`、`acl:ChinaDomain` → `cn`、`acl:ProxyGFWlist` → `gfw`）。

---

## 5. 母版维护与原文渲染

- **母版位置**：技能母版 `templates/template.yaml`（基于 Mihomo 官方最新 `include-all-proxies` + `filter` / `exclude-filter` / `exclude-type` 动态策略组与 `.mrs` 二进制规则集写法），用户可直接手动修改；`--template` 可临时指定其它母版。
- **原文渲染**：导出时只替换母版中的 `proxies`（以及无 Key 需实体化回落池或传统静态母版时的 `proxy-groups`），其余段落的注释、空行、缩进与顺序逐字保留。动态母版在保留动态 `proxy-groups` 时，其 `proxy-groups` 原文与注释也逐字保留；传统静态母版中 `proxy-groups: []` 会被脚本生成的 16 个标准策略组覆盖。
- **手动改母版的约定**：自定义规则按现有写法一行一条 `- 类型,内容,策略`，指向脚本生成的策略组、`DIRECT`/`REJECT` 等内置策略；`RULE-SET` 引用的名称须在 `rule-providers` 中定义。兼容 UTF-8 BOM 与 CRLF。
- **测试前校验**：`probe_services.py`（指定 `--output` 时）与 `probe_singbox.py` 在测试开始前先解析母版，YAML 语法错误报出行列号，规则指向不存在的策略组、缺少策略或引用未定义规则集时列出全部问题并退出，不会等整轮测试结束才失败。导出时再按实际节点与策略组复查一次。
- **一致性保证**：原文渲染结果必须解析回与目标配置完全一致；母版写法无法逐行保留时（如 `rules` 写成单行流式列表）改为整体输出并打印提示，不静默丢失格式。多个策略组共用节点列表时逐组展开，不输出 `&id001` 锚点。

## 6. 语法校验与导出验证

输出文件采用 UTF-8 编码无 BOM，导出后可通过以下命令进行语法和配置验证（母版分流全部走远端规则集，不依赖 GeoSite/GeoIP 数据库，`-d` 用任意空目录即可）：
```bash
mihomo -t -d <数据目录> -f <导出的配置.yaml>
```
确保无孤立策略组、无循环引用、无无效节点名。
