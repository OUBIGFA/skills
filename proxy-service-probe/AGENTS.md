# proxy-service-probe 工作约定

## 验证命令

- 全量测试（项目未安装 pytest，用 unittest）：`PYTHONIOENCODING=utf-8 python -m unittest discover -s tests`
- 单个文件：`PYTHONIOENCODING=utf-8 python -m unittest tests.test_engine_flow`
- 静态检查未定义名称等迁移遗漏：`cd scripts && python -m pyflakes engine core`
- 单测不访问外网；涉及网络行为的用例在 `127.0.0.1` 起本地服务，或经 `engine.flow.Probes` 注入模拟函数。

## 模块职责

- `scripts/engine/`：检测流水线（2026-11 重写，设计见 `docs/superpowers/specs/2026-11-22-probe-pipeline-rewrite-design.md`）。
  - `flow.py` 编排；`liveness.py` 门禁与采样；`egress.py` 出口与属地；`services.py` AI/流媒体/WAF；`browser.py` 常驻浏览器；`speed.py` 测速与 Profile；`scheduler.py` 双线调度；`kernels.py` mihomo / sing-box 适配。
  - `verdict.py` 是全流程唯一的徽章来源；`naming.py` 负责规范名的格式化与解析（`format_name(parse_name(x)) == x`）、编号与排序；`render.py` 从徽章构造策略组并按母版原文渲染。
- `scripts/core/`：输入侧与数据源（订阅解析、FoFa/Quake/Gist、合流、信誉取数、TLS 指纹请求）。
- `scripts/` 根目录的 `probe.py`、`recheck.py`、`rename.py`、`sort_nodes.py`、`latency_arbiter.py`、`make_profile.py` 是用户点名时才用的独立工具（城市级测绘、离线整理），与主流水线分开维护。

## 约定

- 徽章规则改动只改 `engine/verdict.py`，并在 `tests/test_engine_verdict.py` 补用例；命名语法改动必须保持往返测试通过。
- 外部站点判据（Netflix、Disney+、Gemini、Sentinel）变化时，先用本机直连实测确认响应，再改 `engine/services.py` 的 `classify_*` 纯函数。
- 临时文件放 `_temp/<任务>/`（已被 `.gitignore` 排除）。
