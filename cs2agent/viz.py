"""阶段四可视化：雷达底图叠加站位热力图 + 个人与职业基线对比图。

雷达底图来自 awpy 公开的官方雷达图片与 map_data.json（data/baseline/radar/）。
世界坐标到雷达像素的仿射标定（Valve 雷达惯例，1024×1024 基准）：
    px = (X - pos_x) / scale
    py = (pos_y - Y) / scale
位置热力图的数值含义是“采样帧密度”（每 16 tick 取一帧），不是停留时长。
"""
from __future__ import annotations

import json

from . import config

RADAR_DIR = config.DATA / "baseline" / "radar"


def _plt():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def radar_base(map_name: str) -> dict | None:
    """返回某张地图的雷达底图信息；底图或元数据缺失时返回 None。"""
    from PIL import Image

    meta_path = RADAR_DIR / "map_data.json"
    png = RADAR_DIR / f"{map_name}.png"
    if not (meta_path.exists() and png.exists()):
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8")).get(map_name)
    except Exception:
        meta = None
    if not meta or "pos_x" not in meta or "pos_y" not in meta or "scale" not in meta:
        return None
    with Image.open(png) as im:
        w, h = im.size
    scale, pos_x, pos_y = float(meta["scale"]), float(meta["pos_x"]), float(meta["pos_y"])
    return {
        "png": str(png), "size": [w, h], "scale": scale, "pos_x": pos_x, "pos_y": pos_y,
        # imshow 的 extent = [left, right, bottom, top]，世界坐标
        "extent": [pos_x, pos_x + scale * 1024.0, pos_y - scale * 1024.0, pos_y],
    }


def world_to_radar_pixel(x: float, y: float, map_name: str) -> tuple[float, float]:
    """世界坐标 → 雷达图像像素（左上为原点），用于叠加对齐核验。"""
    b = radar_base(map_name)
    if not b:
        raise ValueError(f"没有地图 {map_name} 的雷达底图")
    px = (x - b["pos_x"]) / b["scale"] * b["size"][0] / 1024.0
    py = (b["pos_y"] - y) / b["scale"] * b["size"][1] / 1024.0
    return px, py


def _samples(h, p, side, pr, phase, bins):
    """收集切片内的存活帧（每 16 tick 一帧）并做二维直方图。"""
    import numpy as np
    import pandas as pd

    from .skills import _attach_round, _i64

    t = h.ticks(["health", "side", "X", "Y"])
    t = _attach_round(h, t)
    t = t[(t["steamid"].pipe(_i64) == p["steamid"]) & (t["round_num"].isin(pr))]
    t = t[t["health"].astype(float) > 0]
    rb = h.rounds().set_index("round_num")
    if phase in ("play", "all"):
        keep = pd.Series(False, index=t.index)
        for r in pr:
            keep |= (t["round_num"] == r) & (t["tick"] >= rb.loc[r, "freeze_end_tick"])
        t = t[keep]
    t = t[(t["X"].abs() > 1) | (t["Y"].abs() > 1)]
    t = t.iloc[::16]
    if t.empty:
        from .skills import DemoError

        raise DemoError("EMPTY_SELECTION", "该切片没有有效的存活帧，无法绘制热力图")
    x, y = t["X"].to_numpy(float), t["Y"].to_numpy(float)
    H, xe, ye = np.histogram2d(x, y, bins=bins)
    return H, xe, ye, x, y


