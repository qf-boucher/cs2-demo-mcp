"""槽位抽取与多轮追问状态管理。

槽位：demo / map / player / side / half / rounds。
- 抽取规则只负责“从自然语言里识别实体与约束”，不决定调用哪个技能；
  技能选择由 LLM 依据检索候选自主完成（见 agent.py）。
- SlotState 在会话内累积槽位，支持多轮追问后补全。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, asdict
from typing import Any

from . import config
from .skills import SPEC_BY_NAME

# --------------------------------------------------------------------------- #
# 词典
# --------------------------------------------------------------------------- #

MAP_ALIASES: dict[str, list[str]] = {
    "inferno": ["inferno", "炼狱小镇", "炼狱", "小镇"],
    "mirage": ["mirage", "荒漠迷城", "荒漠", "迷城"],
    "nuke": ["nuke", "核子危机", "核子", "核电站"],
    "dust2": ["dust2", "dust 2", "炙热沙城", "沙二", "沙城2", "炙热沙城2"],
    "ancient": ["ancient", "远古遗迹", "远古"],
    "anubis": ["anubis", "阿努比斯"],
    "overpass": ["overpass", "死亡游乐园", "游乐园"],
    "train": ["train", "列车停放站", "列车"],
}

SIDE_PATTERNS: list[tuple[str, str]] = [
    ("ct", r"(?<![a-z])ct(?![a-z])|counter-?terrorist|反恐精英|反恐|防守方|防守|警家|当警|做警|警察|警"),
    ("t", r"(?<![a-z])t(?![a-z])|terrorist|恐怖分子|进攻方|匪徒|悍匪|当匪|做匪|进攻|匪"),
]

HALF_PATTERNS: list[tuple[str, str]] = [
    ("1", r"上半场|前半场|first\s*half|上半"),
    ("2", r"下半场|后半场|second\s*half|下半"),
    ("all", r"全场|整场|所有回合|整个比赛"),
]

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
           "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15, "十六": 16, "十七": 17, "十八": 18,
           "十九": 19, "二十": 20, "二十一": 21, "二十二": 22, "二十三": 23, "二十四": 24, "二十五": 25,
           "二十六": 26, "二十七": 27, "二十八": 28, "二十九": 29, "三十": 30}


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).lower()


def _to_int(tok: str) -> int | None:
    tok = tok.strip()
    if tok.isdigit():
        return int(tok)
    return _CN_NUM.get(tok)


# --------------------------------------------------------------------------- #
# 单槽位抽取
# --------------------------------------------------------------------------- #

def extract_map(text: str) -> str | None:
    t = _norm(text)
    best: tuple[int, str] | None = None
    for canon, aliases in MAP_ALIASES.items():
        for a in aliases:
            pos = t.find(a)
            if pos >= 0:
                # 取最早出现、别名最长的匹配
                cand = (pos, -len(a), canon)
                if best is None or cand < best:
                    best = cand
    return best[2] if best else None


def extract_side(text: str) -> str | None:
    t = _norm(text)
    hits = []
    for side, pat in SIDE_PATTERNS:
        m = re.search(pat, t)
        if m:
            hits.append((m.start(), side))
    if not hits:
        return None
    hits.sort()
    return hits[0][1]


def extract_half(text: str) -> str | None:
    t = _norm(text)
    for half, pat in HALF_PATTERNS:
        if re.search(pat, t):
            return half
    return None


_NUM = r"(\d{1,2}|[一二两三四五六七八九十]{1,3})"


def extract_rounds(text: str) -> str | None:
    """返回 'a-b' 或 'last:N' 表达式；无法识别返回 None。"""
    t = _norm(text)
    # 区间：1-12回合 / 第3到第6回合 / 回合 3~6 / rounds 1-12
    m = re.search(r"第?\s*" + _NUM + r"\s*(?:回合)?\s*(?:-|~|—|–|到|至)\s*第?\s*" + _NUM + r"\s*(?:回合|局|rounds?)?", t)
    if m:
        a, b = _to_int(m.group(1)), _to_int(m.group(2))
        if a and b and 1 <= a <= b:
            return f"{a}-{b}"
    # 前 N 回合 / 后 N 回合
    m = re.search(r"(前|最后|后)\s*" + _NUM + r"\s*(?:个)?(?:回合|局)", t)
    if m:
        n = _to_int(m.group(2))
        if n:
            return f"1-{n}" if m.group(1) == "前" else f"last:{n}"
    # 单个回合：第3回合 / 回合3
    m = re.search(r"第\s*" + _NUM + r"\s*(?:回合|局)", t) or re.search(r"(?:回合|round)\s*" + _NUM, t)
    if m:
        r = _to_int(m.group(1))
        if r:
            return f"{r}-{r}"
    return None


def resolve_round_expr(expr: str | None, n_rounds: int | None) -> str | None:
    """把 last:N 这类表达式在已知总回合数后解析成 a-b。"""
    if not expr:
        return expr
    m = re.fullmatch(r"last:(\d+)", expr)
    if m and n_rounds:
        n = int(m.group(1))
        return f"{max(1, n_rounds - n + 1)}-{n_rounds}"
    return expr


# --------------------------------------------------------------------------- #
# Demo 解析
# --------------------------------------------------------------------------- #

def _match_ts(file: str) -> str:
    m = re.search(r"-(\d{14,})_de_", file)
    return m.group(1) if m else ""


def resolve_demo(text: str, demos: list[dict], context: str | None = None,
                 map_hint: str | None = None) -> dict[str, Any]:
    """根据自然语言指代从 demos 中定位 Demo。

    返回 {"demo": 文件名|None, "candidates": [...], "ambiguous": bool, "reason": str}
    """
    t = _norm(text)
    files = [d["file"] for d in demos]
    mp = map_hint or extract_map(text)

    # 1) 完整 match_id 或文件名片段
    m = re.search(r"g\d+(?:-n)?-\d{20,}", t)
    if m:
        hit = [f for f in files if f.lower().startswith(m.group(0))]
        if len(hit) == 1:
            return {"demo": hit[0], "candidates": hit, "ambiguous": False, "reason": "match_id"}

    # 2) 日期：2026-01-12 / 1月12日 / 20260112
    dm = re.search(r"(20\d{2})[-/年.]?(\d{1,2})[-/月.]?(\d{1,2})", t)
    if dm:
        key = f"{int(dm.group(1)):04d}{int(dm.group(2)):02d}{int(dm.group(3)):02d}"
        hit = [f for f in files if key in _match_ts(f)]
        if len(hit) == 1:
            return {"demo": hit[0], "candidates": hit, "ambiguous": False, "reason": "date"}
    dm2 = re.search(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", t)
    if dm2:
        key = f"{int(dm2.group(1)):02d}{int(dm2.group(2)):02d}"
        hit = [f for f in files if _match_ts(f)[4:8] == key]
        if len(hit) == 1:
            return {"demo": hit[0], "candidates": hit, "ambiguous": False, "reason": "month_day"}

    # 3) 序数指代：第一场 / 第二份 / demo2 / D2 / 第二把
    #    D1/D2 是测试与对话中常用的简称，分别对应按时间排序的 MAIN_DEMOS 第 1/2 场。
    om = re.search(r"(?:第|#)?\s*(\d|[一二两三四五六七八九十])\s*(?:场|份|把|个|局)", t) or \
        re.search(r"demo\s*([12])", t) or re.search(r"(?<![a-z0-9])d\s*([12])(?![0-9])", t)
    if om:
        n = _to_int(om.group(1))
        pool = [f for f in files if not mp or mp in f.lower()]
        if not pool:
            pool = files
        if mp:
            pool = sorted(pool, key=_match_ts)
        elif n and n <= 2 and all(any(f == x for f in files) for x in config.MAIN_DEMOS):
            pool = sorted([f for f in files if f in config.MAIN_DEMOS], key=_match_ts)
        else:
            pool = sorted(pool, key=_match_ts)
        if n and 1 <= n <= len(pool):
            return {"demo": pool[n - 1], "candidates": [pool[n - 1]], "ambiguous": False,
                    "reason": "ordinal"}

    # 4) 最近 / 最新 / 最早
    if re.search(r"最近|最新|刚才|刚刚", t) and not re.search(r"上一场|上一个", t):
        pool = [f for f in files if not mp or mp in f.lower()] or files
        f = max(pool, key=_match_ts)
        return {"demo": f, "candidates": [f], "ambiguous": False, "reason": "latest"}
    if re.search(r"最早|最旧", t):
        pool = [f for f in files if not mp or mp in f.lower()] or files
        f = min(pool, key=_match_ts)
        return {"demo": f, "candidates": [f], "ambiguous": False, "reason": "earliest"}

    # 5) 仅给出地图：地图唯一则直接定位，否则列出候选
    if mp:
        pool = [f for f in files if mp in f.lower()]
        if len(pool) == 1:
            return {"demo": pool[0], "candidates": pool, "ambiguous": False, "reason": "map_unique"}
        if len(pool) > 1:
            if context and context in pool:
                return {"demo": context, "candidates": pool, "ambiguous": False, "reason": "context_kept"}
            return {"demo": None, "candidates": pool, "ambiguous": True, "reason": "map_multiple"}

    # 6) 沿用上下文
    if context and context in files:
        return {"demo": context, "candidates": [context], "ambiguous": False, "reason": "context"}

    return {"demo": None, "candidates": [], "ambiguous": False, "reason": "none"}


def format_demo_menu(demos: list[dict], limit: int = 8) -> str:
    lines = []
    for i, d in enumerate(demos[:limit], 1):
        ts = _match_ts(d["file"])
        date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else "?"
        lines.append(f"{i}. {d.get('map_hint') or '?'}（{date}，{d['file']}）")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 玩家解析
# --------------------------------------------------------------------------- #

def resolve_player(text: str, players: list[str] | None = None,
                   context: str | None = None) -> dict[str, Any]:
    """从文本中解析玩家：先匹配名单中的昵称片段，再识别第一人称指代（默认案例对象本人）。"""
    t = _norm(text)
    names = [str(n).strip() for n in (players or []) if str(n).strip()]

    if names:
        low = {n.lower(): n for n in names}
        # 1) 完整昵称出现
        full_hits = [n for l, n in low.items() if l and l in t]
        if full_hits:
            full_hits.sort(key=len, reverse=True)
            top_len = len(full_hits[0])
            tied = [n for n in full_hits if len(n) == top_len]
            if len(tied) == 1:
                return {"player": tied[0], "candidates": [tied[0]], "ambiguous": False, "reason": "exact"}
            return {"player": None, "candidates": tied, "ambiguous": True, "reason": "exact_tie"}
        # 2) 昵称片段：文本中的英文/数字 token 或中文片段（长度>=3）出现在昵称中
        #    （例如用户只写了 d0nk，而名单里有 d0nk724 与 d0nk99 时应判为歧义）
        tokens = re.findall(r"[a-z0-9_\-]{3,}|[\u4e00-\u9fff]{3,}", t)
        partial = []
        for l, n in low.items():
            compact = re.sub(r"\s+", "", l)
            if len(compact) >= 3 and any(tok in compact for tok in tokens):
                partial.append(n)
        if partial:
            partial.sort(key=len, reverse=True)
            top_len = len(partial[0])
            tied = [n for n in partial if len(n) == top_len]
            if len(tied) == 1:
                return {"player": tied[0], "candidates": [tied[0]], "ambiguous": False, "reason": "partial"}
            return {"player": None, "candidates": tied, "ambiguous": True, "reason": "partial_tie"}

    # 3) 第一人称 / 案例对象昵称（仅在用户配置了 OWNER_NAME 时生效）
    owner = str(getattr(config, "OWNER_NAME", "") or "").strip()
    first_person = re.search(r"(?<![a-z])(我|本人|自己)(?!们)|我的|my\b", t)
    if owner and (first_person or _norm(owner) in t):
        return {"player": owner, "candidates": [owner], "ambiguous": False,
                "reason": "first_person"}

    # 4) 显式点名的玩家（如“玩家 s1mple”“选手 Jonsnowsta”）：即使不在名单里也原样交给工具校验，
    #    由工具返回 PLAYER_NOT_FOUND + 候选名单，Agent 再据此更正或追问。
    em = re.search(r"(?:玩家|选手|昵称|player)\s*[:：]?\s*([A-Za-z0-9_\-]{2,24})", t)
    if em and em.group(1) not in {"awp", "ct", "adr", "kd", "demo", "demo2", "all"}:
        return {"player": em.group(1), "candidates": [], "ambiguous": False, "reason": "explicit_unverified"}

    # 5) 沿用上下文
    if context:
        return {"player": context, "candidates": [context], "ambiguous": False, "reason": "context"}

    return {"player": None, "candidates": [], "ambiguous": False, "reason": "none"}


# --------------------------------------------------------------------------- #
# 槽位状态与追问
# --------------------------------------------------------------------------- #

@dataclass
class SlotState:
    demo: str | None = None
    map: str | None = None
    player: str | None = None
    side: str | None = None
    half: str | None = None
    rounds: str | None = None
    pending: list[str] = field(default_factory=list)   # 待用户补充的槽位
    history: list[dict] = field(default_factory=list)
    demo_candidates: list[str] = field(default_factory=list)     # 最近一次 Demo 歧义的候选
    player_candidates: list[str] = field(default_factory=list)   # 最近一次玩家歧义的候选

    def to_dict(self) -> dict:
        return asdict(self)

    def update_from_text(self, text: str, demos: list[dict] | None = None,
                         players: list[str] | None = None) -> dict:
        """从一句话里抽取槽位并合并进当前状态；返回本轮的变更。"""
        changed: dict[str, Any] = {}
        mp = extract_map(text)
        if mp:
            self.map = mp
            changed["map"] = mp
        side = extract_side(text)
        if side:
            self.side = side
            changed["side"] = side
        half = extract_half(text)
        if half:
            self.half = half
            changed["half"] = half
        rnd = extract_rounds(text)
        if rnd:
            self.rounds = rnd
            changed["rounds"] = rnd
        if demos:
            rd = resolve_demo(text, demos, context=self.demo, map_hint=mp)
            if rd["demo"]:
                self.demo = rd["demo"]
                changed["demo"] = rd["demo"]
                mh = next((d.get("map_hint") for d in demos if d["file"] == rd["demo"]), None)
                if mh and not mp:
                    self.map = mh
                    changed["map"] = mh
            elif rd["ambiguous"]:
                changed["demo_candidates"] = rd["candidates"]
                self.demo_candidates = list(rd["candidates"])
        rp = resolve_player(text, players=players, context=self.player)
        if rp["player"]:
            self.player = rp["player"]
            changed["player"] = rp["player"]
            self.player_candidates = []
        elif rp["ambiguous"]:
            changed["player_candidates"] = rp["candidates"]
            self.player_candidates = list(rp["candidates"])
        # 用户回答后清掉对应的 pending
        self.pending = [s for s in self.pending if s not in changed]
        self.history.append({"text": text, "changed": changed})
        return changed


def required_slots(skill: str) -> list[str]:
    spec = SPEC_BY_NAME.get(skill)
    return list(spec.required) if spec else []


def missing_slots(skills: list[str], slots: SlotState | dict) -> list[str]:
    """返回所选技能必需但尚未填充的槽位（去重保序）。"""
    d = slots.to_dict() if isinstance(slots, SlotState) else slots
    out: list[str] = []
    for sk in skills:
        for s in required_slots(sk):
            if not d.get(s) and s not in out:
                out.append(s)
    return out


def followup_question(missing: list[str], demos: list[dict] | None = None,
                      players: list[str] | None = None,
                      extra: str | None = None) -> str:
    """生成缺槽追问文本（确定性兜底；Agent 正常路径由 LLM 组织自然语言）。"""
    parts: list[str] = []
    if "demo" in missing:
        if demos:
            parts.append("请指定要分析哪一场 Demo：\n" + format_demo_menu(demos))
        else:
            parts.append("请指定要分析哪一场 Demo（文件名或比赛编号）。")
    if "player" in missing:
        if players:
            parts.append("请指定要分析的玩家（可选：" + "、".join(str(p).strip() for p in players) + "）。")
        else:
            parts.append("请告诉我玩家昵称（说“我”即指案例对象本人）。")
    if extra:
        parts.append(extra)
    return "\n".join(parts)
