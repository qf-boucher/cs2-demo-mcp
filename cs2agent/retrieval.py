"""技能语义检索：把自然语言问题映射到 11 个技能的候选集合（不是 if 路由）。

做法：把每个技能的契约文本（语义描述、详细说明、标签、参数说明、可组合性）与一组
领域示例问法拼成“技能文档”，用 TF-IDF 向量表示（jieba 分词 + 中文字符 bigram + 英文词），
查询时计算余弦相似度并返回 Top-K 候选及分数。最终调用哪个技能仍由 LLM 在候选中决定，
本模块只负责“召回与排序”，不直接执行技能。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

import jieba
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from .skills import SKILL_SPECS, SkillSpec

jieba.setLogLevel(20)

# 每个技能的领域示例问法（由技能契约人工整理，作为查询扩展语料）
EXEMPLARS: dict[str, list[str]] = {
    "list_demos": [
        "我有哪些 Demo？", "本地有哪些比赛文件", "列出所有 Inferno 的 demo",
        "我最近打的比赛在哪", "看看我能分析哪些录像",
    ],
    "load_demo": [
        "打开这份 Demo 看看地图和玩家", "帮我加载 Inferno 的比赛",
        "这场比赛打了几个回合，有哪些玩家", "校验一下这个 demo 是不是炼狱小镇",
        "这个 demo 里都有谁",
    ],
    "duel_stats": [
        "我这场打得怎么样", "我 AWP 行不行", "看看我的 K/D 和 ADR",
        "我 CT 方的首杀和爆头率", "上半场我的击杀和死亡", "我防守时的对枪数据",
        "我的击杀死亡比和每回合伤害", "我拿了几次首杀",
    ],
    "utility_usage": [
        "我道具用得够不够", "闪光有没有效果", "我每回合扔多少颗烟",
        "我的烟雾弹和燃烧弹数量", "我闪光弹平均致盲多久", "我的道具使用统计",
        "我每回合投多少烟和火", "我每回合扔多少颗道具", "我每回合道具投掷数",
    ],
    "utility_pressure": [
        "我的道具有没有压在关键区域", "道具是不是都扔在 B 点",
        "我防守时道具压住包点了吗", "队伍每回合投向炸弹点的道具数", "道具区域分布",
    ],
    "position_heatmap": [
        "我一般站哪", "我守 A 是不是太靠前", "画一下我的站位热力图",
        "我防守时最常出现在什么位置", "我站位分布", "生成站位热图",
    ],
    "exposure_rate": [
        "我是不是总被先手", "我的曝光率高不高", "我架枪距离是否合适",
        "我交火时被先命中的比例", "我中远距离对枪吃亏吗", "我是不是总被先打中",
    ],
    "pro_baseline": [
        "我这个水平和职业比差多少", "我的数据在职业选手里什么水平",
        "和职业基线对标一下", "我的 ADR 离职业平均差多少", "我跟职业选手的差距",
        "我在职业分布里处于什么分位",
    ],
    "economy_timeline": [
        "我这把经济怎么崩的", "强起值不值", "看看双方经济变化和购买类型",
        "我们每回合装备值多少", "全队经济时间线", "各购买类型的回合胜率",
    ],
    "buy_decision_eval": [
        "我是不是经常乱花钱", "我的购买和队友匹配吗",
        "我强起和省钱的回合有哪些", "我每回合花钱比队里中位数多多少", "我的购买决策评价",
        "我每回合平均花多少钱", "我强起多不多", "我花钱和队友经济匹配吗",
    ],
    "clutch_analysis": [
        "我残局行不行", "我的 1vN 残局胜率", "我残局杀了几个人", "我打残局表现如何",
        "我一打多赢了几次",
    ],
}

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_LATIN = re.compile(r"[a-z][a-z0-9_]+")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text)).lower()


def _analyzer(text: str) -> list[str]:
    """TF-IDF 分析器：英文词 + jieba 中文词 + 中文字符 bigram。"""
    text = _norm(text)
    toks: list[str] = []
    toks += _LATIN.findall(text)
    for run in _CJK.findall(text):
        toks += [w for w in jieba.lcut(run) if w.strip()]
        toks += [run[i:i + 2] for i in range(len(run) - 1)]
    return toks


def skill_document(spec: SkillSpec) -> str:
    """技能文档：契约字段 + 领域示例问法。"""
    params = "；".join(f"{k}:{v}" for k, v in spec.params.items())
    parts = [
        spec.summary, spec.description, " ".join(spec.tags), spec.returns,
        spec.composability, params, " ".join(EXEMPLARS.get(spec.name, [])),
    ]
    return " \n ".join(p for p in parts if p)


class SkillRetriever:
    """技能语义检索器（TF-IDF 余弦相似度）。"""

    def __init__(self, specs: list[SkillSpec] | None = None):
        self.specs = specs or SKILL_SPECS
        self.names = [s.name for s in self.specs]
        self.docs = [skill_document(s) for s in self.specs]
        self.vectorizer = TfidfVectorizer(analyzer=_analyzer, sublinear_tf=True)
        self.matrix = self.vectorizer.fit_transform(self.docs)
        self.vocab_size = len(self.vectorizer.vocabulary_)

    def scores(self, query: str) -> np.ndarray:
        qv = self.vectorizer.transform([_norm(query)])
        return cosine_similarity(qv, self.matrix)[0]

    def search(self, query: str, k: int = 5) -> list[dict[str, Any]]:
        """返回按相似度降序的候选技能：[{skill, score, rank, summary}]。"""
        sc = self.scores(query)
        order = np.argsort(sc)[::-1]
        out = []
        for rank, idx in enumerate(order[:k], start=1):
            out.append({"skill": self.names[idx], "score": round(float(sc[idx]), 4),
                        "rank": rank, "summary": self.specs[idx].summary})
        return out

    def candidate_block(self, query: str, k: int = 5) -> str:
        """给 LLM 的候选技能提示块（含分数与一句话语义描述）。"""
        rows = self.search(query, k)
        lines = [f"{i}. {r['skill']}（相似度 {r['score']:.3f}）：{r['summary']}" for i, r in enumerate(rows, 1)]
        return "\n".join(lines)

    def explain(self, query: str, skill: str, top_n: int = 8) -> list[tuple[str, float]]:
        """解释某技能对查询的贡献词项（用于论文/调试展示）。"""
        if skill not in self.names:
            return []
        idx = self.names.index(skill)
        qv = self.vectorizer.transform([_norm(query)]).tocoo()
        dv = self.matrix[idx].tocoo()
        dmap = dict(zip(dv.col.tolist(), dv.data.tolist()))
        contrib = [(self.vectorizer.get_feature_names_out()[c], float(w * dmap.get(c, 0.0)))
                   for c, w in zip(qv.col.tolist(), qv.data.tolist())]
        contrib = [(t, round(s, 4)) for t, s in contrib if s > 0]
        contrib.sort(key=lambda x: -x[1])
        return contrib[:top_n]


_retriever: SkillRetriever | None = None


def get_retriever() -> SkillRetriever:
    global _retriever
    if _retriever is None:
        _retriever = SkillRetriever()
    return _retriever