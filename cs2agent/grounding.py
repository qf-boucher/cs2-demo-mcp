# -*- coding: utf-8 -*-
"""答案证据绑定校验（确定性、可复算，不依赖 LLM）。

输入：最终答案文本 + 本轮所有工具调用结果（来自 MCP 原始返回 / trace 的 result_full）。
输出：引用覆盖率、无依据数值率、引用绑定率、失效引用清单等指标。

判定规则
--------
1. 句子切分：按行、按 。！？!? 切分；【来源: ...】 内部的分隔符不切；同一句里用分号并列的子句不拆开，
   它们共享行尾的引用；Markdown 表格按行。
2. 引用：形如 【来源: skill · source】；一个括号里可用 ；分隔多条引用。
   · skill 必须在本次 trace 中成功调用过（status=ok）；
   · source=summary / rows[metric] / 回合 N / 字段名 必须真实存在于该技能返回中（data 内的字段，
     或 warnings / evidence / error / meta 等顶层字段）。
3. 数值：句中标出的数字（排除引用括号内的内容、列表序号、建议条数）。
   数值“有依据”= 与任一成功工具返回（data / evidence / warnings / error）里的数值在四舍五入后相等，
   或互为百分比/小数换算；推导出的新数值（如自行相减的差值）不算有依据。
4. 指标：
   · citation_coverage       带有效来源引用的数值句 / 全部数值句
   · sentence_citation_coverage 含来源引用的句子 / 全部实质句子
   · unsupported_rate        本轮任何成功工具返回都找不到的数值 / 答案中全部数值
   · binding_rate            带引用数值句中，能在“被引用技能”的返回里找到的数值 / 这些句子中的全部数值
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_CITE_RE = re.compile(r"【\s*来源\s*[:：]\s*([^】]+)】")
# 负号只在前面不是数字/字母/百分号/右括号时才算符号，避免把 "14-12" 的 "-12" 当成负数
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_%)])[+\-−]?\d+(?:,\d{3})*(?:\.\d+)?%?(?![A-Za-z0-9_])")
_UNSIGNED_RE = re.compile(r"(?<![A-Za-z0-9_])\d+(?:,\d{3})*(?:\.\d+)?%?(?![A-Za-z0-9_])")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:\-|]+\|?\s*$")
# 句末标点之后紧跟的来源引用（可带 ** 粗体与空白/换行）归属于前一句
_CITE_AFTER_END_RE = re.compile(
    r"([。！？!?])(\*{0,2})([ \t\r\n]*(?:【\s*来源\s*[:：][^】]+】[*]*[ \t\r\n]*)+)"
)
_EXCLUDE_RES = [
    re.compile(r"^\s*(?:[-*+]|#{1,6})\s+"),
    re.compile(r"^\s*\d+[\.、\)]\s+"),
    re.compile(r"^\s*（\d+）\s*"),
    re.compile(r"\d+\s*(?:[-–~到至]\s*\d+\s*)?条(?:具体|可执行|行动)?(?:建议|结论|行动)"),
    # 四分位标签「25 分位 / 75 分位」里的数字是位置名称而非数据值；「第 59 百分位」这类数值仍计入
    re.compile(r"\d+\s*分位"),
    # 武器名里自带的数字（AK-47 / Glock-18）不是数据
    re.compile(r"(?i)(?<![A-Za-z0-9])(?:AK-47|Glock-18|UMP-45|MAC-10|MP5-SD|CZ75-Auto|R8 Revolver)(?![0-9A-Za-z])"),
]
SKIP_KEYS = {"params", "meta", "trace_id", "elapsed_ms"}


# --------------------------------------------------------------------------- #
# 工具结果 → 数值池 / 回合集合
# --------------------------------------------------------------------------- #

def _add(token: str, pool: list) -> None:
    t = token.replace(",", "").replace("−", "-")
    is_pct = t.endswith("%")
    if is_pct:
        t = t[:-1]
    try:
        pool.append((float(t), is_pct))
    except ValueError:
        pass


def _collect_nums(obj: Any, pool: list) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        pool.append((float(obj), False))
    elif isinstance(obj, str):
        for m in _UNSIGNED_RE.finditer(obj):
            _add(m.group(0), pool)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in SKIP_KEYS:
                continue
            _collect_nums(v, pool)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_nums(v, pool)


def _collect_rounds(obj: Any, out: set) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "round_num" and isinstance(v, (int, float)) and not isinstance(v, bool):
                out.add(int(v))
            _collect_rounds(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_rounds(v, out)


def _result_numbers(result: dict) -> list:
    pool: list = []
    for k in ("data", "evidence", "warnings", "error"):
        if k in result:
            _collect_nums(result[k], pool)
    return pool


def _result_rounds(result: dict) -> set:
    out: set = set()
    _collect_rounds(result.get("data"), out)
    _collect_rounds(result.get("evidence"), out)
    return out


def _prepare(tool_results: list[dict]) -> tuple[dict, dict, dict]:
    """返回 (calls_ok: skill→[result], pools: skill→[(v,is_pct)], rounds: skill→{round_num})."""
    calls_ok: dict[str, list] = {}
    pools: dict[str, list] = {}
    rounds: dict[str, set] = {}
    for tr in tool_results or []:
        res = tr.get("result") if isinstance(tr, dict) and "result" in tr else tr
        if not isinstance(res, dict):
            continue
        name = tr.get("tool") or tr.get("skill") or res.get("skill") or ""
        if not name:
            continue
        if res.get("status") == "error":
            # 失败结果里的错误文案不算“有依据”的事实数据；技能是否被调用仍记录
            calls_ok.setdefault(name, [])
            continue
        calls_ok.setdefault(name, []).append(res)
        pools.setdefault(name, []).extend(_result_numbers(res))
        rounds.setdefault(name, set()).update(_result_rounds(res))
    return calls_ok, pools, rounds


# --------------------------------------------------------------------------- #
# 句子与引用
# --------------------------------------------------------------------------- #

def _split_sentences(answer: str) -> list[str]:
    # 把出现在句末标点之后的引用归位到标点之前（保留换行数，避免合并后续行）
    def _repl(m: re.Match) -> str:
        nl = m.group(2 + 1).count("\n")
        return m.group(2 + 1).strip() + m.group(1) + "\n" * nl

    text = _CITE_AFTER_END_RE.sub(_repl, answer or "")
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        if _TABLE_SEP_RE.match(line):
            continue
        if line.startswith("|") and line.count("|") >= 2:
            out.append(line)
            continue
        buf, depth = "", 0
        for ch in line:
            buf += ch
            if ch == "【":
                depth += 1
            elif ch == "】":
                depth = max(0, depth - 1)
            elif depth == 0 and ch in "。！？!?":
                if buf.strip():
                    out.append(buf.strip())
                buf = ""
        if buf.strip():
            out.append(buf.strip())
    return out


def _parse_citations(sentence: str) -> list[dict]:
    cites: list[dict] = []
    for m in _CITE_RE.finditer(sentence):
        body = m.group(1)
        prev_skill: str | None = None
        for part in re.split(r"[；;]", body):
            part = part.strip()
            if not part:
                continue
            seg = re.split(r"[·•]", part, maxsplit=1)
            if len(seg) == 2:
                first = seg[0].strip().lower()
                mm = re.search(r"[a-z_]+", first)
                skill = mm.group(0) if mm else first
                source = seg[1].strip()
            elif prev_skill and re.match(
                    r"(?i)^(rows\[|回合|summary\b|per_round\b|by_[a-z_]+|winrate_by_buy_type\b|scope\b|"
                    r"warnings\b|evidence\b|data\b|error\b|meta\b|clutches\b)", part):
                # 同一括号内续写的来源（如 "pro_baseline · rows[kd]; rows[adr]"）继承前一条的技能名
                skill, source = prev_skill, part
            else:
                first = part.lower()
                mm = re.search(r"[a-z_]+", first)
                skill = mm.group(0) if mm else first
                source = ""
            prev_skill = skill
            cites.append({"skill": skill, "source": source, "raw": m.group(0)})
    return cites


def _validate_citation(c: dict, calls_ok: dict, rounds: dict) -> str | None:
    skill, src = c["skill"], c["source"]
    if skill not in calls_ok or not calls_ok[skill]:
        return f"技能 {skill} 本轮未成功调用"
    s = src.strip()
    if not s:
        return None
    datas = [r.get("data") or {} for r in calls_ok[skill]]
    m = re.search(r"回合\s*(\d+)", s)
    if m:
        n = int(m.group(1))
        if n not in rounds.get(skill, set()):
            return f"回合 {n} 未出现在 {skill} 的返回中"
        return None
    m = re.search(r"rows\[\s*([A-Za-z_]+)\s*\]", s)
    if m:
        metric = m.group(1)
        for data in datas:
            rows = data.get("rows") if isinstance(data, dict) else None
            if isinstance(rows, list) and metric in {r.get("metric") for r in rows if isinstance(r, dict)}:
                return None
        return f"rows[{metric}] 不在 {skill} 返回的 rows 中"
    m = re.match(r"([A-Za-z_]+)", s)
    if m:
        k = m.group(1)
        in_data = any(isinstance(d, dict) and k in d for d in datas)
        in_top = any(isinstance(r, dict) and k in r for r in calls_ok[skill])
        if k == "data" or in_data or in_top:
            return None
        return f"字段 {k} 不在 {skill} 的返回中"
    return None


# --------------------------------------------------------------------------- #
# 数值提取与匹配
# --------------------------------------------------------------------------- #

def _extract_numbers(sentence_no_cites: str) -> list[dict]:
    scan = sentence_no_cites
    for rx in _EXCLUDE_RES:
        scan = rx.sub(" ", scan)
    scan = scan.replace("*", "").replace("`", "")
    nums = []
    for m in _NUM_RE.finditer(scan):
        tok = m.group(0)
        t = tok.replace(",", "").replace("−", "-")
        pct = t.endswith("%")
        if pct:
            t = t[:-1]
        try:
            v = float(t)
        except ValueError:
            continue
        dec = len(t.split(".")[1]) if "." in t else 0
        nums.append({"token": tok, "value": v, "decimals": dec, "percent": pct})
    return nums


def _num_match(x: float, dec: int, pct: bool, pool: list) -> bool:
    for b, b_pct in pool:
        cands = [b]
        if pct:
            cands.append(b * 100.0)
        if b_pct:
            cands.append(b / 100.0)
        for c in cands:
            if abs(round(c, dec) - x) < 1e-9:
                return True
    return False


# --------------------------------------------------------------------------- #
# 主校验
# --------------------------------------------------------------------------- #

def verify_answer(answer: str, tool_results: list[dict]) -> dict:
    calls_ok, pools, rounds = _prepare(tool_results)
    all_pool: list = []
    for p in pools.values():
        all_pool.extend(p)

    sentences = _split_sentences(answer or "")
    numeric_claims = cited_numeric = 0
    numbers_total = numbers_supported = 0
    cited_claim_numbers = bound_numbers = 0
    invalid: list[dict] = []
    unsupported_examples: list[dict] = []
    unbound_examples: list[dict] = []
    substantive = cited_sentences = 0

    for sen in sentences:
        cites = _parse_citations(sen)
        no_cites = _CITE_RE.sub(" ", sen)
        nums = _extract_numbers(no_cites)
        plain = re.sub(r"[|#*`\-:,，。\s]", "", no_cites)
        is_substantive = len(plain) >= 6 and bool(re.search(r"[\u4e00-\u9fffA-Za-z]", plain))
        if is_substantive:
            substantive += 1
        # 引用合法性（每句每条都查，避免同一错误重复计）
        valid_skills = set()
        for c in cites:
            reason = _validate_citation(c, calls_ok, rounds)
            if reason:
                invalid.append({"skill": c["skill"], "source": c["source"], "reason": reason,
                                "sentence": sen[:140]})
            else:
                valid_skills.add(c["skill"])
        if cites and valid_skills and is_substantive:
            cited_sentences += 1
        if not nums:
            continue
        numeric_claims += 1
        if valid_skills:
            cited_numeric += 1
        cited_pool: list = []
        for sk in valid_skills:
            cited_pool.extend(pools.get(sk, []))
        for n in nums:
            numbers_total += 1
            sup = _num_match(n["value"], n["decimals"], n["percent"], all_pool)
            if sup:
                numbers_supported += 1
            else:
                unsupported_examples.append({"number": n["token"], "sentence": sen[:160]})
            if valid_skills:
                cited_claim_numbers += 1
                if _num_match(n["value"], n["decimals"], n["percent"], cited_pool):
                    bound_numbers += 1
                else:
                    unbound_examples.append({"number": n["token"], "cited": sorted(valid_skills),
                                             "sentence": sen[:160]})

    def rate(a: int, b: int) -> float:
        return round(a / b, 4) if b else 0.0

    return {
        "answer_chars": len(answer or ""),
        "sentences": len(sentences),
        "substantive_sentences": substantive,
        "cited_sentences": cited_sentences,
        "sentence_citation_coverage": rate(cited_sentences, substantive),
        "numeric_claims": numeric_claims,
        "cited_numeric_claims": cited_numeric,
        "citation_coverage": rate(cited_numeric, numeric_claims),
        "numbers_total": numbers_total,
        "numbers_supported": numbers_supported,
        "unsupported_numbers": numbers_total - numbers_supported,
        "unsupported_rate": rate(numbers_total - numbers_supported, numbers_total),
        "cited_claim_numbers": cited_claim_numbers,
        "bound_numbers": bound_numbers,
        "binding_rate": rate(bound_numbers, cited_claim_numbers),
        "invalid_citations": invalid[:20],
        "invalid_citation_count": len(invalid),
        "unsupported_examples": unsupported_examples[:10],
        "cited_not_grounded_examples": unbound_examples[:10],
        "tools_called": sorted(k for k in calls_ok if calls_ok[k]),
    }


def aggregate(reports: list[dict]) -> dict:
    """把多条 trace 的校验报告按加权方式汇总（总分子/总分母）。"""
    keys_num = ["substantive_sentences", "cited_sentences", "numeric_claims", "cited_numeric_claims",
                "numbers_total", "numbers_supported", "unsupported_numbers", "cited_claim_numbers",
                "bound_numbers", "invalid_citation_count"]
    tot = {k: int(sum((r.get(k) or 0) for r in reports)) for k in keys_num}

    def rate(a: int, b: int) -> float:
        return round(a / b, 4) if b else 0.0

    return {
        "answers": len(reports),
        "numeric_claims": tot["numeric_claims"],
        "cited_numeric_claims": tot["cited_numeric_claims"],
        "citation_coverage": rate(tot["cited_numeric_claims"], tot["numeric_claims"]),
        "substantive_sentences": tot["substantive_sentences"],
        "cited_sentences": tot["cited_sentences"],
        "sentence_citation_coverage": rate(tot["cited_sentences"], tot["substantive_sentences"]),
        "numbers_total": tot["numbers_total"],
        "numbers_supported": tot["numbers_supported"],
        "unsupported_numbers": tot["unsupported_numbers"],
        "unsupported_rate": rate(tot["unsupported_numbers"], tot["numbers_total"]),
        "cited_claim_numbers": tot["cited_claim_numbers"],
        "bound_numbers": tot["bound_numbers"],
        "binding_rate": rate(tot["bound_numbers"], tot["cited_claim_numbers"]),
        "invalid_citation_count": tot["invalid_citation_count"],
    }


def load_results_from_trace(trace_path: str | Path) -> list[dict]:
    """从 trace JSONL 里取出每次 tool_call 的完整结果（优先 result_full，旧 trace 用 result_excerpt）。"""
    out: list[dict] = []
    p = Path(trace_path)
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("event") != "tool_call":
            continue
        name = rec.get("tool")
        res = rec.get("result_full")
        if res is None and rec.get("result_excerpt"):
            try:
                res = json.loads(rec["result_excerpt"])
            except Exception:
                res = None
        if isinstance(res, dict):
            out.append({"tool": name, "args": rec.get("args"), "result": res})
    return out
