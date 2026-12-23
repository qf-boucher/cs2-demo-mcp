# CS2 Demo 对标诊断

将毕业论文中的 CS2 Demo 对标诊断智能体封装为 MCP Server，通过 stdio 接入 DeepSeek Harness。客户端工具名统一为 `mcp__cs2demo__*`。

## 能力

- 11 个 MCP 工具：`list_demos`、`load_demo`、`duel_stats`、`utility_usage`、`utility_pressure`、`position_heatmap`、`exposure_rate`、`pro_baseline`、`economy_timeline`、`buy_decision_eval`、`clutch_analysis`。
- 每个结果返回统一 JSON：`status`、`skill`、`params`、`data`、`evidence`、`warnings`、`meta`；`evidence` 含回合号 / 事件类型 / 引用技能 / 原始数据片段，便于溯源。
- 解析一次后缓存为 parquet，后续技能直接读缓存，避免重复解析 `.dem`。

## 用法

在对话中先让助手调用 `mcp__cs2demo__list_demos` 查看可用 Demo，再用返回的 `file` 调用 `load_demo` 与各诊断技能；例如「分析 `example.dem` 中 PlayerName 的对枪表现」。

## 前置条件与限制

- 需要本机 Python 3.13，以及 `requirements.txt` 中的依赖（`mcp`、`awpy`、`pandas`、`pyarrow` 等）；可选地通过 `cordis.patch.yml` 的 `CS2AGENT_PYDEPS` 指定离线依赖目录。
- 安装前请按 `config.example.yml` 把 `cordis.patch.yml` 里的占位路径改成自己的 Python、仓库、Demo 与数据目录。
- 本项目采用 PolyForm Noncommercial License 1.0.0，仅供非商业用途；完整条款见仓库根目录 `LICENSE`。
- 需要 `.dem` 文件目录（`DEMO_DIR`）；缓存与输出目录由 `CS2AGENT_DATA_DIR` 指定，首次解析单个 Demo 约需 30–60 秒。
- 仅做 Demo 证据统计与职业基线对照，不读取游戏内存、不修改游戏客户端；专业基线依赖本地 `pro_baseline.json`。
