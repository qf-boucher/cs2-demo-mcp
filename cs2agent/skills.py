"""技能层：11 个技能的契约、实现与注册表。

每个技能统一返回：
{
  "status": "ok" | "error",
  "skill": name, "params": {...}, "data": {...},
  "evidence": [{"round_num","event_type","skill","raw"}...],
  "warnings": [...], "meta": {...}
}

契约（语义描述/输入/输出/前置条件/可组合性）见 SKILL_SPECS，MCP Server 与 Agent 均据此生成工具定义。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# 同 parser.py：config 必须早于 pandas，否则 pandas 初始化时看不到 .pydeps 里的 pyarrow，
# 首次读 parquet 会抛 ArrowKeyError。
from . import config  # noqa: E402  isort:skip

import pandas as pd  # noqa: E402

from .parser import DemoError, get_handle, list_demo_files  # noqa: E402

# --------------------------------------------------------------------------- #
# 契约定义
# --------------------------------------------------------------------------- #


@dataclass
class SkillSpec:
    name: str
    summary: str                     # 一句话语义描述（供语义检索）
    description: str                 # 详细说明，供模型判断何时调用
    params: dict[str, str]           # 参数名 -> 说明
    required: list[str]
    returns: str
    preconditions: list[str]
    composability: str               # 可与哪些技能组合、如何组合
    tags: list[str] = field(default_factory=list)


SKILL_SPECS: list[SkillSpec] = [
    SkillSpec(
        "list_demos",
        "列出本地可用 Demo 及地图、大小、是否已解析缓存",
        "在用户只说“我的 Demo”“最近那把”而未给出文件名时调用，用于让用户选择或让 Agent 自行挑选；也是所有后续技能的前置步骤。",
        {"map": "可选，只看某张地图，如 inferno", "limit": "可选，最多返回条数"},
        [],
        "demos[]：file/map/size_bytes/modified/match_id/cached",
        ["Demo 目录可访问"],
        "输出可直接作为 load_demo 的 demo 参数；配合 map 参数可在多 Demo 中筛出候选。",
        ["入口", "元数据"],
    ),
    SkillSpec(
        "load_demo",
        "加载并校验指定 Demo，返回地图、回合数、玩家与阵营信息",
        "在任何分析技能之前调用，确认文件存在、地图与用户描述一致、Demo 可解析；地图不符或文件异常时返回明确错误码，供 Agent 纠正参数。",
        {"demo": "Demo 文件名或绝对路径", "expect_map": "可选，期望地图；不一致则报 MAP_MISMATCH"},
        ["demo"],
        "meta{demo,map,tick_rate,n_rounds} + players[] + rounds[]",
        ["文件存在且为 .dem", "可被 awpy 解析"],
        "成功后可用返回的 players 纠正玩家名，用 rounds 约束后续技能的回合区间。",
        ["入口", "校验"],
    ),
    SkillSpec(
        "duel_stats",
        "统计玩家对枪数据：击杀/死亡/助攻、ADR、爆头率、首杀、AWP 击杀、被换掉率",
        "回答“我这场打得怎么样”“我 AWP 行不行”这类对枪层面的问题；可按阵营、半场、回合区间切片。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all",
         "half": "1/2/all", "rounds": "形如 1-12 的区间"},
        ["demo", "player"],
        "summary{...} + per_round[] + by_weapon[]",
        ["Demo 已可解析", "玩家名可在 Demo 中唯一解析"],
        "结果中的 opening_deaths、awp 指标可作为条件分支的输入，决定是否继续调用 exposure_rate 或 position_heatmap。",
        ["对枪", "核心"],
    ),
    SkillSpec(
        "utility_usage",
        "统计玩家道具使用：各类投掷数、有效致盲次数与时长、燃烧弹与烟雾落点",
        "回答“我道具用得够不够”“闪光有没有效果”；给出每人每回合平均道具数，用于和基准比较。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all", "half": "1/2/all"},
        ["demo", "player"],
        "summary{smoke,flash,he,molly,decoy,effective_flash,avg_blind_s} + per_round[]",
        ["blinds/grenades/smokes/fires 数据集可用"],
        "输出可喂给 utility_pressure 判断“道具是否投在关键区域”，也可与 duel_stats 联合解释“道具不足导致对枪吃亏”。",
        ["道具", "核心"],
    ),
    SkillSpec(
        "utility_pressure",
        "按炸弹点计算道具压制强度：每回合投向 A/B 点半径内的道具数与致盲数",
        "回答“我防守时道具有没有压住关键区域”；区域锚点由本 Demo 真实下包坐标计算，不依赖人工标注。",
        {"demo": "Demo 文件名或路径", "player": "可选，仅统计该玩家", "radius": "半径（游戏单位），默认 700"},
        ["demo"],
        "per_round[] + summary{a_site_util_p90,b_site_util_p90,...} + anchors{a_site_xy,b_site_xy}",
        ["bomb 数据集含下包坐标", "grenades 含落点"],
        "与 utility_usage 联合可区分“道具数量够但都投在无效区域”的情况。",
        ["道具", "空间"],
    ),
    SkillSpec(
        "position_heatmap",
        "生成玩家站位热力图（网格密度 PNG；有官方雷达底图时自动叠加），支持阵营/半场/回合过滤",
        "回答“我一般站哪”“我守 A 是不是太靠前”；同时给出密度最高的若干坐标簇，供人工核对。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all",
         "half": "1/2/all", "phase": "freeze/play/all", "bins": "网格边长，默认 60"},
        ["demo", "player"],
        "top_cells[] + figure_path + radar_overlay/basemap + samples/extent/bins（颜色=每 16 tick 采样一帧的存活帧密度）",
        ["ticks 数据集可用", "玩家在该切片内有存活帧"],
        "热区坐标可作为 utility_pressure / exposure_rate 的空间解释；与 pro_baseline 对比可判断站位偏离。",
        ["空间", "可视化", "核心"],
    ),
    SkillSpec(
        "exposure_rate",
        "计算曝光率：交火中“先被打中”的比例，并按距离分档",
        "回答“我是不是总被先手”“我架枪距离是否合适”；曝光率高说明站位或预瞄暴露，需结合热力图看具体位置。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all", "half": "1/2/all"},
        ["demo", "player"],
        "summary{engagements,first_hit_against,exposure_rate} + by_distance[] + evidence[]",
        ["damages 数据集含 attacker/victim 与 tick"],
        "结果可触发 position_heatmap（看站位）与 pro_baseline（看偏离程度），是条件分支的典型触发点。",
        ["对枪", "核心"],
    ),
    SkillSpec(
        "pro_baseline",
        "把个人指标与职业基线比较，输出分位数与差距",
        "在拿到个人指标后调用，回答“我这个水平和职业比差多少”；若基线文件缺失必须报错而非编造数字。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all（按用户口径选择职业子分布）",
         "metrics": "可选，指标名列表"},
        ["demo", "player"],
        "rows[{metric,player_value,baseline_mean,baseline_p50,z,percentile,higher_is_better}] + scope + missing[] + baseline_meta",
        ["存在 data/baseline/pro_baseline.json", "个人指标可计算"],
        "依赖 duel_stats/utility_usage 的指标口径；基线缺失时 Agent 应降级为“仅描述个人表现”。",
        ["对标", "核心"],
    ),
    SkillSpec(
        "economy_timeline",
        "输出逐回合双方经济与购买类型，并统计各购买类型的回合胜率",
        "回答“我这把经济怎么崩的”“强起值不值”；用于把对枪问题追溯到经济决策。",
        {"demo": "Demo 文件名或路径", "side": "ct/t/all"},
        ["demo"],
        "per_round[] + winrate_by_buy_type[]",
        ["round_economy 数据集可用"],
        "经济结论可与 buy_decision_eval 组合，判断是“整体穷”还是“个人乱买”。",
        ["经济", "扩展"],
    ),
    SkillSpec(
        "buy_decision_eval",
        "评估个人购买与队伍经济的匹配度，识别强起/省购买回合",
        "回答“我是不是经常乱花钱”；用 item_events 的 cost 汇总每人每回合花费，与队伍中位数比较。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID", "side": "ct/t/all"},
        ["demo", "player"],
        "summary{mismatch_rounds,forced_buy_rounds,save_rounds} + per_round[]",
        ["item_events 含 cost 与 steamid"],
        "与 economy_timeline 联用可解释“为什么下一回合没钱买狙”。",
        ["经济", "扩展"],
    ),
    SkillSpec(
        "clutch_analysis",
        "识别 1vN 残局，统计残局击杀数与胜率",
        "回答“我残局行不行”；通过逐回合击杀重放计算存活人数，判定玩家是否处于 1vN。",
        {"demo": "Demo 文件名或路径", "player": "玩家昵称或 SteamID"},
        ["demo", "player"],
        "clutches[] + summary{count,win_rate,kills_in_clutch}",
        ["kills 与回合边界可用"],
        "残局结论可与 position_heatmap 组合看残局站位习惯。",
        ["残局", "扩展"],
    ),
]

SPEC_BY_NAME = {s.name: s for s in SKILL_SPECS}


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #


def _i64(s):
    """把可能含 NA 的 SteamID 列安全转成 int64（NA→0）。"""
    ser = pd.Series(s)
    if str(ser.dtype).startswith("Int") or str(ser.dtype).startswith("int"):
        return ser.fillna(0).astype("int64")
    return pd.to_numeric(ser, errors="coerce").fillna(0).astype("int64")



def _ev(round_num: Any, event_type: str, skill: str, raw: dict) -> dict:
    return {"round_num": int(round_num) if pd.notna(round_num) else None,
            "event_type": event_type, "skill": skill,
            "raw": {k: (v.item() if hasattr(v, "item") else v) for k, v in raw.items()}}


def _rounds_in(handle, rounds: str | None, half: str | None) -> list[int]:
    all_r = sorted(handle.rounds()["round_num"].astype(int).tolist())
    if rounds:
        try:
            a, b = [int(x) for x in str(rounds).replace("~", "-").split("-")]
        except Exception:
            raise DemoError("BAD_ROUNDS", f"回合区间格式应为 1-12，收到：{rounds}")
        all_r = [r for r in all_r if a <= r <= b]
    if half and str(half) != "all":
        h = int(half)
        all_r = [r for r in all_r if (r <= 12) == (h == 1)]
    if not all_r:
        raise DemoError("EMPTY_SELECTION", "按给定回合/半场条件筛完后没有任何回合")
    return all_r


def _side_map(handle) -> pd.DataFrame:
    sb = handle.side_by_round().copy()
    sb["side_code"] = sb["side"].astype(str).str.lower().map(
        lambda s: "ct" if s.startswith("coun") else ("t" if s.startswith("terr") else None))
    return sb


def _player_rounds(handle, steamid: int, rounds: list[int], side: str | None) -> list[int]:
    sb = _side_map(handle)
    sub = sb[(sb["steamid"].pipe(_i64) == int(steamid)) & (sb["round_num"].isin(rounds))]
    if side and side != "all":
        sub = sub[sub["side_code"] == str(side).lower()]
    return sorted(sub["round_num"].unique().tolist())


def _time_filter_rounds(handle, df: pd.DataFrame, rounds: list[int]) -> pd.DataFrame:
    rb = handle.rounds()
    m = rb.set_index("round_num")
    lo = m.loc[rounds, "start_tick"].min()
    hi = m.loc[rounds, "end_tick"].max()
    return df[(df["tick"] >= lo) & (df["tick"] <= hi)]


def _combat_event_masks(k: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """击杀/死亡的有效事件掩码。

    - 击杀：仅对敌击杀；排除世界伤害/自杀（weapon=world 或 attacker==victim）与队友击杀。
    - 死亡：排除世界伤害/自杀与队友击杀，但保留炸弹爆炸等 attacker 为空、victim 明确的死亡。
    与 awpy 原生 stats 的 enemy kills 口径一致；回合归属仍由 _attach_round 完成。
    """
    a = k["attacker_steamid"].pipe(_i64)
    v = k["victim_steamid"].pipe(_i64)
    world = k["weapon"].astype(str).str.strip().str.lower().eq("world")
    aside = k["attacker_side"].astype(str).str.strip().str.lower().str[:4]
    vside = k["victim_side"].astype(str).str.strip().str.lower().str[:4]
    same_side = aside.isin(["coun", "terr"]) & (aside == vside)
    enemy_kill = (~world) & (a > 0) & (v > 0) & (a != v) & ~same_side
    death_ok = (~world) & (v > 0) & ((a == 0) | ((a != v) & ~same_side))
    return enemy_kill, death_ok


def _attach_round(handle, df: pd.DataFrame) -> pd.DataFrame:
    """把 tick 映射到 round_num（向量化）。"""
    rb = handle.rounds().sort_values("start_tick").reset_index(drop=True)
    ticks = df["tick"].to_numpy()
    starts = rb["start_tick"].to_numpy()
    nums = rb["round_num"].to_numpy()
    import numpy as _np
    idx = _np.searchsorted(starts, ticks, side="right") - 1
    idx = idx.clip(0, len(starts) - 1)
    out = df.copy()
    rn = nums[idx].astype(object)
    rn[(ticks < starts[0]) | (ticks > rb["end_tick"].to_numpy()[-1])] = -1
    out["round_num"] = rn
    return out


def _wrap(fn: Callable, name: str, params: dict) -> dict:
    t0 = time.time()
    try:
        data, ev, warn = fn()
        return {"status": "ok", "skill": name, "params": params, "data": data,
                "evidence": ev[:40], "warnings": warn,
                "meta": {"elapsed_ms": int((time.time() - t0) * 1000)}}
    except DemoError as e:
        out = e.to_dict()
        out.update({"skill": name, "params": params})
        return out
    except Exception as e:  # 保底，避免 MCP 侧直接崩
        return {"status": "error", "skill": name, "params": params,
                "error": {"code": "INTERNAL", "message": f"{type(e).__name__}: {e}"}}


# --------------------------------------------------------------------------- #
# 技能实现
# --------------------------------------------------------------------------- #

def skill_list_demos(params: dict) -> dict:
    def run():
        demos = list_demo_files()
        want = params.get("map")
        if want:
            demos = [d for d in demos if (d["map_hint"] or "") == str(want).lower()]
        limit = int(params.get("limit") or 20)
        if not demos:
            raise DemoError("NO_DEMO", f"Demo 目录下没有匹配的 .dem 文件（map={want}）")
        return ({"count": len(demos), "demos": demos[:limit]}, [], [])
    return _wrap(run, "list_demos", params)


def skill_load_demo(params: dict) -> dict:
    def run():
        demo = params.get("demo")
        if not demo:
            raise DemoError("DEMO_REQUIRED", "未指定 Demo，请先调用 list_demos 让用户选择")
        h = get_handle(_resolve_path(demo))
        meta = h.meta()
        expect = params.get("expect_map")
        if expect and str(expect).lower() not in str(meta["map"]).lower():
            raise DemoError("MAP_MISMATCH",
                            f"Demo 实际地图是 {meta['map']}，与期望的 {expect} 不符",
                            {"actual_map": meta["map"], "expect_map": expect})
        players = h.players()[["steamid", "name", "side"]].to_dict("records")
        rounds = h.rounds()[["round_num", "winner_side", "reason_name"]].to_dict("records")
        # 半场实际阵营：players[].side 是 Demo 结束时的阵营（不一定是开局阵营），
        # 用 side_by_round 汇总出每名玩家上半场/下半场实际打的阵营，避免模型把结束阵营当开局阵营。
        sb = h.side_by_round()
        side_by_half = []
        for _, pl in h.players().iterrows():
            sub = sb[sb["steamid"].pipe(_i64) == int(pl["steamid"])]
            if sub.empty:
                continue
            h1 = sub[sub["round_num"] <= 12]["side"].mode()
            h2 = sub[sub["round_num"] > 12]["side"].mode()
            side_by_half.append({
                "name": str(pl["name"]), "steamid": int(pl["steamid"]),
                "first_half": str(h1.iloc[0]) if len(h1) else None,
                "second_half": str(h2.iloc[0]) if len(h2) else None,
            })
        by_side = {}
        for r in rounds:
            by_side[r["winner_side"]] = by_side.get(r["winner_side"], 0) + 1
        by_half = {"first": {}, "second": {}}
        for r in rounds:
            key = "first" if int(r["round_num"]) <= 12 else "second"
            by_half[key][r["winner_side"]] = by_half[key].get(r["winner_side"], 0) + 1
        return ({"meta": meta, "players": players, "rounds": rounds,
                 "rounds_available": [int(r["round_num"]) for r in rounds],
                 "side_by_half": side_by_half,
                 "winner_counts": by_side, "winner_counts_by_half": by_half,
                 "side_note": "players[].side 是 Demo 结束时的阵营，不一定是开局阵营；各玩家实际打的半场阵营见 side_by_half。winner_counts 按 winner_side 统计整场胜场，winner_counts_by_half 中 first=回合1-12、second=回合13以后。"}, [], [])
    return _wrap(run, "load_demo", params)


def _resolve_path(demo: str) -> Path:
    p = Path(str(demo))
    if p.exists():
        return p
    cand = Path(config.DEMO_DIR) / str(demo)
    if cand.exists():
        return cand
    # 允许用 match_id 或部分文件名
    for f in Path(config.DEMO_DIR).glob("*.dem"):
        if str(demo).lower() in f.name.lower():
            return f
    raise DemoError("DEMO_NOT_FOUND", f"找不到 Demo：{demo}")


def _ctx(params: dict, need_player: bool = True):
    demo = params.get("demo")
    if not demo:
        raise DemoError("DEMO_REQUIRED", "未指定 Demo；请先调用 load_demo 或 list_demos")
    h = get_handle(_resolve_path(demo))
    p = None
    if need_player:
        p = h.resolve_player(params.get("player", ""))
        p["steamid"] = int(p["steamid"])
    side = str(params.get("side") or "all").lower()
    rounds = _rounds_in(h, params.get("rounds"), params.get("half"))
    pr = _player_rounds(h, p["steamid"], rounds, side) if p else rounds
    if p and not pr:
        raise DemoError("EMPTY_SELECTION",
                        f"玩家 {p['name']} 在指定阵营/半场/回合内没有出场",
                        {"side": side, "rounds": f"{rounds[0]}-{rounds[-1]}"})
    return h, p, side, rounds, pr


def skill_duel_stats(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        sid = p["steamid"]
        kills = _attach_round(h, h.dataset("kills"))
        dmg = _attach_round(h, h.dataset("damages"))
        # 与 awpy stats 对齐：kills 只算对敌击杀，排除 world 自杀/队友击杀；deaths 同口径但保留炸弹等 world 死亡
        k = kills[kills["round_num"].isin(pr)]
        kdmg = dmg[dmg["round_num"].isin(pr)]
        kill_mask, death_mask = _combat_event_masks(k)
        k_valid = k[kill_mask]
        k_deaths = k[death_mask]
        as_k = k_valid[k_valid["attacker_steamid"].pipe(_i64) == sid]
        as_d = k_deaths[k_deaths["victim_steamid"].pipe(_i64) == sid]
        as_a = k_valid[k_valid["assister_steamid"].fillna(0).pipe(_i64) == sid]
        dealt = kdmg[kdmg["attacker_steamid"].pipe(_i64) == sid]["dmg_health"].sum()
        # 首杀/首死：只取每回合第一记对敌击杀（跳过世界自杀与队友击杀）
        firsts = k_valid.sort_values("tick").groupby("round_num").first().reset_index()
        open_k = firsts[firsts["attacker_steamid"].pipe(_i64) == sid]
        open_d = firsts[firsts["victim_steamid"].pipe(_i64) == sid]
        awp = as_k[as_k["weapon"].astype(str).str.lower().str.contains("awp")]
        trades = as_k[as_k["is_trade"].astype(bool)] if "is_trade" in as_k else as_k.iloc[0:0]
        n = len(pr)
        summary = {
            "rounds": n, "kills": int(len(as_k)), "deaths": int(len(as_d)), "assists": int(len(as_a)),
            "kd": round(len(as_k) / max(1, len(as_d)), 2),
            "kpr": round(len(as_k) / max(1, n), 2),
            "adr": round(float(dealt) / max(1, n), 1),
            "hs_rate": round(float(as_k["headshot"].astype(bool).mean()) if len(as_k) else 0.0, 3),
            "opening_kills": int(len(open_k)), "opening_deaths": int(len(open_d)),
            "opening_diff": int(len(open_k) - len(open_d)),
            "awp_kills": int(len(awp)),
            "awp_kill_share": round(len(awp) / max(1, len(as_k)), 3),
            "trade_kills": int(len(trades)),
            "player": p["name"], "steamid": sid, "side": side,
        }
        per_round = []
        for r in pr:
            kr = k_valid[k_valid["round_num"] == r]
            rd = k_deaths[k_deaths["round_num"] == r]
            per_round.append({
                "round_num": int(r),
                "kills": int((kr["attacker_steamid"].pipe(_i64) == sid).sum()),
                "deaths": int((rd["victim_steamid"].pipe(_i64) == sid).sum()),
                "damage": int(kdmg[(kdmg["round_num"] == r) & (kdmg["attacker_steamid"].pipe(_i64) == sid)]["dmg_health"].sum()),
                "opening": bool(((firsts["round_num"] == r) & (firsts["attacker_steamid"].pipe(_i64) == sid)).any()),
            })
        by_weapon = (as_k["weapon"].astype(str).value_counts().head(8).to_dict())
        ev = []
        for _, row in pd.concat([open_k.head(6), awp.head(6)]).drop_duplicates(subset=["tick"]).iterrows():
            ev.append(_ev(row["round_num"], "kill", "duel_stats",
                          {"tick": int(row["tick"]), "attacker": row["attacker_name"],
                           "victim": row["victim_name"], "weapon": row["weapon"],
                           "headshot": bool(row["headshot"])}))
        warn = []
        if len(pr) < 8:
            warn.append(f"仅 {len(pr)} 个回合，指标波动较大，结论需谨慎")
        return ({"summary": summary, "per_round": per_round, "by_weapon": by_weapon},
                ev, warn)
    return _wrap(run, "duel_stats", params)


def skill_utility_usage(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        sid = p["steamid"]
        g = _attach_round(h, h.dataset("grenades"))
        g = g[g["round_num"].isin(pr)]
        gu = g.drop_duplicates(subset=["entity_id", "entity_serial"])
        mine = gu[gu["thrower_steamid"].pipe(_i64) == sid]
        tstat = mine["type"].astype(str).str.lower().value_counts().to_dict()
        blinds = _attach_round(h, h.dataset("blinds"))
        blinds = blinds[blinds["round_num"].isin(pr)]
        eff = blinds[(blinds["attacker_steamid"].pipe(_i64) == sid)
                     & (blinds["duration"].astype(float) > 0.2)
                     & (blinds["attacker_side"].astype(str) != blinds["victim_side"].astype(str))]
        sm = h.dataset("smokes"); sm = sm[sm["thrower_steamid"].pipe(_i64) == sid]
        fi = h.dataset("fires"); fi = fi[fi["thrower_steamid"].pipe(_i64) == sid]
        n = len(pr)
        summary = {
            "player": p["name"], "rounds": n,
            "smoke": int(sum(v for k2, v in tstat.items() if "smoke" in k2)),
            "flash": int(sum(v for k2, v in tstat.items() if "flash" in k2)),
            "he": int(sum(v for k2, v in tstat.items() if "he" in k2 or "grenade" == k2)),
            "molly": int(sum(v for k2, v in tstat.items() if "molotov" in k2 or "incendiary" in k2)),
            "decoy": int(sum(v for k2, v in tstat.items() if "decoy" in k2)),
            "effective_flashes": int(len(eff)),
            "avg_blind_s": round(float(eff["duration"].mean()) if len(eff) else 0.0, 2),
            "blinds_per_flash": round(len(eff) / max(1, summary_flash(tstat)), 2),  # 每颗闪光的平均致盲人数，可 >1
            "smoke_deployed": int(len(sm)),
            "molly_deployed": int(len(fi)),
        }
        summary["util_per_round"] = round(sum([summary["smoke"], summary["flash"], summary["he"],
                                              summary["molly"], summary["decoy"]]) / max(1, n), 2)
        per_round = []
        for r in pr:
            gr = mine[mine["round_num"] == r]
            tr = gr["type"].astype(str).str.lower().value_counts().to_dict()
            per_round.append({"round_num": int(r),
                              "total": int(len(gr)),
                              "types": {str(k2): int(v) for k2, v in tr.items()}})
        ev = []
        for _, row in eff.head(10).iterrows():
            ev.append(_ev(row["round_num"], "flash_blind", "utility_usage",
                          {"tick": int(row["tick"]), "victim": row["victim_name"],
                           "duration": round(float(row["duration"]), 2)}))
        warn = []
        if summary["smoke"] + summary["flash"] + summary["he"] == 0:
            warn.append("该切片内没有道具投掷记录，可能筛选过严或 Demo 数据缺失")
        return ({"summary": summary, "per_round": per_round, "types_raw": tstat}, ev, warn)
    return _wrap(run, "utility_usage", params)


def summary_flash(tstat: dict) -> int:
    return int(sum(v for k2, v in tstat.items() if "flash" in k2))


def skill_utility_pressure(params: dict) -> dict:
    def run():
        demo = params.get("demo")
        if not demo:
            raise DemoError("DEMO_REQUIRED", "未指定 Demo")
        h = get_handle(_resolve_path(demo))
        radius = float(params.get("radius") or 700)
        p = None
        if params.get("player"):
            p = h.resolve_player(params["player"]); p["steamid"] = int(p["steamid"])
        bomb = h.dataset("bomb")
        bomb = bomb[bomb["bombsite"].astype(str).str.upper().isin(["A", "B"])]
        if bomb.empty:
            raise DemoError("NO_BOMB_SITE", "本 Demo 没有下包记录，无法计算炸弹点锚点")
        anchors = {}
        for site in ["A", "B"]:
            sub = bomb[bomb["bombsite"].astype(str).str.upper() == site]
            if sub.empty:
                continue
            anchors[site] = {"x": float(sub["x"].median()), "y": float(sub["y"].median()), "n_plants": int(len(sub))}
        if not anchors:
            raise DemoError("NO_BOMB_SITE", "无法确定任何炸弹点锚点")
        g = _attach_round(h, h.dataset("grenades"))
        gu = g.drop_duplicates(subset=["entity_id", "entity_serial"])
        if p:
            gu = gu[gu["thrower_steamid"].pipe(_i64) == p["steamid"]]
        rounds = sorted(gu["round_num"].unique().tolist())
        per_round = []
        for r in rounds:
            gr = gu[gu["round_num"] == r]
            row = {"round_num": int(r), "total": int(len(gr))}
            for site, a in anchors.items():
                d = ((gr["x"] - a["x"]) ** 2 + (gr["y"] - a["y"]) ** 2) ** 0.5
                row[f"{site.lower()}_site"] = int((d <= radius).sum())
            per_round.append(row)
        a_vals = [r.get("a_site", 0) for r in per_round]
        b_vals = [r.get("b_site", 0) for r in per_round]
        summary = {
            "rounds": len(per_round),
            "radius": radius,
            "a_site_avg": round(sum(a_vals) / max(1, len(a_vals)), 2),
            "b_site_avg": round(sum(b_vals) / max(1, len(b_vals)), 2),
            "rounded_into_site_share": round((sum(a_vals) + sum(b_vals)) / max(1, sum(r["total"] for r in per_round)), 3),
            "player": p["name"] if p else "队伍（全部玩家）",
        }
        ev = []
        for site, a in anchors.items():
            ev.append({"round_num": per_round[0]["round_num"] if per_round else None,
                       "event_type": "site_anchor", "skill": "utility_pressure",
                       "raw": {"bombsite": site, "x": round(a["x"], 1), "y": round(a["y"], 1),
                               "n_plants": a["n_plants"]}})
        return ({"anchors": anchors, "summary": summary, "per_round": per_round}, ev, [])
    return _wrap(run, "utility_pressure", params)


def skill_position_heatmap(params: dict) -> dict:
    def run():
        from . import viz

        h, p, side, rounds, pr = _ctx(params)
        bins = int(params.get("bins") or 60)
        phase = str(params.get("phase") or "play").lower()
        fn = config.FIG / f"heat_{h.stem}_{p['steamid']}_{side}_{phase}.png"
        # 有官方雷达底图（data/baseline/radar）时叠加底图，否则退回世界坐标密度图
        data, warn = viz.save_single_heatmap(h, p, side, pr, phase, fn, bins)
        return (data, [], warn)
    return _wrap(run, "position_heatmap", params)


def skill_exposure_rate(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        sid = p["steamid"]
        dmg = _attach_round(h, h.dataset("damages"))
        dmg = dmg[dmg["round_num"].isin(pr)]
        dmg = dmg[dmg["attacker_steamid"].pipe(_i64) != dmg["victim_steamid"].pipe(_i64)]
        # 每个交火对取首次命中（按 tick 排序后取每组第一行，避免逐行 apply）
        import numpy as _np
        d = dmg.sort_values("tick").copy()
        a_arr = d["attacker_steamid"].pipe(_i64).to_numpy()
        b_arr = d["victim_steamid"].pipe(_i64).to_numpy()
        d["pair"] = _np.minimum(a_arr, b_arr).astype(str) + "-" + _np.maximum(a_arr, b_arr).astype(str)
        first = d.groupby(["round_num", "pair"], as_index=False).first()
        agg = first.rename(columns={"attacker_steamid": "a", "victim_steamid": "b",
                                    "tick": "first_tick"}).copy()
        agg["a"] = agg["a"].pipe(_i64); agg["b"] = agg["b"].pipe(_i64)
        agg["dist"] = _np.sqrt((agg["attacker_x"] - agg["victim_x"]) ** 2
                               + (agg["attacker_y"] - agg["victim_y"]) ** 2)
        mine = agg[(agg["a"] == sid) | (agg["b"] == sid)]
        if mine.empty:
            raise DemoError("NO_ENGAGEMENT", "该切片内没有该玩家的交火记录")
        first_against = mine[mine["b"] == sid]
        rate = len(first_against) / len(mine)
        buckets = [0, 300, 600, 1000, 1e9]
        labels = ["<300", "300-600", "600-1000", ">1000"]
        by_d = []
        for i, lab in enumerate(labels):
            sub = first_against[(first_against["dist"] >= buckets[i]) & (first_against["dist"] < buckets[i + 1])]
            tot = mine[(mine["dist"] >= buckets[i]) & (mine["dist"] < buckets[i + 1])]
            by_d.append({"bucket": lab, "engagements": int(len(tot)), "first_hit_against": int(len(sub)),
                         "exposure_rate": round(len(sub) / max(1, len(tot)), 3)})
        summary = {"player": p["name"], "rounds": len(pr), "engagements": int(len(mine)),
                   "first_hit_against": int(len(first_against)),
                   "exposure_rate": round(rate, 3),
                   "median_engage_dist": round(float(mine["dist"].median()), 0)}
        ev = []
        for _, row in first_against.sort_values("dist").head(10).iterrows():
            ev.append(_ev(row["round_num"], "damage_first_hit", "exposure_rate",
                          {"tick": int(row["first_tick"]), "attacker_steamid": row["a"],
                           "distance": round(float(row["dist"]), 0), "weapon": row["weapon"],
                           "damage": int(row["dmg_health"])}))
        return ({"summary": summary, "by_distance": by_d}, ev, [])
    return _wrap(run, "exposure_rate", params)


BASELINE_METRICS = ["kd", "kpr", "adr", "hs_rate", "opening_diff", "awp_kill_share",
                    "util_per_round", "blinds_per_flash", "exposure_rate", "median_engage_dist"]
_BASELINE_SOURCE = {
    "kd": "duel_stats", "kpr": "duel_stats", "adr": "duel_stats", "hs_rate": "duel_stats",
    "opening_diff": "duel_stats", "awp_kill_share": "duel_stats",
    "util_per_round": "utility_usage", "blinds_per_flash": "utility_usage",
    "exposure_rate": "exposure_rate", "median_engage_dist": "exposure_rate",
}
_HIGHER_IS_BETTER = {"kd": True, "kpr": True, "adr": True, "hs_rate": True, "opening_diff": True,
                     "awp_kill_share": True, "util_per_round": True, "blinds_per_flash": True,
                     "exposure_rate": False, "median_engage_dist": None}


def _baseline_percentile(sorted_vals: list, v: float) -> float:
    """经验百分位：基线中严格低于 v 的比例 + 与 v 相等者的一半（并列按 0.5 计）。"""
    import bisect
    lo = bisect.bisect_left(sorted_vals, v)
    hi = bisect.bisect_right(sorted_vals, v)
    return round(100.0 * (lo + 0.5 * (hi - lo)) / max(1, len(sorted_vals)), 1)


def skill_pro_baseline(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        bf = config.BASELINE_DIR / "pro_baseline.json"
        if not bf.exists():
            raise DemoError("BASELINE_MISSING",
                            "职业基线文件不存在，无法对标；请先生成 data/baseline/pro_baseline.json，"
                            "或将结论降级为“仅个人表现描述”")
        base = json.loads(bf.read_text(encoding="utf-8"))
        want = params.get("metrics") or ["kd", "adr", "hs_rate", "opening_diff", "util_per_round"]
        if isinstance(want, str):
            want = [x.strip() for x in want.split(",") if x.strip()]
        want = list(dict.fromkeys(str(x) for x in want))
        unknown = [m for m in want if m not in BASELINE_METRICS]
        if unknown:
            raise DemoError("UNKNOWN_METRIC", f"不支持的指标：{unknown}", {"supported": BASELINE_METRICS})
        bm = base.get("meta", {})
        warn: list[str] = []
        # 阵营口径：side=ct/t 时与对应阵营的职业子分布比较，all 时与全体分布比较
        if side == "ct":
            pool, group_name = base.get("by_side", {}).get("ct", {}).get("metrics", {}), "by_side.ct"
        elif side == "t":
            pool, group_name = base.get("by_side", {}).get("t", {}).get("metrics", {}), "by_side.t"
        else:
            pool, group_name = base.get("metrics", {}), "all"
        # 个人指标：按来源技能现算，保证与基线同一口径
        personal: dict[str, Any] = {}
        errs: dict[str, str] = {}
        need: dict[str, list[str]] = {}
        for m in want:
            need.setdefault(_BASELINE_SOURCE[m], []).append(m)
        src_fn = {"duel_stats": skill_duel_stats, "utility_usage": skill_utility_usage,
                  "exposure_rate": skill_exposure_rate}
        for src, ms in need.items():
            r = src_fn[src](dict(params))
            if r.get("status") == "ok":
                s = r.get("data", {}).get("summary", {})
                for m in ms:
                    if m in s:
                        personal[m] = s[m]
            else:
                for m in ms:
                    errs[m] = str(r.get("error", {}).get("code", "UNAVAILABLE"))
        rows, missing = [], []
        for m in want:
            if m not in personal:
                missing.append({"metric": m, "reason": errs.get(m, "该指标无法在当前切片计算")})
                continue
            dist = pool.get(m) or {}
            vals = dist.get("values") or []
            if not vals:
                missing.append({"metric": m, "reason": f"基线缺少该指标的分布（group={group_name}）"})
                continue
            mean, std = float(dist["mean"]), float(dist.get("std") or 0.0)
            pv = float(personal[m])
            rows.append({
                "metric": m,
                "player_value": personal[m],
                "baseline_mean": round(mean, 3),
                "baseline_p50": round(float(dist["p50"]), 3),
                "baseline_std": round(std, 3),
                "baseline_p25": round(float(dist["p25"]), 3),
                "baseline_p75": round(float(dist["p75"]), 3),
                "z": round((pv - mean) / std, 2) if std > 0 else None,
                "percentile": _baseline_percentile(sorted(float(v) for v in vals), pv),
                "higher_is_better": _HIGHER_IS_BETTER.get(m),
                "n_baseline": int(len(vals)),
            })
        if len(pr) < 13:
            warn.append(f"个人样本仅 {len(pr)} 个回合，分位数与 z 值波动较大，结论需谨慎")
        if "adr" in want:
            warn.append("ADR 为原始伤害口径（hpDamage / dmg_health，含溢出伤害，未按剩余血量截断），"
                        "与 HLTV 的 ADR 口径不同，不可直接比较")
        first_pool = pool.get(want[0], {}) if want else {}
        scope = {"side": side, "player_rounds": len(pr), "baseline_group": group_name,
                 "baseline_n": int(len(first_pool.get("values", []))),
                 "baseline_matches": bm.get("n_matches"),
                 "note": "基线为全部职业赛事/地图的混合分布；percentile 表示你在该职业子分布中的位置"
                         "（0-100，数值越大该指标越高），z = (个人值 - 均值) / 标准差；"
                         "exposure_rate 越低越好（higher_is_better=false），median_engage_dist 为中性描述。"}
        meta_out = {"generated_at": bm.get("generated_at"), "n_matches": bm.get("n_matches"),
                    "n_rounds": bm.get("n_rounds"), "n_player_match_rows": bm.get("n_player_match_rows"),
                    "tier_split": bm.get("tier_split"), "caliber_notes": bm.get("caliber_notes", [])}
        return ({"player": p["name"], "steamid": p["steamid"], "scope": scope,
                 "rows": rows, "missing": missing, "baseline_meta": meta_out}, [], warn)
    return _wrap(run, "pro_baseline", params)


def skill_economy_timeline(params: dict) -> dict:
    def run():
        demo = params.get("demo")
        if not demo:
            raise DemoError("DEMO_REQUIRED", "未指定 Demo")
        h = get_handle(_resolve_path(demo))
        econ = h.dataset("round_economy").copy()
        rounds = h.rounds()[["round_num", "winner_side"]]
        econ = econ.merge(rounds, on="round_num", how="left")
        side = str(params.get("side") or "all").lower()
        if side != "all":
            econ = econ[econ["side"].astype(str).str.lower().str.startswith("coun" if side == "ct" else "terr")]
        econ["win"] = econ["side"].astype(str) == econ["winner_side"].astype(str)
        grp = (econ.groupby(["side", "buy_type"])
               .agg(rounds=("round_num", "count"), wins=("win", "sum"),
                    avg_equip=("equipment_value", "mean")).reset_index())
        grp["winrate"] = (grp["wins"] / grp["rounds"]).round(3)
        grp["avg_equip"] = grp["avg_equip"].round(0)
        per_round = econ[["round_num", "side", "equipment_value", "buy_type", "n_players", "win"]].to_dict("records")
        return ({"per_round": per_round, "winrate_by_buy_type": grp.to_dict("records")}, [], [])
    return _wrap(run, "economy_timeline", params)


def skill_buy_decision_eval(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        sid = p["steamid"]
        ie = _attach_round(h, h.dataset("item_events"))
        ie = ie[ie["round_num"].isin(pr)]
        spend = (ie.groupby(["round_num", "steamid"])["cost"].sum().reset_index())
        sb = _side_map(h)
        rows = []
        for r in pr:
            team = sb[(sb["round_num"] == r)]
            if side != "all":
                team = team[team["side_code"] == side]
            mates = set(team["steamid"].pipe(_i64).tolist())
            rr = spend[(spend["round_num"] == r) & (spend["steamid"].pipe(_i64).isin(mates))]
            mine = float(rr.loc[rr["steamid"].pipe(_i64) == sid, "cost"].sum())
            med = float(rr["cost"].median()) if len(rr) else 0.0
            rows.append({"round_num": int(r), "player_spend": int(mine),
                         "team_median_spend": int(med),
                         "team_spend": int(rr["cost"].sum()),
                         "deviation": int(mine - med), "n_buyers": int(len(rr))})
        dev = pd.Series([r["deviation"] for r in rows])
        summary = {"player": p["name"], "rounds": len(rows),
                   "avg_spend": int(sum(r["player_spend"] for r in rows) / max(1, len(rows))),
                   "forced_buy_rounds": int((dev > 800).sum()),
                   "save_rounds": int((dev < -800).sum()),
                   "mismatch_rounds": int((dev.abs() > 800).sum())}
        warn = ["item_events 的 cost 口径为物品标价，未扣除退货款，存在少量误差"]
        return ({"summary": summary, "per_round": rows}, [], warn)
    return _wrap(run, "buy_decision_eval", params)


def skill_clutch_analysis(params: dict) -> dict:
    def run():
        h, p, side, rounds, pr = _ctx(params)
        sid = p["steamid"]
        kills = _attach_round(h, h.dataset("kills"))
        kills = kills[kills["round_num"].isin(pr)].sort_values(["round_num", "tick"])
        sb = _side_map(h)
        rb = h.rounds().set_index("round_num")
        out = []
        for r in pr:
            kr = kills[kills["round_num"] == r]
            _sr = sb[sb["round_num"] == r].copy()
            _sr["steamid"] = _sr["steamid"].pipe(_i64)
            smap = _sr.set_index("steamid")["side_code"].to_dict()
            my_side = smap.get(sid)
            if my_side is None:
                continue
            alive = {"ct": set(k for k, v in smap.items() if v == "ct"),
                     "t": set(k for k, v in smap.items() if v == "t")}
            in_clutch = None
            clutch_kills = 0
            for _, k in kr.iterrows():
                if pd.isna(k["attacker_steamid"]) or pd.isna(k["victim_steamid"]):
                    continue  # 自杀/世界伤害/掉线，跳过
                a, v = int(k["attacker_steamid"]), int(k["victim_steamid"])
                enemy_side = "ct" if my_side == "t" else "t"
                # 击杀发生前：我是否已是本方唯一存活
                if in_clutch is None and len(alive[my_side]) == 1 and sid in alive[my_side] and alive[enemy_side]:
                    in_clutch = {"enemy_alive": len(alive[enemy_side]), "start_tick": int(k["tick"])}
                if in_clutch is not None and a == sid:
                    clutch_kills += 1
                if v in alive.get(smap.get(v, ""), set()):
                    alive[smap[v]].discard(v)
                # 击杀发生后：队友阵亡导致我成为最后一人
                if in_clutch is None and len(alive[my_side]) == 1 and sid in alive[my_side] and alive[enemy_side]:
                    in_clutch = {"enemy_alive": len(alive[enemy_side]), "start_tick": int(k["tick"])}
            if in_clutch:
                won = str(rb.loc[r, "winner_side"]).lower().startswith(
                    "coun" if my_side == "ct" else "terr")
                out.append({"round_num": int(r), "enemy_alive_at_start": in_clutch["enemy_alive"],
                            "kills_in_clutch": clutch_kills, "won": bool(won)})
        summary = {"player": p["name"], "clutch_count": len(out),
                   "clutch_wins": int(sum(1 for o in out if o["won"])),
                   "clutch_win_rate": round(sum(1 for o in out if o["won"]) / max(1, len(out)), 3),
                   "kills_in_clutch": int(sum(o["kills_in_clutch"] for o in out))}
        ev = [_ev(o["round_num"], "clutch", "clutch_analysis",
                  {"enemy_alive": o["enemy_alive_at_start"], "kills": o["kills_in_clutch"], "won": o["won"]})
              for o in out]
        return ({"summary": summary, "clutches": out}, ev, [])
    return _wrap(run, "clutch_analysis", params)


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #

SKILL_IMPL: dict[str, Callable[[dict], dict]] = {
    "list_demos": skill_list_demos,
    "load_demo": skill_load_demo,
    "duel_stats": skill_duel_stats,
    "utility_usage": skill_utility_usage,
    "utility_pressure": skill_utility_pressure,
    "position_heatmap": skill_position_heatmap,
    "exposure_rate": skill_exposure_rate,
    "pro_baseline": skill_pro_baseline,
    "economy_timeline": skill_economy_timeline,
    "buy_decision_eval": skill_buy_decision_eval,
    "clutch_analysis": skill_clutch_analysis,
}


def call_skill(name: str, params: dict | None = None) -> dict:
    if name not in SKILL_IMPL:
        return {"status": "error", "skill": name,
                "error": {"code": "SKILL_NOT_FOUND", "message": f"未注册的技能：{name}",
                          "detail": {"available": list(SKILL_IMPL)}}}
    return SKILL_IMPL[name](params or {})