def draw_heat(ax, h, p, side, pr, phase, bins: int = 60, *, show_colorbar: bool = True,
              show_title: bool = True, title: str | None = None):
    """在给定 axes 上绘制站位热力图（有雷达底图则叠加）。返回 (data, colorbar)。"""
    import numpy as np

    plt = _plt()
    H, xe, ye, x, _y = _samples(h, p, side, pr, phase, bins)
    map_name = h.meta()["map"]
    base = radar_base(map_name)
    total = float(H.sum())
    flat = np.unravel_index(np.argsort(H.ravel())[::-1][:5], H.shape)
    top = [{"x": round(float((xe[i] + xe[i + 1]) / 2), 0), "y": round(float((ye[j] + ye[j + 1]) / 2), 0),
            "share": round(float(H[i, j] / total), 4)} for i, j in zip(*flat)]
    data = {
        "player": p["name"], "map": map_name, "side": side, "phase": phase,
        "rounds": len(pr), "samples": int(len(x)),
        "extent": [round(float(xe[0]), 0), round(float(xe[-1]), 0),
                   round(float(ye[0]), 0), round(float(ye[-1]), 0)],
        "bins": bins, "top_cells": top,
        "radar_overlay": base is not None,
        "basemap": base["png"] if base else None,
        "calibration": ({k: base[k] for k in ("pos_x", "pos_y", "scale", "size")} if base else None),
        "density_note": "颜色为采样帧密度：从该切片内每 16 tick（约 0.25 秒）取一帧，统计落入各网格的存活帧数；越亮表示该位置停留越久，不是击杀/死亡位置。",
    }

    Hm = np.ma.masked_where(H.T <= 0, H.T)
    ax.set_facecolor("white")
    if base:
        img = plt.imread(base["png"])
        ax.imshow(img, extent=base["extent"], origin="upper", aspect="equal",
                  interpolation="bilinear", zorder=0)
        # 低密度网格用低透明度，避免暗色网格遮住雷达底图细节
        vmax = float(H.max()) if H.max() > 0 else 1.0
        alpha = np.clip((H.T / vmax) ** 0.45, 0.0, 0.95)
        alpha = np.where(H.T > 0, np.maximum(alpha, 0.08), 0.0)
        heat = ax.imshow(Hm, origin="lower", extent=[xe[0], xe[-1], ye[0], ye[-1]],
                         cmap="inferno", alpha=alpha, vmin=0.0, vmax=vmax,
                         interpolation="nearest", zorder=3)
        ax.set_xlim(base["extent"][0], base["extent"][1])
        ax.set_ylim(base["extent"][2], base["extent"][3])
        ax.set_xticks([])
        ax.set_yticks([])
        for sp in ax.spines.values():
            sp.set_visible(False)
    else:
        heat = ax.imshow(H.T, origin="lower", extent=[xe[0], xe[-1], ye[0], ye[-1]],
                         cmap="inferno", aspect="auto", zorder=3)
        ax.set_xlabel("world X")
        ax.set_ylabel("world Y")

    if title is None and show_title:
        dir_txt = {"ct": "CT", "t": "T", "all": "全部阵营"}.get(str(side).lower(), str(side))
        title = f"{p['name']}｜{map_name}｜{dir_txt}｜{len(pr)} 回合｜每 16 tick 一帧，n={len(x)}"
    if title:
        ax.set_title(title, fontsize=12.5 if not show_title else 12.5, pad=10)

    cb = None
    if show_colorbar:
        cb = ax.figure.colorbar(heat, ax=ax, fraction=0.038, pad=0.02, shrink=0.80)
        cb.set_label("采样帧数 / 网格（每 16 tick 一帧）", fontsize=9)
        cb.ax.tick_params(labelsize=8)
    return data, cb


def save_single_heatmap(h, p, side, pr, phase, fn, bins: int = 60):
    """保存单面板站位热力图；返回 (data, warnings)。"""
    plt = _plt()
    fig, ax = plt.subplots(figsize=(7.6, 7.6), dpi=160)
    data, _ = draw_heat(ax, h, p, side, pr, phase, bins)
    data["figure_path"] = str(fn)
    fig.tight_layout()
    fig.savefig(fn, facecolor="white")
    plt.close(fig)
    if data["radar_overlay"]:
        warn = []
    else:
        warn = ["热力图为世界坐标密度，未叠加雷达底图；区域名称需人工对照"]
    return data, warn
