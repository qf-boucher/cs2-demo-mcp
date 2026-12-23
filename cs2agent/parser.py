"""Demo 解析与缓存层。

设计要点：
1. 解析一次、落 parquet，后续技能走缓存，避免重复解析（单文件 30~60 秒）。
2. 所有技能只通过 DemoHandle 取数，保证字段口径统一。
3. 出错时抛出结构化异常，交由技能层转成可读错误码，而不是崩溃。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

# 注意：必须先导入 config，让它把项目内 .pydeps 加入 sys.path，再导入 pandas/pyarrow。
# 否则 pandas 会先按"未安装 pyarrow"初始化，之后 pyarrow 26 才可导入时
# pandas 的 patch_pyarrow() 会抛 ArrowKeyError（unregister_extension_type 找不到该类型）。
from . import config  # noqa: E402  isort:skip

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

_DEMO_RE = re.compile(r"^(?P<match>g\d+(?:-n)?-\d{20,})_de_(?P<map>[a-z0-9]+)\.dem$", re.I)


class DemoError(Exception):
    """带错误码的解析层异常。"""

    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict:
        return {"status": "error", "error": {"code": self.code, "message": self.message, "detail": self.detail}}


def list_demo_files(demo_dir: Path | None = None) -> list[dict]:
    d = Path(demo_dir or config.DEMO_DIR)
    if not d.exists():
        raise DemoError("DEMO_DIR_MISSING", f"Demo 目录不存在：{d}")
    out = []
    for p in sorted(d.glob("*.dem")):
        m = _DEMO_RE.match(p.name)
        out.append({
            "file": p.name,
            "path": str(p),
            "size_bytes": p.stat().st_size,
            "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.stat().st_mtime)),
            "map_hint": (m.group("map") if m else None),
            "match_id": (m.group("match") if m else None),
            "cached": (config.CACHE / p.stem / "_meta.json").exists(),
        })
    return out


class DemoHandle:
    """单个 Demo 的解析句柄，带 parquet 缓存。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if not self.path.exists():
            raise DemoError("DEMO_NOT_FOUND", f"找不到 Demo 文件：{self.path}")
        if self.path.suffix.lower() != ".dem":
            raise DemoError("NOT_A_DEMO", f"不是 .dem 文件：{self.path.name}")
        self.stem = self.path.stem
        self.cache_dir = config.CACHE / self.stem
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._demo = None
        self._mem: dict[str, pd.DataFrame] = {}
        self._n2i = None

    # ---------- 基础 ----------
    @property
    def demo(self):
        if self._demo is None:
            try:
                from awpy import Demo
                self._demo = Demo(str(self.path))
            except Exception as e:  # pragma: no cover
                raise DemoError("PARSE_FAILED", f"awpy 打开 Demo 失败：{e}")
        return self._demo

    def meta(self) -> dict:
        mp = self.cache_dir / "_meta.json"
        if mp.exists():
            return json.loads(mp.read_text(encoding="utf-8"))
        h = dict(self.demo.header)
        rounds = self.dataset("rounds")
        players = self.dataset("players")
        meta = {
            "file": self.path.name,
            "stem": self.stem,
            "size_bytes": self.path.stat().st_size,
            "map": h.get("map_name"),
            "tick_rate": float(self.demo.tick_rate),
            "server": h.get("server_name"),
            "build": h.get("build_num"),
            "playback_ticks": h.get("playback_ticks"),
            "n_rounds": int(len(rounds)),
            "n_players": int(players[players["steamid"] > 0].shape[0]),
            "sha1_16": hashlib.sha1(self.path.name.encode()).hexdigest()[:16],
        }
        mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        return meta

    # ---------- 数据集 ----------
    _IDMAP = [("attacker_steamid", "attacker_name"), ("victim_steamid", "victim_name"),
              ("assister_steamid", "assister_name"), ("thrower_steamid", "thrower_name"),
              ("steamid", "name"), ("original_owner_steamid", None)]

    def _name2id(self) -> dict[str, int]:
        """从事件表自身构建 name→steamid，避免 players 表改名导致的错配。

        优先使用 victim_steamid（该列在本批 Demo 中始终是精确整型），
        再补充 players 表与其它事件列中可确认为精确整型的映射。
        """
        if self._n2i is not None:
            return self._n2i
        n2i: dict[str, int] = {}
        try:
            pl = self._raw("players")
            for _, r in pl.iterrows():
                n = str(r["name"]).strip()
                if n and n != "nan":
                    n2i.setdefault(n, int(r["steamid"]))
        except Exception:
            pass
        for ds, id_col, name_col in [("kills", "victim_steamid", "victim_name"),
                                     ("damages", "victim_steamid", "victim_name"),
                                     ("blinds", "attacker_steamid", "attacker_name"),
                                     ("grenades", "thrower_steamid", "thrower_name")]:
            try:
                df = self._raw(ds)
            except Exception:
                continue
            if id_col not in df.columns or name_col not in df.columns:
                continue
            if str(df[id_col].dtype).startswith("float"):
                continue
            sub = df[[id_col, name_col]].dropna()
            for name, sid in zip(sub[name_col].astype(str).str.strip(), sub[id_col]):
                if name and name != "nan":
                    n2i.setdefault(name, int(sid))
        self._n2i = n2i
        return n2i

    def _normalize(self, df: pd.DataFrame) -> pd.DataFrame:
        """修复 SteamID 精度问题。

        CS2 的 64 位 SteamID 超出 float64 精确整数范围（2^53），
        一旦列内出现空值 awpy 会退化为 float，ID 被四舍五入。
        这里用 name→steamid 映射重建；映射不到的浮点值置空（宁可缺失也不留错值）。
        """
        try:
            n2i = self._name2id()
        except Exception:
            return df
        if not n2i:
            return df
        for id_col, name_col in self._IDMAP:
            if id_col not in df.columns or not name_col or name_col not in df.columns:
                continue
            names = df[name_col].astype(str).str.strip().tolist()
            # 必须用 object 承载 Python int，否则 pandas 会把结果转成 float64，
            # 64 位 SteamID 再次被四舍五入（这正是要修的问题）
            mapped = pd.Series([n2i.get(n) for n in names], index=df.index, dtype=object).astype("Int64")
            orig = df[id_col]
            if str(orig.dtype).startswith("float"):
                df[id_col] = mapped
            else:
                df[id_col] = mapped.fillna(orig.astype("Int64"))
        return df

    def _raw(self, name: str) -> pd.DataFrame:
        """只读原始表（不做 ID 归一化），供 _name2id 使用以避免递归。"""
        key = "raw:" + name
        if key in self._mem:
            return self._mem[key]
        pq = self.cache_dir / f"{name}.parquet"
        if pq.exists():
            df = pd.read_parquet(pq)
        else:
            try:
                obj = getattr(self.demo, name)
                if callable(obj):
                    obj = obj()
                df = obj.to_pandas()
            except Exception as e:
                raise DemoError("FIELD_MISSING", f"Demo 缺少数据集 {name}：{e}", {"dataset": name})
            df.to_parquet(pq, index=False)
        self._mem[key] = df
        return df

    def dataset(self, name: str) -> pd.DataFrame:
        if name in self._mem:
            return self._mem[name]
        df = self._raw(name)
        if name != "players":
            df = self._normalize(df)
            float_ids = [c for c, nm in self._IDMAP if nm and c in df.columns
                         and str(df[c].dtype).startswith("float")]
            if not float_ids:
                df.to_parquet(self.cache_dir / f"{name}.parquet", index=False)
        self._mem[name] = df
        return df

    def ticks(self, cols: list[str] | None = None) -> pd.DataFrame:
        cols = cols or ["health", "armor", "side", "X", "Y", "Z"]
        key = "ticks:" + ",".join(cols)
        if key in self._mem:
            return self._mem[key]
        pq = self.cache_dir / f"ticks_{'_'.join(cols)}.parquet"
        if pq.exists():
            df = pd.read_parquet(pq)
        else:
            try:
                df = self.demo.ticks(cols).to_pandas()
            except Exception as e:
                raise DemoError("FIELD_MISSING", f"取逐 tick 状态失败：{e}")
            df.to_parquet(pq, index=False)
        self._mem[key] = df
        return df

    # ---------- 派生视图 ----------
    def rounds(self) -> pd.DataFrame:
        return self.dataset("rounds").copy()

    def players(self) -> pd.DataFrame:
        p = self.dataset("players").copy()
        return p[p["steamid"] > 0].reset_index(drop=True)

    def resolve_player(self, query: str) -> dict:
        """按名字子串 / steamid 解析玩家，返回唯一玩家或抛错。"""
        p = self.players()
        q = str(query).strip()
        if not q:
            raise DemoError("PLAYER_REQUIRED", "未提供玩家，请给出玩家昵称或 SteamID")
        if q.isdigit() and len(q) >= 10:
            hit = p[pd.to_numeric(p["steamid"], errors="coerce").fillna(0).astype("int64") == int(q)]
        else:
            hit = p[p["name"].str.contains(re.escape(q), case=False, na=False)]
        if hit.empty:
            raise DemoError("PLAYER_NOT_FOUND", f"Demo 中找不到玩家「{q}」",
                            {"candidates": p["name"].tolist()[:12]})
        if len(hit) > 1:
            raise DemoError("PLAYER_AMBIGUOUS", f"「{q}」匹配到多名玩家，请指定更精确的昵称",
                            {"candidates": hit["name"].tolist()})
        row = hit.iloc[0]
        return {"steamid": int(row["steamid"]), "name": str(row["name"]), "side": str(row["side"])}

    def side_by_round(self) -> pd.DataFrame:
        """每个回合每名玩家的阵营。

        逐 tick 的 side 字段在本批 Demo 中为空，因此按事件密度兜底：
        item_events（购买，覆盖全场玩家）→ shots → kills → 起始阵营+半场交换。
        """
        pq = self.cache_dir / "side_by_round.parquet"
        if pq.exists():
            df = pd.read_parquet(pq)
            if len(df):
                return df

        def from_events(df: pd.DataFrame, sid_col: str, side_col: str) -> pd.DataFrame:
            if df is None or df.empty:
                return pd.DataFrame(columns=["round_num", "steamid", "side"])
            d = df[[sid_col, side_col, "tick"]].dropna()
            d = d.rename(columns={sid_col: "steamid", side_col: "side"})
            d["steamid"] = pd.to_numeric(d["steamid"], errors="coerce").fillna(0).astype("int64")
            d["round_num"] = self._ticks_to_round(d["tick"])
            return (d.groupby(["round_num", "steamid"])["side"]
                    .agg(lambda s: s.mode().iloc[0]).reset_index())

        out = from_events(self.dataset("item_events"), "steamid", "side")
        for name, sid_c, side_c in [("shots", "steamid", "side"), ("kills", "attacker_steamid", "attacker_side"),
                                    ("damages", "attacker_steamid", "attacker_side")]:
            try:
                add = from_events(self.dataset(name), sid_c, side_c)
            except DemoError:
                continue
            if add.empty:
                continue
            key = out.set_index(["round_num", "steamid"]).index if len(out) else None
            if key is None:
                out = add
            else:
                add = add[~add.set_index(["round_num", "steamid"]).index.isin(key)]
                out = pd.concat([out, add], ignore_index=True)

        # 仍然缺失的，用起始阵营 + 半场交换兜底（MR12，前 12 回合为一个半场）
        have = set(zip(out["round_num"], out["steamid"])) if len(out) else set()
        players = self.players()
        fill = []
        for _, pl in players.iterrows():
            start = str(pl["side"]).lower()
            for r in self.rounds()["round_num"].astype(int):
                if (r, int(pl["steamid"])) in have:
                    continue
                swapped = r > 12
                s = start
                if swapped:
                    s = "counter-terrorist" if start.startswith("terr") else "terrorist"
                fill.append({"round_num": r, "steamid": int(pl["steamid"]), "side": s})
        if fill:
            out = pd.concat([out, pd.DataFrame(fill)], ignore_index=True)
        out = out.drop_duplicates(subset=["round_num", "steamid"]).sort_values(["round_num", "steamid"])
        # 只保留 10 名真实参赛者，剔除 GOTV/观战者等伪玩家
        real = set(pd.to_numeric(self.players()["steamid"], errors="coerce").dropna().astype("int64").tolist())
        out = out[pd.to_numeric(out["steamid"], errors="coerce").isin(real)].reset_index(drop=True)
        out.to_parquet(pq, index=False)
        return out

    def round_bounds(self) -> pd.DataFrame:
        return self.rounds()[["round_num", "start_tick", "freeze_end_tick", "end_tick", "winner_side"]]

    def map_tick_to_round(self, ticks: pd.Series) -> pd.Series:
        return self._ticks_to_round(ticks)

    def _ticks_to_round(self, ticks) -> pd.Series:
        rb = self.rounds().sort_values("start_tick")
        starts = rb["start_tick"].to_numpy()
        nums = rb["round_num"].to_numpy()
        arr = ticks.to_numpy() if hasattr(ticks, "to_numpy") else pd.Series(ticks).to_numpy()
        idx = np.searchsorted(starts, arr, side="right") - 1
        idx = idx.clip(0, len(starts) - 1)
        out = nums[idx].astype(object)
        ends = rb["end_tick"].to_numpy()
        outside = (arr < starts[0]) | (arr > ends[-1])
        out[outside] = -1  # 回合外的热身/暂停事件
        return pd.Series(out, index=getattr(ticks, "index", None))


_cache: dict[str, DemoHandle] = {}


def get_handle(path: str | Path) -> DemoHandle:
    key = str(Path(path).resolve()).lower()
    if key not in _cache:
        _cache[key] = DemoHandle(path)
    return _cache[key]
