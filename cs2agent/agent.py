"""Agent 主循环：DeepSeek function calling → MCP Server（stdio）→ 条件分支 / 失败重试降级 → trace_id JSONL 日志。

设计要点
- 技能选择完全由 LLM 决定：每轮把语义检索 Top-K 候选（仅作召回提示）与 MCP 工具清单交给模型，
  模型输出 tool_calls 后由本模块经 MCP stdio 真正调用，不写固定 if 路由。
- 槽位状态（SlotState）由 slots.py 做确定性抽取；缺失或歧义时先向用户追问（不猜测）。
- 日志：每次请求 / 每次工具调用 / 最终答案写 JSONL，带 trace_id、耗时、参数与状态；绝不记录 API Key。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from . import config
from .grounding import verify_answer
from .retrieval import get_retriever
from .skills import call_skill
from .slots import (
    SlotState, followup_question, missing_slots, resolve_demo,
)

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "system_prompt.md"
LOG_DIR = config.DATA / "logs" / "traces"

MAX_TOOL_CHARS = 7000
MAX_STEPS = 10

# 5.4 消融变体：默认 full 完全保留阶段三/五已验证行为；其余三个只切换
# 受控开关。variants 的自由文本提示词独立存放，full 的 canonical prompt 不改。
ABLATION_VARIANTS: tuple[str, ...] = ("full", "no_dynamic", "no_grounding", "no_followup")
PROMPT_FILES: dict[str, str] = {
    "full": "system_prompt.md",
    "no_dynamic": "system_prompt_no_dynamic.md",
    "no_grounding": "system_prompt_no_grounding.md",
    "no_followup": "system_prompt_no_followup.md",
}
ABLATION_FLAGS: dict[str, dict[str, bool]] = {
    "full": {"candidate_hints": True, "runtime_context": True, "followup": True, "grounding_in_prompt": True},
    "no_dynamic": {"candidate_hints": False, "runtime_context": False, "followup": False, "grounding_in_prompt": True},
    "no_grounding": {"candidate_hints": True, "runtime_context": True, "followup": True, "grounding_in_prompt": False},
    "no_followup": {"candidate_hints": True, "runtime_context": True, "followup": False, "grounding_in_prompt": True},
}


def validate_variant(variant: str) -> str:
    if variant not in ABLATION_FLAGS:
        raise ValueError(f"未知变体 {variant!r}；可选: {', '.join(ABLATION_VARIANTS)}")
    return variant


def variant_flags(variant: str) -> dict[str, bool]:
    """返回某变体的受控开关副本（不修改全局定义）。"""
    return dict(ABLATION_FLAGS[validate_variant(variant)])


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def load_system_prompt(variant: str = "full") -> str:
    variant = validate_variant(variant)
    return (PROMPT_PATH.parent / PROMPT_FILES[variant]).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# MCP 客户端（stdio）
# --------------------------------------------------------------------------- #

class MCPToolClient:
    """通过官方 MCP Python SDK 以 stdio 方式调用 cs2agent.mcp_server。"""

    def __init__(self) -> None:
        self._session = None
        self._stack = None
        self.tools: list[dict] = []
        self.server_info: dict = {}

    async def __aenter__(self) -> "MCPToolClient":
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable, args=["-m", "cs2agent.mcp_server"], env=None,
        )
        self._stack = AsyncExitStack()
        read, write = await self._stack.enter_async_context(stdio_client(params))
        self._session = await self._stack.enter_async_context(ClientSession(read, write))
        init = await self._session.initialize()
        si = getattr(init, "server_info", None) or getattr(init, "serverInfo")
        self.server_info = {"name": si.name, "version": si.version}
        listed = await self._session.list_tools()
        self.tools = []
        for t in listed.tools:
            schema = dict(t.input_schema or {"type": "object", "properties": {}})
            schema.pop("title", None)
            props = {}
            for k, v in (schema.get("properties") or {}).items():
                v = dict(v) if isinstance(v, dict) else v
                if isinstance(v, dict):
                    v.pop("title", None)
                props[k] = v
            schema["properties"] = props
            self.tools.append({
                "type": "function",
                "function": {"name": t.name, "description": t.description or "", "parameters": schema},
            })
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._stack is not None:
            await self._stack.aclose()

    async def call(self, name: str, arguments: dict) -> dict:
        res = await self._session.call_tool(name, arguments)
        text = res.content[0].text if res.content else ""
        try:
            return json.loads(text)
        except Exception:
            return {"status": "error", "skill": name,
                    "error": {"code": "BAD_MCP_PAYLOAD", "message": str(text)[:500], "detail": {}}}


# --------------------------------------------------------------------------- #
# DeepSeek 客户端
# --------------------------------------------------------------------------- #

class DeepSeekClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, temperature: float = 0.0) -> None:
        self.api_key = api_key or config.DEEPSEEK_API_KEY
        self.base_url = (base_url or config.DEEPSEEK_BASE_URL).rstrip("/")
        self.model = model or config.DEEPSEEK_MODEL
        self.temperature = temperature

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             max_tokens: int = 1800) -> dict:
        if not self.api_key:
            raise RuntimeError("DEEPSEEK_API_KEY 未配置（检查项目根目录 .env）")
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        body: dict[str, Any] = {"model": self.model, "messages": messages,
                                "temperature": self.temperature, "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        r = requests.post(self.base_url + "/chat/completions", headers=headers, json=body, timeout=120)
        r.raise_for_status()
        data = r.json()
        msg = data["choices"][0]["message"]
        return {"message": msg, "finish_reason": data["choices"][0].get("finish_reason"),
                "usage": data.get("usage", {}), "model_returned": data.get("model")}


# --------------------------------------------------------------------------- #
# Trace 日志
# --------------------------------------------------------------------------- #

class Trace:
    """单个 trace_id 的 JSONL 日志（不记录密钥）。"""

    def __init__(self, user_text: str, transport: str, variant: str = "full") -> None:
        self.trace_id = uuid.uuid4().hex[:16]
        self.started = time.perf_counter()
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.path = LOG_DIR / f"{self.trace_id}.jsonl"
        self._seq = 0
        self.events: list[dict] = []
        self.write("trace_start", {"user_text": user_text, "transport": transport,
                                   "variant": variant, "ablation_flags": variant_flags(variant)})

    def write(self, event: str, payload: dict) -> None:
        self._seq += 1
        rec = {"trace_id": self.trace_id, "seq": self._seq, "ts": _now(), "event": event, **payload}
        self.events.append(rec)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def finish(self, **payload: Any) -> None:
        payload.setdefault("elapsed_ms", round((time.perf_counter() - self.started) * 1000))
        self.write("trace_end", payload)


# --------------------------------------------------------------------------- #
# Agent
# --------------------------------------------------------------------------- #

@dataclass
class AgentResult:
    trace_id: str
    answer: str
    status: str                     # ok / followup / error
    tool_calls: list[dict] = field(default_factory=list)
    slots: dict = field(default_factory=dict)
    followup: str | None = None
    log_path: str | None = None
    grounding: dict = field(default_factory=dict)
    variant: str = "full"


class CS2Agent:
    def __init__(self, llm: DeepSeekClient | None = None, retriever=None,
                 max_steps: int = MAX_STEPS, variant: str = "full") -> None:
        self.llm = llm or DeepSeekClient()
        self.retriever = retriever or get_retriever()
        self.max_steps = max_steps
        self.variant = validate_variant(variant)
        self.flags = variant_flags(self.variant)

    # ---- 辅助 ---------------------------------------------------------------
    @staticmethod
    def _demos() -> list[dict]:
        r = call_skill("list_demos", {"limit": 50})
        return r["data"]["demos"] if r.get("status") == "ok" else []

    @staticmethod
    def _players_of(demo: str) -> list[str] | None:
        r = call_skill("load_demo", {"demo": demo})
        if r.get("status") == "ok":
            return [p["name"].strip() for p in r["data"]["players"]]
        return None

    def _runtime_context(self, state: SlotState, demos: list[dict],
                         players: list[str] | None) -> str:
        lines = ["## 本轮运行时上下文（由系统维护，不是用户的话）"]
        s = state.to_dict()
        shown = {k: s.get(k) for k in ("demo", "map", "player", "side", "half", "rounds") if s.get(k)}
        lines.append("当前槽位：" + (json.dumps(shown, ensure_ascii=False) if shown else "（空）"))
        if state.pending:
            lines.append("上一轮追问待补：" + json.dumps(state.pending, ensure_ascii=False))
        if demos:
            lines.append("可用 Demo：" + "；".join(
                f"{d['file']}（{d.get('map_hint') or '?'}）" for d in demos))
        if players:
            lines.append("当前 Demo 玩家名单：" + "、".join(players))
        return "\n".join(lines)

    def _candidate_block(self, query: str) -> str:
        cands = self.retriever.search(query, k=5)
        lines = ["## 技能检索候选（TF-IDF 语义召回，仅供参考，最终由你决定调用哪些技能）"]
        for c in cands:
            lines.append(f"- {c['skill']}（相似度 {c['score']:.3f}）：{c['summary']}")
        return "\n".join(lines)

    def _need_followup(self, state: SlotState, text: str, demos: list[dict],
                       players: list[str] | None) -> tuple[bool, list[str], str | None]:
        """确定性判断是否必须先追问（信息不足 / 歧义），返回 (是否追问, 缺槽, 追问文本)。"""
        candidates = self.retriever.search(text, k=5)
        top = candidates[0] if candidates else None
        if top and top["skill"] == "list_demos" and top["score"] >= 0.12:
            return False, [], None
        # 只以主召回技能（top-1）的必需槽位作为追问门控依据。
        # 次召回只是可能的辅助技能，不应把它们的槽位需求强加给当前问题：
        # 例如“这场一共多少回合”主召回 load_demo（只需 demo），次召回的
        # duel_stats 需要 player，但该元数据问题并不需要玩家。
        primary = candidates[0]["skill"] if candidates else None
        need = missing_slots([primary], state) if primary else []
        if "demo" in need:
            r = resolve_demo(text, demos)
            if r["ambiguous"] and r["candidates"]:
                menu = "\n".join(f"{i+1}. {f}" for i, f in enumerate(r["candidates"]))
                return True, need, f"你提到的地图有多场比赛，请确认是哪一场：\n{menu}"
            return True, need, followup_question(need, demos, players)
        if "player" in need:
            if state.player_candidates:
                menu = "\n".join(f"{i+1}. {p}" for i, p in enumerate(state.player_candidates))
                return True, need, f"玩家名存在多个候选，请确认是哪一位：\n{menu}"
            return True, need, followup_question(need, None, players)
        return False, need, None

    def _apply_pending_reply(self, state: SlotState, text: str, demos: list[dict]) -> bool:
        """用户对上一轮追问的回复：按 pending 解析序号 / 候选名。返回是否已消费该回复。"""
        need = state.pending
        stripped = text.strip()
        if not need:
            return False
        # 候选玩家按序号或名字
        if "player" in need and state.player_candidates:
            cands = state.player_candidates
            m = re.fullmatch(r"(?:第)?\s*(\d+)\s*(?:个|位|号)?", stripped)
            if m and 1 <= int(m.group(1)) <= len(cands):
                state.player = cands[int(m.group(1)) - 1]
                state.player_candidates = []
                state.pending = [s for s in need if s != "player"]
                state.history.append({"text": text, "changed": {"player": state.player}})
                return True
            for c in cands:
                if stripped.lower() == c.lower():
                    state.player = c
                    state.player_candidates = []
                    state.pending = [s for s in need if s != "player"]
                    state.history.append({"text": text, "changed": {"player": state.player}})
                    return True
        # Demo 候选按序号
        if "demo" in need and state.demo_candidates:
            cands = state.demo_candidates
            m = re.fullmatch(r"(?:第)?\s*(\d+)\s*(?:场|个|号)?", stripped)
            if m and 1 <= int(m.group(1)) <= len(cands):
                state.demo = cands[int(m.group(1)) - 1]
                d = next((x for x in demos if x["file"] == state.demo), None)
                if d and d.get("map_hint"):
                    state.map = d["map_hint"]
                state.demo_candidates = []
                state.pending = [s for s in need if s != "demo"]
                state.history.append({"text": text, "changed": {"demo": state.demo}})
                return True
        return False

    def _build_followup_prompt(self, user_text: str, state: SlotState, need: list[str],
                               demos: list[dict], fallback: str) -> list[dict]:
        ctx = self._runtime_context(state, demos, None)
        user = (f"用户说：「{user_text}」\n{ctx}\n\n当前缺少必要信息：{need}。请用自然、简洁的中文向用户追问，"
                f"列出候选；不要编造，不要调用工具。可参考的确定性候选文本：\n{fallback}")
        return [{"role": "system", "content": "你是 CS2 Demo 诊断助手，负责在信息不足时向用户追问。只输出追问文本。"},
                {"role": "user", "content": user}]

    # ---- 主流程 -------------------------------------------------------------
    async def chat(self, user_text: str, state: SlotState | None = None,
                   transport: str = "mcp") -> AgentResult:
        state = state or SlotState()
        trace = Trace(user_text, transport, self.variant)
        demos = self._demos()
        players = self._players_of(state.demo) if state.demo else None

        consumed = (self._apply_pending_reply(state, user_text, demos)
                    if self.flags["followup"] else False)
        if not consumed:
            changed = state.update_from_text(user_text, demos, players)
        else:
            changed = state.history[-1]["changed"]
        trace.write("slots_updated", {"changed": changed,
                                      "slots": {k: v for k, v in state.to_dict().items() if k != "history"}})

        if self.flags["followup"]:
            must_ask, need, question = self._need_followup(state, user_text, demos, players)
        else:
            # 关闭追问的变体：缺参仍保留槽位日志，但直接进入 function calling，
            # 由模型在完整工具表下 best-effort 处理，不产出 followup。
            must_ask, need, question = False, [], None
        if must_ask:
            answer = question
            try:
                r = await asyncio.to_thread(self.llm.chat,
                                            self._build_followup_prompt(user_text, state, need, demos, question),
                                            None, 400)
                txt = (r["message"].get("content") or "").strip()
                if txt:
                    answer = txt
                trace.write("llm_followup", {"usage": r.get("usage"), "answer": answer})
            except Exception as e:
                trace.write("llm_followup_failed", {"error": f"{type(e).__name__}: {e}"})
            state.pending = list(need)
            trace.finish(status="followup", answer=answer, missing=need)
            return AgentResult(trace.trace_id, answer, "followup", [], state.to_dict(), answer, str(trace.path),
                               variant=self.variant)

        # ---- LLM function calling 主循环 ----
        cand_block = self._candidate_block(user_text) if self.flags["candidate_hints"] else ""
        ctx_block = self._runtime_context(state, demos, players) if self.flags["runtime_context"] else ""
        # full / no_grounding / no_followup 的拼接顺序与原实现完全一致；
        # no_dynamic 只发送用户原话，不注入候选或槽位上下文。
        message_parts = [user_text]
        if ctx_block:
            message_parts.append(ctx_block)
        if cand_block:
            message_parts.append(cand_block)
        messages: list[dict] = [{"role": "system", "content": load_system_prompt(self.variant)},
                                {"role": "user", "content": "\n\n".join(message_parts)}]
        candidate_skills = ([c["skill"] for c in self.retriever.search(user_text, k=5)]
                            if self.flags["candidate_hints"] else [])
        trace.write("llm_input", {"variant": self.variant, "ablation_flags": self.flags,
                                  "candidate_skills": candidate_skills,
                                  "runtime_context_injected": bool(ctx_block),
                                  "candidate_hints_injected": bool(cand_block),
                                  "system_prompt_chars": len(messages[0]["content"])})

        async with MCPToolClient() as tools_client:
            trace.write("mcp_ready", {"transport": transport, "server": tools_client.server_info,
                                      "tool_names": [t["function"]["name"] for t in tools_client.tools]})
            tool_calls_log: list[dict] = []
            trace_results: list[dict] = []      # 本 trace 的完整工具结果，供证据绑定核验复算
            answer = ""
            status = "ok"
            for step in range(1, self.max_steps + 1):
                t0 = time.perf_counter()
                try:
                    resp = await asyncio.to_thread(self.llm.chat, messages, tools_client.tools)
                except Exception as e:
                    trace.write("llm_error", {"step": step, "error": f"{type(e).__name__}: {e}"})
                    trace.finish(status="error", error=f"LLM 调用失败: {type(e).__name__}: {e}")
                    return AgentResult(trace.trace_id, f"模型调用失败：{type(e).__name__}: {e}", "error",
                                       tool_calls_log, state.to_dict(), None, str(trace.path),
                                       variant=self.variant)
                llm_ms = round((time.perf_counter() - t0) * 1000)
                msg = resp["message"]
                calls = msg.get("tool_calls") or []
                trace.write("llm_response", {"step": step, "finish_reason": resp.get("finish_reason"),
                                             "content": msg.get("content"), "tool_calls": calls,
                                             "usage": resp.get("usage"), "elapsed_ms": llm_ms,
                                             "model_returned": resp.get("model_returned")})
                assistant_msg: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
                if calls:
                    assistant_msg["tool_calls"] = calls
                messages.append(assistant_msg)
                if not calls:
                    answer = (msg.get("content") or "").strip()
                    break
                for c in calls:
                    fn = c.get("function") or {}
                    name = fn.get("name")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be object")
                    except Exception:
                        rec = {"step": step, "tool": name, "args_raw": str(raw_args)[:300],
                               "status": "error", "error_code": "BAD_ARGUMENTS_JSON"}
                        tool_calls_log.append(rec)
                        trace.write("tool_call", rec)
                        messages.append({"role": "tool", "tool_call_id": c.get("id"), "content": json.dumps(
                            {"status": "error", "error": {"code": "BAD_ARGUMENTS_JSON",
                                                          "message": "参数不是合法 JSON 对象"}}, ensure_ascii=False)})
                        continue
                    t1 = time.perf_counter()
                    try:
                        result = await tools_client.call(name, args)
                    except Exception as e:
                        result = {"status": "error", "skill": name,
                                  "error": {"code": "MCP_CALL_FAILED", "message": f"{type(e).__name__}: {e}", "detail": {}}}
                    tool_ms = round((time.perf_counter() - t1) * 1000)
                    rec = {"step": step, "tool": name, "args": args, "status": result.get("status"),
                           "error_code": (result.get("error") or {}).get("code"), "elapsed_ms": tool_ms}
                    tool_calls_log.append(rec)
                    trace_results.append({"tool": name, "args": args, "result": result})
                    trace.write("tool_call", {**rec, "result_excerpt": _excerpt(result), "result_full": result})
                    content = json.dumps(result, ensure_ascii=False, default=str)
                    if len(content) > MAX_TOOL_CHARS:
                        content = content[:MAX_TOOL_CHARS] + "…(truncated)"
                    messages.append({"role": "tool", "tool_call_id": c.get("id"), "content": content})
                if step == self.max_steps:
                    status = "max_steps"
                    answer = answer or "已达到最大工具调用步数，未能生成最终结论。"
            grounding_report = (verify_answer(answer, trace_results)
                                if answer and status in ("ok", "max_steps") else {})
            trace.write("grounding_report", grounding_report)
            trace.finish(status=status, answer=answer, tool_calls=tool_calls_log,
                         slots={k: v for k, v in state.to_dict().items() if k != "history"},
                         grounding=grounding_report)
            return AgentResult(trace.trace_id, answer, status, tool_calls_log, state.to_dict(), None,
                               str(trace.path), grounding_report, self.variant)


def _excerpt(result: dict, limit: int = 600) -> str:
    try:
        s = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        s = str(result)
    return s[:limit]


# --------------------------------------------------------------------------- #
# 多轮会话封装（命令行与场景脚本用）
# --------------------------------------------------------------------------- #

class AgentSession:
    def __init__(self, agent: CS2Agent | None = None, variant: str = "full") -> None:
        validate_variant(variant)
        if agent is not None:
            if variant != "full" and variant != agent.variant:
                raise ValueError(f"AgentSession variant={variant!r} 与注入的 agent.variant={agent.variant!r} 不一致")
            self.agent = agent
        else:
            self.agent = CS2Agent(variant=variant)
        self.state = SlotState()
        self.turns: list[dict] = []

    async def send(self, text: str) -> AgentResult:
        res = await self.agent.chat(text, self.state, transport="mcp")
        self.turns.append({"user": text, "trace_id": res.trace_id, "status": res.status, "answer": res.answer})
        return res
