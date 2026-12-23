# CS2 Demo 对标诊断 MCP 插件

> 把毕业论文里的「CS2 Demo 对标诊断智能体」做成真正能用的工具：一个 MCP stdio Server，也是一枚可接入 [DeepSeek Harness (DSH)](https://github.com/deepseek-ai/DeepSeek-Harness) 的本地插件。

**非商业源码公开项目** · 许可证：[PolyForm Noncommercial License 1.0.0](./LICENSE)（允许个人学习、研究、实验等非商业用途；商业使用需另行获得作者许可）。

> 说明：这里的「模型」不是新训练或微调的权重模型，而是 **DeepSeek API 驱动的 LLM 工具调用智能体 + 11 个可溯源的 Demo 分析技能**。MCP 层把技能暴露给任意 MCP 客户端，DSH 层负责配置与注册。

---

## 它能做什么

输入本地 `.dem` 文件，让 AI 助手基于真实解析数据回答关于比赛表现的问题，而不靠“凭感觉”：

- 「我这场对枪打得怎么样？AWP 行不行？」
- 「我的道具用得够不够，闪光有没有效果？」
- 「经济怎么崩的，强起值不值？」
- 「我是不是总被先手，架枪距离是否合适？」
- 「我残局行不行？」

### 11 个工具

| 工具 | 用途 |
| --- | --- |
| `list_demos` | 列出可用 `.dem`、地图、大小与缓存状态 |
| `load_demo` | 加载并校验 Demo，返回地图、回合与玩家列表 |
| `duel_stats` | 对枪：K/D、KPR、ADR、爆头率、首杀首死、AWP 占比 |
| `utility_usage` | 道具使用量、有效致盲与平均致盲时长 |
| `utility_pressure` | 逐回合投向炸弹点关键区域的道具数与占比 |
| `position_heatmap` | 站位热力图与密度最高的坐标簇 |
| `exposure_rate` | 曝光率 / 被先手比例，按交战距离分档 |
| `pro_baseline` | 与职业基线对照（需自备基线文件） |
| `economy_timeline` | 经济曲线、购买类型与各类型回合胜率 |
| `buy_decision_eval` | 个人购买花费与队伍中位数对比 |
| `clutch_analysis` | 1vN 残局次数、残局击杀与胜率 |

所有工具返回统一 JSON 结构：`{status, skill, params, data, evidence, warnings, meta}`。其中 `evidence` 保留回合号、事件类型、引用技能与原始数据片段，方便回溯核对。

## 架构

```
用户问题
   │
   ▼
DSH 对话 / 其他 MCP 客户端
   │  mcp__cs2demo__<tool>
   ▼
@deepseek-ai/dsh-mcp-client（stdio）
   │
   ▼
runtime/launcher.py ──► cs2agent/mcp_server.py
                            │
                            ├── awpy 解析 .dem → parquet 缓存
                            └── 11 个诊断技能 → 统一 JSON + evidence
```

## 目录结构

```
cs2-demo-mcp/
├── package.json            # DSH bundle 清单（含 engines.dsh、展示元数据导出）
├── cordis.patch.yml        # 挂载 @deepseek-ai/dsh-mcp-client（需改成自己机器的路径）
├── icon.svg / locale/      # 插件管理器展示资源
├── docs/DETAIL.md          # 插件详情页
├── runtime/launcher.py     # stdio 启动器：补齐 pywin32 扩展 + 配置路径
├── cs2agent/               # 核心技能、解析缓存、MCP Server 源码
├── config.example.yml      # 本机路径配置示例
├── requirements.txt        # Python 依赖（CPython 3.13 / Windows 验证）
├── tools/verify_stdio.py   # 官方 MCP SDK 协议级验证脚本
└── tools/smoke_launcher.py # 无命名管道的启动冒烟测试
```

## 环境要求

- **Python 3.13**（依赖含原生扩展，需与 Python 版本匹配；当前主要在 Windows 上验证）
- 本地 `.dem` 文件（不随仓库分发）
- 可写的数据目录，用于 parquet 缓存和输出
- 可选：`pro_baseline.json` 职业基线（不随仓库分发，见下文）

## 快速开始

### 1. 获取代码并安装依赖

```powershell
git clone https://github.com/qf-boucher/cs2-demo-mcp.git
cd cs2-demo-mcp
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

也可以使用离线依赖目录：把依赖安装到某个目录后，设置 `CS2AGENT_PYDEPS` 指向它（分号分隔多个目录）。启动器会自动补齐 Windows 下 `--target` 安装 pywin32 时缺失的 `pywintypes313.pyd`。

### 2. 直接以 MCP stdio Server 运行

```powershell
$env:DEMO_DIR = 'D:/cs2/demos'
$env:CS2AGENT_DATA_DIR = 'D:/cs2/cs2agent-data'
python -X utf8 -B runtime/launcher.py
```

这是一个 stdio 进程：启动后从 stdin 读取 MCP JSON-RPC，不要把诊断日志混入 stdout。也可以复制 `.env.example` 为 `.env` 并在其中填写路径；启动器会读取它（不提交 `.env`）。

### 3. 接入 DeepSeek Harness

1. 打开 `cordis.patch.yml`，按 `config.example.yml` 的说明改成**你本机的**路径：`command`（Python 解释器）、`args` 中的 `launcher.py` 路径、`cwd`（仓库目录）以及 `env`（`DEMO_DIR`、`CS2AGENT_DATA_DIR` 等）。Windows 路径建议用正斜杠。
2. 在 DSH 中把这个目录作为本地 bundle 安装（插件管理器 → 安装本地插件，选择仓库目录）。
3. 启用后，工具以 `mcp__cs2demo__<tool_name>` 形式出现在会话中。首次使用先调用 `mcp__cs2demo__list_demos` 查看可用 Demo，再用返回的 `file` 调用 `load_demo` 与各诊断技能。

> 仓库里的 `cordis.patch.yml` 使用占位符，直接安装会启动失败；请先完成第 1 步。插件本身不需要任何云端账号即可解析 Demo；只有让 LLM 自行决定调用工具时才需要客户端提供模型。

### 配置项

| 环境变量 | 说明 |
| --- | --- |
| `DEMO_DIR` | `.dem` 文件目录（建议显式设置） |
| `CS2AGENT_DATA_DIR` | parquet 缓存、图表与输出目录，默认 `<bundle>/data` |
| `CS2AGENT_PYDEPS` | 可选，离线 Python 依赖目录，分号分隔多个目录 |
| `CS2AGENT_ENV_FILE` | 可选，`.env` 文件路径 |
| `CS2AGENT_OWNER_NAME` | 可选，案例对象昵称；配置后「我 / 本人 / 我的」会解析为该玩家 |
| `CS2AGENT_OWNER_STEAMID` | 可选，案例对象 SteamID |
| `CS2AGENT_MAIN_DEMOS` | 可选，主实验 Demo 文件名，逗号分隔 |

## 验证

```powershell
# 官方 MCP SDK stdio 协议往返：initialize / tools/list / tools/call
python -X utf8 tools/verify_stdio.py

# 启动器与技能调用冒烟测试
python -X utf8 tools/smoke_launcher.py
```

`verify_stdio.py` 与 `smoke_launcher.py` 默认读取 `tools/local_env.json`（该文件不随仓库发布）；如果没有它，请通过上面的环境变量提供路径。

## 注意事项与限制

- 首次解析单个 Demo 通常需要数十秒（论文环境约 30–60 秒），之后走 parquet 缓存；`toolCallTimeoutMs` 建议不低于 `120000`。
- 仅统计本地 Demo 文件与本地基线，**不读取游戏内存、不修改游戏客户端**。
- 这是毕业论文的研究原型（v0.1.0），指标用于辅助复盘，不构成职业教练结论，也不保证对所有地图 / Demo 版本都适用。
- 不包含 `.dem`、缓存、数据、`.env` 或任何个人账号信息；`.gitignore` 已排除这些内容。
- 职业基线文件 `pro_baseline.json` 不在仓库内；如需 `pro_baseline` 工具，请自行把基线 JSON 放到 `<CS2AGENT_DATA_DIR>/baseline/pro_baseline.json`。论文里的基线由 ESTA 职业赛事数据派生，使用前请自行确认数据授权与署名要求。
- 涉及他人 Demo 与 API Key 时请先脱敏，不要把真实 `.env`、Demo 或缓存提交到公开仓库。

## 许可证

本项目采用 [PolyForm Noncommercial License 1.0.0](./LICENSE)。

- ✅ 个人学习、研究、实验、个人爱好项目等非商业用途
- ✅ 教育机构、公益组织、公共研究机构等非商业组织使用
- ✅ 在许可证条款下复制、修改和分发
- ❌ 未经作者许可的商业使用
- 商业授权请联系作者：[github.com/qf-boucher](https://github.com/qf-boucher)

这不是 OSI 认可的 open source 许可证，而是 source-available 的非商业许可证。完整条款以 [LICENSE](./LICENSE) 为准。

## 致谢

- [Model Context Protocol](https://modelcontextprotocol.io/) · [DeepSeek Harness](https://github.com/deepseek-ai/DeepSeek-Harness) · [awpy](https://github.com/pnxenopoulos/awpy)
- 感谢所有让 CS2 Demo 数据变得可读、可分析的开源工具与研究者。

---

如果这个小工具对你有帮助，欢迎点个 Star；也欢迎在 Issues 里交流 Demo 分析的思路。
