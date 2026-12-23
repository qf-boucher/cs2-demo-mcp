"""MCP Server：把 11 个技能以 MCP 工具的形式暴露给任意 MCP 客户端。

运行方式（stdio）：
    python -m cs2agent.mcp_server

每个工具的 docstring 即语义描述，参数即输入契约；返回值统一为 JSON 字符串，
其中 evidence 字段承载“回合号 / 事件类型 / 引用技能 / 原始数据片段”四元证据。
"""
from __future__ import annotations

import json
from typing import Optional

from . import config  # noqa: F401  先加载项目内 .pydeps 依赖路径

from mcp.server.mcpserver import MCPServer

from .skills import call_skill

mcp = MCPServer("cs2-demo-diagnosis", version="0.1.0",
               description="CS2 Demo 对标诊断技能服务：解析真实 Demo 并输出可溯源的对枪/道具/站位/曝光/经济/残局指标")


def _j(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


@mcp.tool()
def list_demos(map: Optional[str] = None, limit: int = 20) -> str:
    """列出本地可用 CS2 Demo 的文件名、地图、大小与是否已解析缓存。
    用户没有指明具体文件时先调用它，再用返回的 file 作为其它技能的 demo 参数。"""
    return _j(call_skill("list_demos", {"map": map, "limit": limit}))


@mcp.tool()
def load_demo(demo: str, expect_map: Optional[str] = None) -> str:
    """加载并校验一个 Demo，返回地图、回合数、玩家列表与回合结果。
    expect_map 与真实地图不一致时返回 MAP_MISMATCH，应据此修正参数而不是继续分析。"""
    return _j(call_skill("load_demo", {"demo": demo, "expect_map": expect_map}))


@mcp.tool()
def duel_stats(demo: str, player: str, side: str = "all", half: str = "all",
               rounds: Optional[str] = None) -> str:
    """统计某玩家的对枪表现：击杀/死亡/助攻、K/D、KPR、ADR、爆头率、首杀与首死、
    AWP 击杀数及占比、被换掉击杀数。side 取 ct/t/all，half 取 1/2/all，
    rounds 形如 "1-12"。回答“我这场打得怎么样”“我 AWP 行不行”。"""
    return _j(call_skill("duel_stats", {"demo": demo, "player": player, "side": side,
                                        "half": half, "rounds": rounds}))


@mcp.tool()
def utility_usage(demo: str, player: str, side: str = "all", half: str = "all") -> str:
    """统计某玩家的道具使用：烟雾/闪光/燃烧弹/手雷/诱饵数量、每回合道具数、
    有效致盲次数与平均致盲时长。回答“我道具用得够不够、闪光有没有效果”。"""
    return _j(call_skill("utility_usage", {"demo": demo, "player": player,
                                           "side": side, "half": half}))


@mcp.tool()
def utility_pressure(demo: str, player: Optional[str] = None, radius: float = 700) -> str:
    """按真实下包坐标锚定 A/B 炸弹点，统计每回合投向炸弹点半径内的道具数与占比。
    回答“道具是否压在关键区域”。不传 player 则统计整队。"""
    return _j(call_skill("utility_pressure", {"demo": demo, "player": player, "radius": radius}))


@mcp.tool()
def position_heatmap(demo: str, player: str, side: str = "all", half: str = "all",
                     phase: str = "play", bins: int = 60) -> str:
    """生成玩家站位热力图并保存 PNG，返回世界坐标范围、网格参数与密度最高的
    5 个坐标簇。phase 取 play/freeze/all。回答“我一般站哪、守得是否太靠前”。"""
    return _j(call_skill("position_heatmap", {"demo": demo, "player": player, "side": side,
                                              "half": half, "phase": phase, "bins": bins}))


@mcp.tool()
def exposure_rate(demo: str, player: str, side: str = "all", half: str = "all") -> str:
    """计算曝光率：统计每次交火中“谁先命中”，得到玩家被先命中的比例，并按
    交战距离分档。回答“我是不是总被先手、我的架枪距离是否合适”。"""
    return _j(call_skill("exposure_rate", {"demo": demo, "player": player,
                                           "side": side, "half": half}))


@mcp.tool()
def pro_baseline(demo: str, player: str, metrics: Optional[str] = None,
                 side: str = "all") -> str:
    """把个人指标与职业基线比较，输出均值、分位数与 z 值。
    side 取 ct/t/all，决定对照的职业子分布：用户问 CT/T 时必须传 ct/t，未指定才用 all。
    metrics 可传逗号分隔的指标名列表以请求非默认指标。
    基线文件缺失时返回 BASELINE_MISSING，此时应降级为“仅个人表现描述”。"""
    return _j(call_skill("pro_baseline", {"demo": demo, "player": player,
                                         "metrics": metrics, "side": side}))


@mcp.tool()
def economy_timeline(demo: str, side: str = "all") -> str:
    """输出逐回合双方经济值与购买类型（pistol/eco/force/full），并给出各购买
    类型的回合胜率。回答“经济怎么崩的、强起值不值”。"""
    return _j(call_skill("economy_timeline", {"demo": demo, "side": side}))


@mcp.tool()
def buy_decision_eval(demo: str, player: str, side: str = "all") -> str:
    """用购买事件统计每人每回合花费，与该回合队伍中位数比较，识别强起与省购买
    回合。回答“我是不是经常乱花钱”。"""
    return _j(call_skill("buy_decision_eval", {"demo": demo, "player": player, "side": side}))


@mcp.tool()
def clutch_analysis(demo: str, player: str) -> str:
    """逐回合重放击杀判定 1vN 残局，统计残局次数、残局击杀与胜率。
    回答“我残局行不行”。"""
    return _j(call_skill("clutch_analysis", {"demo": demo, "player": player}))


if __name__ == "__main__":
    mcp.run()
