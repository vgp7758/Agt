"""LLMClient —— 对大模型调用的统一封装。

之后所有模块（会话记忆、工具调用、Agent 主循环）都通过这个类跟模型打交道。
职责：
  - 集中管理模型名 / base_url / 默认参数；
  - 自动拆出推理模型的 reasoning_content；
  - 解析 tool_calls 成干净结构；
  - 内置"空响应 → 指数退避重试"，应对限流/服务波动。
"""
from __future__ import annotations

import copy
import json
import logging
import re
import time
import threading
import weakref
import contextvars
from dataclasses import dataclass, field
from typing import Callable, Optional

from openai import (OpenAI, RateLimitError, APITimeoutError, APIConnectionError,
                    BadRequestError, InternalServerError, APIStatusError,
                    PermissionDeniedError, AuthenticationError, NotFoundError)

import config

_LOG = logging.getLogger("agt.llm")  # 直接用标准 logging（不 import log.py）；handler 由 agent 配置时挂到 agt root

# 当前 LLM 调用场景（线程隔离）：react·_main_ / hook:before_turn·wiki_auto_query·_main_ / recap·wiki-updater_3 ...
# chat() 进入时 set、finally reset——sink（日志面板）emit 时读取，把"谁发起的这次调用"附到日志尾部。
# 用 ContextVar 而非 client 实例属性：utility client 被主/子 Agent/工作流线程并发共用，实例属性会互相覆盖。
_SCENE_CTX: contextvars.ContextVar = contextvars.ContextVar("agt_llm_scene", default="")

# hook 线程环境 scene（线程隔离）：agent._run_hooks 执行钩子工作流前 set——该线程内所有
# LLM 调用（含 get_llm 建的 per-model 独立 client）无参 chat() 都继承此 scene。
# 取代旧 _scene_override 实例属性：sync/async 钩子并发共用 utility client，实例属性互相
# 覆盖 → llm_calls 张冠李戴（2026-08-31·21:54 wiki 的回退调用戴着 recap_gen 的 scene 落账，
# 误诊为「LLM 节点选型不生效」）。独立 client 不再继承不到 scene（旧法只挂 ctx.llm）。
_HOOK_SCENE: contextvars.ContextVar = contextvars.ContextVar("agt_hook_scene", default="")
# react 轮/步标记（线程隔离）：chat(turn=, step=) 进入时 set、finally reset——_record_call
# 读取。同因弃用实例属性 _turnstep_ctx（并发 chat 互相置 None）。
_TURNSTEP_CTX: contextvars.ContextVar = contextvars.ContextVar("agt_llm_turnstep", default=None)
# react 调用链覆盖（用户裁定 2026-09-15）：Agent 自己的回退策略（.yml 声明的 / 无声明=无回退）
# 只对 react 主调用生效——通过 chat(_chain=[...]) 传入（或 None=无链），不写实例状态。
# 线程隔离：钩子/工作流/子 Agent 各自线程内取值，互不干扰。
_CHAIN_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("agt_llm_chain_override", default=None)

# 插话立刻响应（设置页 interrupt_mode=immediate）：react 主调用可传 cancel_event（threading.Event）。
# 置位后流式读取中途抛 LLMCancelled，agent 捕获后清事件、带插话重推本步。
# 继承 BaseException 而非 Exception——确保回退链的所有 `except Exception` 不会截住它继续换模型重试。
# 用 ContextVar 而非实例属性：utility client 被多线程共用，实例属性会互相覆盖（同 _SCENE_CTX 的理由）。
class LLMCancelled(BaseException):
    """本次 LLM 调用被用户插话取消（立刻响应模式）。携带已收到的部分文本供 UI 可选展示。"""

    def __init__(self, partial: str = ""):
        super().__init__("LLM 调用被用户插话取消")
        self.partial = partial


_CANCEL_CTX: contextvars.ContextVar = contextvars.ContextVar("agt_llm_cancel_event", default=None)

# ===== 前端日志面板通道：把 WARNING/ERROR 级日志转发给 UI（回退/限流/截断等此前只进文件）=====
_LOG_SINKS: list = []          # callable(level_str, msg, scene)——由 build_agent 注册（主 Agent 的 llm_log 事件广播）
_LOG_SINK_HANDLER = None


class _SinkHandler(logging.Handler):
    """捕获 INFO+ 记录转发给 UI sink（文件日志照常由 root handler 写，二者并存）。
    尾部附 scene（ContextVar 线程隔离读取）——日志面板显示这条限流/回退是哪个 agent/工作流发起的。
    INFO 放行是为 agt.session 的毕业/折叠事件（"轮边界计划：升档 X 档 + 折叠 N 轮"等）进面板
    ——上下文工程事件对用户可观测（用户提案 2026-08-30：日志分消息/警告/错误三级）。"""

    def emit(self, record):
        if record.levelno < logging.INFO:
            return
        msg = record.getMessage()
        lvl = ("error" if record.levelno >= logging.ERROR
               else "warn" if record.levelno >= logging.WARNING else "info")
        try:
            scene = _SCENE_CTX.get("")
        except Exception:
            scene = ""
        for fn in list(_LOG_SINKS):
            try:
                fn(lvl, msg, scene)
            except Exception:
                pass


def set_log_sink(fn) -> None:
    """注册一个日志转发回调（level ∈ {info,warn,error}）。惰性安装 handler；幂等（不重复注册）。
    handler 挂在 **agt 包 logger** 上（2026-11-12 修）：此前只挂 agt.llm + agt.session，其它
    子 logger（agt.agent / agt.workflow / agt.multiagent …）的 INFO+ 记录根本到不了面板——
    "♻️ 已采用 X 档位建档"这类 agent 侧上下文工程事件因此静默丢失。挂包级后全部子 logger 经
    propagate 汇入（文件日志照常由 root handler 写，二者并存）。"""
    global _LOG_SINK_HANDLER
    if _LOG_SINK_HANDLER is None:
        _LOG_SINK_HANDLER = _SinkHandler()
        logging.getLogger("agt").addHandler(_LOG_SINK_HANDLER)
    if fn not in _LOG_SINKS:
        _LOG_SINKS.append(fn)

# —— max_tokens 默认值与截断重试上限 ——
# 推理模型 reasoning 可能很长；若不设 max_tokens 会用 provider 默认值（有的很小），导致 reasoning
# 吃光预算、content 空/半截（finish_reason=length）。这里给推理模型一个宽裕默认，并在检测到
# finish_reason=length 时加倍重试（封顶 _MAX_TOKENS_CAP）。
_REASONING_DEFAULT_MAX_TOKENS = 8192
_MAX_TOKENS_CAP = 16384

# —— 超长 reasoning 瘦身（2026-12-05 用户裁定）——
# 推理模型陷入思考循环时 reasoning 可顶满 max_tokens（实测 108735 字符 / 65k token），
# 写进 history 后每轮请求体膨胀到几十万~上百万字符，直接压垮上游（basalt 400 invalid json）。
# 截断在 _postprocess_response（所有响应的统一出口）做，早于 Agent 存 Step / answer_reasoning，
# 因此 events.jsonl、history 投影、recall、向量索引全部自动受益；_record_call 在其之前记录
# 原始长度，诊断信息不丢。策略：超阈值只保留最后一句，前面直接丢弃。
_REASONING_TRUNCATE_CHARS = 40000   # 超过此字符数触发；0 = 关闭截断
_REASONING_KEEP_TAIL_CHARS = 600    # 兜底：末句超过此长度时只取末尾这么多余留


def _bump_max_tokens(cur):
    """截断重试时上调 max_tokens：翻倍，封顶 _MAX_TOKENS_CAP（防超出模型能力）。"""
    base = cur or _REASONING_DEFAULT_MAX_TOKENS
    return min(base * 2, _MAX_TOKENS_CAP)

# DeepSeek/ModelScope 等在并行多工具调用时，偶尔不通过标准 tool_calls 字段返回，
# 而是把工具调用以内部 DSML 文本塞进 content：
#   <｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name="工具名">..参数..<／｜｜DSML｜｜invoke>
# （｜是全角竖线 U+FF5C）。此时标准解析会误判"无工具调用"→把整段 DSML 当最终答案。
# 下面的兜底解析把这种文本还原成标准 tool_calls，并从 content 剥除 DSML 文本。
_DSML = "｜｜DSML｜｜"   # 规范形态（全角竖线 U+FF5C）
# 2026-11-21 实测：provider 竖线并不统一（半角 ||DSML|| / 单竖线 ｜DSML｜ / 夹空格）——
# 解析前先归一到规范形态，正则只认一种；旧版只认全角双竖线，换个体就整层失效。
_DSML_LOOSE_RE = re.compile(r"[｜|]{1,2}\s*DSML\s*[｜|]{1,2}")
# 泄漏判据：标记与 invoke/tool_calls 头【邻接】才算（容忍竖线变体）——
# 只认裸 "DSML" 字样会把"模型在正文里讨论/引用这套机制（贴源码、贴日志）"误判成泄漏。
_DSML_LEAK_RE = re.compile(re.escape(_DSML) + r"\s*(?:invoke\b|tool_calls\s*>)")


def _norm_dsml(text: str) -> str:
    """竖线变体归一成规范形态（后续正则只认一种）。"""
    return _DSML_LOOSE_RE.sub(_DSML, text or "")


def looks_like_dsml_toolcall(text: str) -> bool:
    """文本是否含【泄漏形态】的工具调用：DSML（标记+invoke 邻接）或 Qwen 带 nonce XML。
    用于 Agent 侧泄漏保险丝的判定——比旧版裸 "DSML"+"invoke" 子串判定精确得多。
    Qwen3/Qwen4 经 basalt 在长对话后偶发吐 XML 形态（2026-12-06），一并覆盖。"""
    return bool(_DSML_LEAK_RE.search(_norm_dsml(text or ""))) or looks_like_qwen_xml_toolcall(text)


_INVOKE_RE = re.compile(
    re.escape(_DSML) + r'invoke\s+name="([^"]+)"\s*>(.*?)</(?:' + re.escape(_DSML) + r')?invoke>',
    re.DOTALL,
)
# string 属性可省（provider 变体实测省略过）：缺省按字符串处理——
# 旧版缺属性会解析出空 arguments（参数全丢，执行必报缺参），比类型不精确更致命。
_PARAM_RE = re.compile(
    re.escape(_DSML) + r'parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>(.*?)</(?:'
    + re.escape(_DSML) + r')?parameter>',
    re.DOTALL,
)
_BARE_TAG_RE = re.compile(r'</?' + re.escape(_DSML) + r'[a-z_]*>')


def _parse_dsml_calls(content: str) -> Optional[tuple[str, list[dict]]]:
    """若 content 含 DSML 工具调用文本，解析成 (剥除 DSML 后的 content, [tool_calls])。
    无 DSML 标记返回 None（调用方据此判断是否兜底）。
    有标记但解析不出任何 invoke（结构残缺/未知变体）→ 返回 (cleaned, [])：调用方
    【不清洗】content（清洗会丢信息），把原文挂 resp.dsml_raw 交上层短调用修正
    （2026-11-21 用户方案）。"""
    if not content or not _DSML_LOOSE_RE.search(content):
        return None
    text = _norm_dsml(content)
    calls = []
    for m in _INVOKE_RE.finditer(text):
        name, body = m.group(1), m.group(2)
        args = {}
        for pm in _PARAM_RE.finditer(body):
            pname, is_str, pval = pm.group(1), pm.group(2), pm.group(3).strip()
            if is_str == "false":
                # 非 string：尝试 JSON，再退到数字，最后原样
                try:
                    args[pname] = json.loads(pval)
                except Exception:
                    try:
                        args[pname] = int(pval)
                    except Exception:
                        try:
                            args[pname] = float(pval)
                        except Exception:
                            args[pname] = pval
            else:
                args[pname] = pval
        calls.append({"id": f"dsml_{len(calls)}", "name": name, "arguments": args})

    # 剥除 DSML 文本：有 <｜｜DSML｜｜tool_calls> 头则从头截断(保留前面真实思考)，
    # 否则逐块移除 invoke 块，再清残留裸标签。
    head = "<" + _DSML + "tool_calls>"
    if head in text:
        cleaned = text.split(head, 1)[0]
    else:
        cleaned = _INVOKE_RE.sub("", text)
    cleaned = _BARE_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, calls


# Qwen3/Qwen4 经 basalt(其 chat template 为 Hermes/XML 风格)在长对话+截断重试后偶发
# 不走标准 tool_calls 字段，而是把调用写成带 nonce 的 XML 塞进 content：
#   <tool_calls:8hex><tool_call:8hex>工具名<arg_key:8hex>参数名</arg_key:8hex><arg_value:8hex>值</arg_value:8hex>...</tool_call:8hex></tool_calls:8hex>
# nonce 每次不同（实测 6124c78e），标签头/尾必须成对同 nonce；参数值为纯文本（非 JSON）。
# 2026-12-06 实测 session E--Programs-comfy/c 的 t1997 s8：外层 reasoning 顶满 65536 被截断，
# 框架降 max_tokens 重试后模型吐了这种 XML，DSML 兜底不认 → 整段当最终 answer 泄漏。
_QWEN_XML_NONCE = r"[0-9a-fA-F]{6,12}"
_QWEN_XML_LEAK_RE = re.compile(
    r"<tool_calls:" + _QWEN_XML_NONCE + r">\s*<tool_call:" + _QWEN_XML_NONCE + r">"
)
_QWEN_XML_CALL_RE = re.compile(
    r"<tool_call:(?P<n>" + _QWEN_XML_NONCE + r")>(?P<body>.*?)</tool_call:(?P=n)>",
    re.DOTALL,
)
_QWEN_XML_ARG_RE = re.compile(
    r"<arg_key:(?P<n>" + _QWEN_XML_NONCE + r")>(?P<key>.*?)</arg_key:(?P=n)>"
    r"\s*<arg_value:(?P<n2>" + _QWEN_XML_NONCE + r")>(?P<val>.*?)</arg_value:(?P=n2)>",
    re.DOTALL,
)
_QWEN_XML_HEAD_RE = re.compile(r"<tool_calls:" + _QWEN_XML_NONCE + r">")


def looks_like_qwen_xml_toolcall(text: str) -> bool:
    """文本是否含【泄漏形态】的 Qwen XML 工具调用（容器+调用头相邻）。"""
    return bool(_QWEN_XML_LEAK_RE.search(text or ""))


def _parse_qwen_xml_calls(content: str) -> Optional[tuple[str, list[dict]]]:
    """解析 Qwen 系带 nonce 的 XML 工具调用文本，还原成 (剥除后的 content, [tool_calls])。
    无 XML 标记返回 None；有标记但解析不出任何调用 → (cleaned, [])（同 DSML 契约，
    调用方挂 dsml_raw 交短调用修正）。参数值：数字/布尔/JSON 尝试原生化，否则纯文本。"""
    if not content or not _QWEN_XML_LEAK_RE.search(content):
        return None
    calls = []
    for cm in _QWEN_XML_CALL_RE.finditer(content):
        body = cm.group("body")
        # 工具名 = <tool_call:N> 与第一个 <arg_key:N> 之间的裸文本
        mkey = re.search(r"<arg_key:" + re.escape(cm.group("n")) + r">", body)
        name = (body[:mkey.start()] if mkey else body).strip()
        args = {}
        for am in _QWEN_XML_ARG_RE.finditer(body):
            key = am.group("key").strip()
            val = am.group("val")
            # arg_value 内容是纯文本：先试 JSON（数字/bool/对象），失败按字符串
            try:
                args[key] = json.loads(val)
            except Exception:
                args[key] = val
        if name:
            calls.append({"id": f"qwenxml_{len(calls)}", "name": name, "arguments": args})

    # 剥除：有 <tool_calls:N> 容器则整块切掉（保留前面真实思考）；否则逐块移除
    head = _QWEN_XML_HEAD_RE.search(content)
    if head:
        tail_re = re.compile(r"</tool_calls:" + re.escape(head.group(0).split(":", 1)[1][:-1]) + r">")
        end = tail_re.search(content, head.end())
        cleaned = content[:head.start()] + (content[end.end():] if end else "")
    else:
        cleaned = _QWEN_XML_CALL_RE.sub("", content)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, calls


def _condense_reasoning(text: str) -> str:
    """超长思考瘦身：超过 _REASONING_TRUNCATE_CHARS 字，只保留最后一句，前面直接丢弃。

    定位：陷入循环的 reasoning（反复复述同一段、顶满 65k token）绝大部分是噪声，只有收尾句
    可能带结论。整段写进 history 会把后续每轮请求体撑爆，压垮上游 provider（basalt 400
    invalid json / proxy 才能过）。此处在响应出口截断——比 history 投影更靠前，一处覆盖全部
    下游（Step / answer_reasoning / events / 投影 / recall / 向量索引）。

    末句提取：按中英文句末标点（。！？.!? + 换行）从后往前切最后一句；若无标点或该句本身
    仍超 _REASONING_KEEP_TAIL_CHARS，则退化为保留末尾 N 字符。投影里只放纯末句——不加任何
    "已丢弃 N 字"之类的说明（用户裁定 2026-12-06：这类标记对模型是噪声）；原始长度与丢弃
    量只记在 warning 日志里，诊断信息不丢。
    """
    if not _REASONING_TRUNCATE_CHARS or not text or len(text) <= _REASONING_TRUNCATE_CHARS:
        return text
    n_raw = len(text)
    # 只在末尾窗口内找句子边界：窗口内 ≥2 个句末标点 → 取倒数第二个之后到末尾（即最后一句）；
    # 少于 2 个（末句超长 / 无标点）→ 退化为窗口末尾全文。窗口本身已限制长度，无需再截断。
    # 窗口不超过阈值本身（阈值可配置到小于 KEEP_TAIL_CHARS，此时不能用更长的窗口兜底，
    # 否则"超 1 字触发截断"反而原样返回）。正常配置 40000 > 600 时等价于 KEEP_TAIL_CHARS。
    _win = min(_REASONING_KEEP_TAIL_CHARS, _REASONING_TRUNCATE_CHARS)
    window = text[-_win:]
    ends = [m.end() for m in re.finditer(r"[。！？.!?]", window)]
    tail = window[ends[-2]:].strip() if len(ends) >= 2 else window.strip()
    _LOG.warning("超长 reasoning 已瘦身：%d→%d 字（前段丢弃，仅留末句）", n_raw, len(tail))
    return tail


_HIST_SENT_WIN = 4000   # 历史轮瘦身找句界的尾部窗口：防单句超长仍爆炸


def condense_to_last_sentence(text: str, keep_tail: int = _REASONING_KEEP_TAIL_CHARS) -> str:
    """只保留最后一句（历史轮 reasoning 瘦身用，用户裁定 2026-12-06）。

    历史轮成果已沉淀为 answer 与工具调用，reasoning 膨胀快、对当前轮 CoT 价值有限——
    投影时只留最后一句（收尾句）。与 _condense_reasoning（响应出口、阈值触发）不同，
    本函数无阈值：由历史轮投影点无条件调用。句界查找同上（句末标点），窗口更大
    （4000 字）：≥2 个界 → 取最后一句；1 个界 → 界后全文（即最后一句，开头可能被
    窗口截掉）；无界 → 退化为保留末尾 keep_tail 字符。空文本原样返回。"""
    if not text:
        return text
    window = text[-_HIST_SENT_WIN:]
    ends = [m.end() for m in re.finditer(r"[。！？.!?]", window)]
    if len(ends) >= 2:
        return window[ends[-2]:].strip()
    if len(ends) == 1:
        return window[ends[0]:].strip()
    return window[-keep_tail:].strip()


def _postprocess_response(resp: "LLMResponse") -> "LLMResponse":
    """响应规范化（所有构造点的统一出口）：
    1. DSML 兜底：标准 tool_calls 为空时，尝试从 content 里解析 DSML 工具调用文本。
       解析成功 → 还原成标准 tool_calls 并剥除文本（走正常执行）。
       有标记但解析不出调用（结构残缺/未知变体）→ 原文挂 resp.dsml_raw，**不清洗**
       content（清洗会丢信息），交 Agent 侧一次短调用修正（2026-11-21 用户方案）。
    2. content 错位转移：tool_calls 非空 && content 非空 && reasoning 为空 → 有的 provider
       偶尔把思考过程误放 content（规范上带 tool_calls 的 assistant content 应为空）。
       转移 content→reasoning、content 置空——思考进 reasoning_content（投影/DeepSeek 兼容/
       多步 CoT 连贯），不再被工具调用分支丢弃或误当中间答案。"""
    if not resp.tool_calls:
        parsed = _parse_dsml_calls(resp.content or "")
        if parsed is None:
            parsed = _parse_qwen_xml_calls(resp.content or "")   # Qwen 系带 nonce XML（basalt）
        if parsed is not None:
            cleaned, calls = parsed
            if calls:
                resp.content = cleaned
                resp.tool_calls = calls
            else:
                resp.dsml_raw = resp.content or ""
        elif (_DSML_LOOSE_RE.search(resp.reasoning or "")
              or looks_like_qwen_xml_toolcall(resp.reasoning or "")):
            # 个别 provider 把工具调用标记写进 reasoning_content：也算泄漏，原文带给上层修正
            resp.dsml_raw = resp.reasoning or ""
    if resp.tool_calls and (resp.content or "").strip():
        # 工具调用步只存 Step(reasoning)（agent.py:3528），content 无处安放——无论 reasoning
        # 是否已存在（如 Gemini 开了 include_thoughts 双返回），都把 content 归并进 reasoning，
        # 避免这段文本被无声丢弃。reasoning 空时行为与原「转移」逻辑完全一致（不 strip 原文）。
        _reasoning = (resp.reasoning or "").strip()
        _LOG.info("tool_calls 与 content 同现：content 归并至 reasoning（%d 字）", len(resp.content))
        resp.reasoning = (_reasoning + "\n" + resp.content).strip() if _reasoning else resp.content
        resp.content = ""
    if resp.reasoning:
        resp.reasoning = _condense_reasoning(resp.reasoning)
    return resp


@dataclass
class LLMResponse:
    """一次模型调用的干净结果。"""

    content: str                          # 最终答案正文
    reasoning: str = ""                   # 推理模型的思考过程（非推理模型为空）
    tool_calls: list = field(default_factory=list)  # 干净形式 [{id, name, arguments(dict)}]
    usage: Optional[dict] = None          # token 用量
    finish_reason: Optional[str] = None   # stop / tool_calls / length（调试/截断判读）
    raw_message: Optional[dict] = field(default=None, repr=False)  # 原始 message，调试用
    dsml_raw: str = ""                    # DSML 工具调用文本【未能解析】时的原文（供 Agent 侧短调用修正）

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


def _parse_tool_calls(msg: dict) -> list[dict]:
    """把原始 tool_calls 解析成干净形式 [{id, name, arguments(dict)}]。"""
    out = []
    for tc in (msg.get("tool_calls") or []):
        fn = tc.get("function", {})
        # provider 可能显式回 "arguments": null（key 存在值为空）——dict.get 默认值不生效，
        # 必须 or "{}" 兜底；否则 None 一路传到 tool.run(**None) 炸整轮（2026-12-03 实测）。
        args_raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
        except (json.JSONDecodeError, TypeError):
            args = {"_raw_arguments": args_raw}  # 模型偶尔输出非法 JSON，兜底
        # json.loads("null") → None / provider 回数组或标量：统一空 dict，杜绝非 mapping 进 **
        if not isinstance(args, dict):
            args = {}
        out.append({"id": tc.get("id"), "name": fn.get("name"), "arguments": args})
    return out


_QUOTA_PAT = re.compile(r"quota|credit|balance|余额|欠费|insufficient|arrear|top.?up|充值", re.I)


COOLDOWN_WAIT_MAX = 20.0   # 全链冷却时的最大睡等秒数（2026-09-16 用户实测裁定）：
                           # 超过此阈值不再睡等重试，直接报错并列出各成员冷却剩余——
                           # 原无脑 sleep(剩余)（可达 300s）会把 react 整轮卡死五分钟

# 斐波那契退避冷却（2026-11-27 用户提案）：连续失败次数驱动冷却时长——首次 30s，
# 之后按斐波那契递推（每项=前两项之和），封顶 15 分钟；调用成功即清零重来。
# 序列（第 n 次连续失败）：30, 60, 90, 150, 240, 390, 630, 900, 900, ...
COOLDOWN_BASE_SECS = 30.0
COOLDOWN_MAX_SECS = 900.0

# 超窗拒收文案特征（_is_window_exceeded）：llama.cpp 网关 502 包 backend 400、openai 官方
# 400 context_length_exceeded、各家中文化报错——按文本特征识别，宁滥勿缺（误记的代价只是
# 下次切入多一次重算定型）。
_WINDOW_EXCEEDED_RE = re.compile(
    r"exceeds?\s+the\s+context\s+(?:window|length)"
    r"|context[_\s-]?length[_\s-]?exceeded"
    r"|prompt\s*\(\s*\d+\s*tokens?\s*\)[^\"']{0,80}context"
    r"|too\s+many\s+tokens|maximum\s+context\s+length"
    r"|input\s+length\s+exceeds|reduce\s+the\s+length\s+of\s+the\s+(?:prompt|messages)"
    r"|超过.{0,12}(?:上下文|窗口)|(?:上下文|窗口).{0,12}超[出过]|上下文过长",
    re.I)


def _is_window_exceeded(e) -> bool:
    """识别「prompt 超过模型 context window」类拒收。命中 → LLMClient._window_exceeded
    记名（该 provider 档位建档作废，下次切入强制重算——Session._decide_switch_shape 消费）。"""
    try:
        return bool(_WINDOW_EXCEEDED_RE.search(str(e)))
    except Exception:
        return False


def _classify_err(e) -> str:
    """失败归类（充值提示用）：quota=配额/余额不足（一键充值有意义）；
    auth=鉴权失败（可跳注册/控制台页）；其余网络/限流/超时类与钱无关。"""
    if isinstance(e, (PermissionDeniedError, AuthenticationError)):
        return "quota" if _QUOTA_PAT.search(str(e)) else "auth"
    if isinstance(e, RateLimitError):
        return "quota" if _QUOTA_PAT.search(str(e)) else "rate_limit"
    if isinstance(e, (APITimeoutError, APIConnectionError)):
        return "network"
    if isinstance(e, NotFoundError):
        return "not_found"
    # 5xx 等通用状态错误按文案识别配额问题（moss 实锤 2026-11-26：代理把上游 402
    # billing_error/insufficient_credits 包成 502 proxy_error——SDK 归 InternalServerError，
    # 旧逻辑落 other → doctor 派发门控当"疑似数据问题"照派）。归 quota 后：UI 出充值入口、
    # doctor 派发按通道类跳过。400 仍归 other（真·数据问题的领地，保守不动）。
    if (isinstance(e, APIStatusError) and getattr(e, "status_code", 0) >= 500
            and _QUOTA_PAT.search(str(e))):
        return "quota"
    return "other"


def _extract_url(msg: str) -> str:
    """从错误消息提取第一个 http(s) 链接（如 flatkey 403 的 'Add credits at https://...'）。"""
    m = re.search(r"https?://[^\s'\"\]）)]+", str(msg))
    return m.group(0).rstrip(".,;") if m else ""


def _timeout_stage(e) -> str:
    """识别超时发生在哪个阶段（httpx 子类名沿 __cause__/__context__ 链回找）。
    背景（用户问诊 2026-09-28）：日志只显示"34.7s 就 APITimeoutError"，但 read 超时是 240s——
    必然是 connect(10s)/write(30s)/pool(10s) 之一（SDK max_retries=1 → 最多两次尝试可累计）。
    把底层阶段名带进日志与 llm_calls，一眼可辨是"连不上"还是"发不出"还是"等不到"。"""
    cur, seen = e, 0
    while cur is not None and seen < 5:
        nm = type(cur).__name__
        if nm in ("ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
                  "ConnectError", "ReadError", "WriteError", "PoolTimeout"):
            zh = {"ConnectTimeout": "建立连接", "ReadTimeout": "等待响应",
                  "WriteTimeout": "发送请求体", "PoolTimeout": "连接池等待",
                  "ConnectError": "连接", "ReadError": "读", "WriteError": "写"}.get(nm, nm)
            return f"{nm}/{zh}"
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        seen += 1
    return ""


# —— 本机断网检测（2026-09-26 用户提案：家庭网络波动频繁，网卡时 API 失败在回退链上
#    一个一个往后试毫无意义——换哪个 provider 都卡。先探测确认断网，等网恢复后重试
#    同一个 provider）——
_NET_ANCHORS = [("223.5.5.5", 443), ("www.baidu.com", 443), ("1.1.1.1", 443)]
_net_down_until = [0.0]   # 断网判定置信窗口（30s 内复用判定，避免每个 provider 失败都探测一轮）


def _probe_anchors() -> int:
    """可达锚点数（TCP connect，3s/个，总计最多 ~9s）。"""
    import socket
    ok = 0
    for host, port in _NET_ANCHORS:
        try:
            s = socket.create_connection((host, port), timeout=3)
            s.close()
            ok += 1
        except Exception:
            pass
    return ok


def _net_is_down() -> bool:
    """本机是否断网（全部锚点不通）。任一通即视为网络正常（保守——避免把 provider
    自身故障误判成断网而白等）。判定后 30s 置信窗口内直接复用。"""
    if time.time() < _net_down_until[0]:
        return True
    if _probe_anchors() == 0:
        _net_down_until[0] = time.time() + 30
        return True
    return False


def _recharge_url_for(model_name: str, msg: str) -> tuple:
    """(provider名, 充值URL)。优先级：错误消息内嵌链接 > preset recharge_url > register_url。"""
    try:
        from config import MODELS, preset_recharge_map, _norm_bu
        bu = _norm_bu((MODELS.get(model_name) or {}).get("base_url", ""))
        pe = preset_recharge_map().get(bu, {})
        prov = pe.get("provider", "")
    except Exception:
        prov, pe = "", {}
    url = _extract_url(msg) or pe.get("recharge_url", "") or pe.get("register_url", "")
    return prov, url


class ImageUnsupportedError(Exception):
    """端点拒图（messages.content.type 只允许 text 等）——llm_client 检测到且
    vision_supported=True 时置 False 并上抛：agent 捕获后重刷投影（文字占位）
    同模型重试，而非进回退链换模型（用户实锤 2026-09-30·glm-5.3 端点 1210）。"""


def _strip_image_parts(messages) -> int:
    """剔除消息里全部 image_url 部件（坏图自愈用）。返回剔除数；全图的 content 退空串。"""
    n = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            keep = [p for p in c if not (isinstance(p, dict) and p.get("type") == "image_url")]
            if len(keep) != len(c):
                n += len(c) - len(keep)
                m["content"] = keep or ""
    return n


def _mask_image_parts(messages):
    """vision=false 出口保险（用户实锤 2026-10-19·20048 t243）：把 content 数组里的
    image_url 块替换为文本占位。投影层 vision 门控（_project_imgs）只覆盖 <img> 标签
    转换路径，冻结渲染缓存 / toollog 召回等历史形态可能残留带图消息——此处发送前
    统一兜底：任何路径漏网的图都到不了非视觉端点（治 glm-5.3 端点 1210 连环冷却，
    该场景两道自愈防线均不触发：_img_decode_reject 不匹配文案、vision_supported
    已是 False 使 L1031 条件短路）。不动共享消息对象：仅含图消息做浅拷贝替换。"""
    _has = False
    for m in messages:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            _has = True
            break
    if not _has:
        return messages
    out, n = [], 0
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            nc = []
            for p in c:
                if isinstance(p, dict) and p.get("type") == "image_url":
                    n += 1
                    nc.append({"type": "text", "text": "[图片内容已省略：当前模型无视觉能力]"})
                else:
                    nc.append(p)
            out.append({**m, "content": nc})
        else:
            out.append(m)
    _LOG.warning("vision=false 出口保险：掩码 %d 个 image_url 块（非视觉端点防 400）", n)
    return out


def _img_decode_reject(e) -> bool:
    """400 坏图特征：解码失败/数据损坏（区别于端点不支持图——那走 ImageUnsupportedError 路径）。"""
    s = str(e)
    return "decode the image" in s or ("image data" in s and ("corrupt" in s or "incomplete" in s))


def _is_img_reject(e) -> bool:
    """识别「端点不支持图片输入」类错误（各 provider 措辞不一，按已实测特征匹配）。"""
    s = str(e)
    return ("1210" in s and "content.type" in s) or "取值范围 ['text']" in s \
        or "image_url" in s and ("not supported" in s or "unsupported" in s.lower()) \
        or "invalid image" in s.lower() and "type" in s.lower()


def _estimate_body_size(obj) -> int:
    """粗估请求体序列化字节数（messages/tools 体积——write 超时自适应用）。"""
    try:
        import json as _j
        return len(_j.dumps(obj, ensure_ascii=False, default=str))
    except Exception:
        return 0


def _adaptive_write_timeout(kwargs: dict, cfg_wt: float) -> float:
    """write 超时按请求体自适应（用户问诊 2026-10-01：50052 大上下文切 kimi 后
    WriteTimeout 30s 反复撞墙——0.4~0.8MB 请求体 × 家宽上行波动，发送期单次写阻塞超窗）。
    公式：body ≤256KB 用配置值；否则 max(cfg_wt, 60, size/32KBps)——按 32KB/s 保底
    上行带宽估算也要能发完（6MB 请求体 ≈ 187s 写窗）。"""
    size = (_estimate_body_size(kwargs.get("messages") or [])
            + _estimate_body_size(kwargs.get("tools") or []))
    if size <= 256 * 1024:
        return float(cfg_wt)
    return max(float(cfg_wt), 60.0, size / (32 * 1024))


# ========== 进程级 LLMClient 活体表（用户裁定 2026-12-16） ==========
# profile 的唯一真相 = config.MODELS 进程字典（get_profile 带 mtime 惰性重读）；LLMClient
# 曾在构造时固化 base_url/api_key 副本——设置页改模型信息后，已构造的客户端（主 self.llm、
# scenario_client 缓存、在跑的 sub-agent）看不到新值（reload_models 旧注释自证：「需重建实例」）。
# 现 auto-profile 客户端在此登记（弱引用，GC 自动注销），config.reload_models() 尾部通知全体
# refresh_profile()——agent 只持卡名 key，模型信息每次从字典取。显式 profile= 的调用方
# （workflow/recap 等自持生命周期）不登记。
_LIVE_CLIENTS: "weakref.WeakSet" = weakref.WeakSet()
_LIVE_LOCK = threading.Lock()


def refresh_live_clients():
    """通知所有存活的 auto-profile LLMClient 重取 profile（config.reload_models() 尾部调用：
    设置页保存 / /reload models / 磁盘变更惰性检测三条路径都经它）。单客户端异常互不影响。"""
    with _LIVE_LOCK:
        clients = list(_LIVE_CLIENTS)
    for c in clients:
        try:
            c.refresh_profile()
        except Exception:
            pass


class LLMClient:
    def __init__(
        self,
        profile: Optional[dict] = None,
        *,
        model_name: Optional[str] = None,
        temperature: float = 0.7,
        enable_thinking: bool = True,
        max_tokens: Optional[int] = None,
        max_retries: int = 3,
        fallback_chain: Optional[list] = None,
        fallback_policy: Optional[str] = None,
    ):
        # auto-profile 模式标记（用户裁定 2026-12-16）：profile 按卡名从 config 字典取 →
        # 登记进程级活体表，reload 后 refresh_profile 就地生效；显式 profile= 调用方自持
        # 生命周期不参与。⚠️ 必须在 profile 被解析前定格（下面分支会把 None 重赋成 dict）。
        _auto_profile = profile is None
        if profile is None:
            model_name = model_name or config.DEFAULT_MODEL
            # 无模型配置（首次安装）时不崩——给空 profile 兜底，推迟到真正发请求时报友好错误。
            # 这样 Agent 能构造出来、WebUI 能起来，用户进设置页加第一个模型。
            if model_name and model_name in config.MODELS:
                profile = config.get_profile(model_name)
            else:
                profile = {}
        self._auto_profile = _auto_profile
        self.model_name = model_name or config.DEFAULT_MODEL
        self._user_model = self.model_name   # 用户选的模型（/model 或默认），不受 fallback 影响
        self.enable_thinking = enable_thinking
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_retries = max_retries
        self._base_fallback_chain: list[str] = []  # 原回退链（agent .yml 声明 / 构造参数显式传入；不变）
        self.fallback_chain: list[str] = []   # 运行时有效回退链（= _user_model 提前 + base 其余）
        self.fallback_policy: str = "sticky"  # reset=每轮回 _user_model / sticky=回退后不动
        self._fallback_owned = False          # 本实例的回退链来自 agent .yml 显式声明（而非全局 settings）
        # 回退冷却（用户提案 2026-09-02 / 斐波那契退避 2026-11-27）：provider（model+token 签名）
        # 失败后 N 秒内跳过——避免连续撞同一个故障端点。冷却期间该 provider 从可用链剔除；
        # 成功后自动清除冷却态（恢复即可用）。
        self._provider_cooldown: dict[str, float] = {}   # {签名 key: 失败时间戳}
        self._cooldown_sec_by_key: dict[str, float] = {} # {签名 key: 该次失败实际冷却秒数}（动态退避）
        self._cooldown_seconds: float = 300.0            # temp_ban 预折旧基准 / 无动态记录时的回退窗口
        self._cooldown_base_seconds: float = COOLDOWN_BASE_SECS  # 斐波那契首项（30s）
        self._cooldown_max_seconds: float = COOLDOWN_MAX_SECS    # 斐波那契封顶（900s=15min）
        # 斐波那契连败计数（2026-11-28 修正）：按 model+token 签名【独立】计——
        # 原全局单值被回退链上任意 provider 的成功清零：reset 策略每轮「主模型失败→备用成功」
        # 就把主模型退避进度抹掉，永远停在 30s。现改为每个 key 自己失败才 +1、自己成功才清零。
        self._fail_streak_by_key: dict[str, int] = {}
        # 超窗拒收标记（2026-11-29 20048 basalt 实锤）：provider 报「prompt 超过 context window」时记名——
        # 不是 provider 故障，是投影没按它的窗口压缩。该 provider 的档位建档视为失真，
        # Session._decide_switch_shape 查此集合强制重算；该 provider 成功一次即移除。
        self._window_exceeded: set = set()
        # 跨调用失败历史（doctor 2026-11-12 诊断建议）：last_failures 每次调用入口清零，冷却窗内
        # 的后续调用只剩 cooldown 记录、真实首败原因丢失——raise 时无从带回诊断线索。这里滚动
        # 保留最近 50 条真实失败（不含冷却跳过），供"回退链不可用"错误消息/doctor 派单引用。
        self._failure_history: list = []
        # 用户切换纪元（2026-09-28 用户实锤）：WebUI 下拉框//model 切模型时递增——进行中 chat 的
        # 回退循环据此感知"链快照已作废"（旧循环的 _advance 会踩掉刚切的模型，或因新模型不在
        # 旧链直接炸"当前模型不在回退链中"）。循环每圈核对纪元，变了→重建链从新链首重来。
        self._user_switch_epoch: int = 0
        # 回退链来源（用户裁定 2026-11-27：「所有调用场景 fallback 默认都按 default 处理，选了就用选的」）：
        #   ① 显式选链（yml 声明 / set_fallback / fallback_chain 构造参数）→ owned=True，权威（含显式空链=隔离）
        #   ② 未选链（None）→ 引擎默认链 = **default 场景链**；default 空链（出厂空链）时退回旧全局键
        #      settings.fallback_chain（兼容）。此前恒读旧键——设置页 2026-11-11 起不暴露该键，与 default
        #      场景链分叉（本机实锤：旧键 proxy,deepseek ≠ default glm-official,proxy,basalt）。
        #      非 react 调用走实例链；react 主调用见 Agent._react_chain（同样默认 default）。
        if fallback_chain is not None:
            self._base_fallback_chain = [str(m).strip() for m in fallback_chain if str(m).strip()]
            self._fallback_owned = True
            if fallback_policy in ("sticky", "reset"):
                self.fallback_policy = fallback_policy
        else:
            try:
                _rt = config.load_runtime_settings()
                _def = []
                try:
                    _def = [str(m).strip() for m in (config.resolve_scenario("default") or []) if str(m).strip()]
                except Exception:
                    _def = []
                if not _def:
                    _bc = (_rt.get("fallback_chain") or "").strip()
                    _def = [m.strip() for m in _bc.split(",") if m.strip()]
                if _def:
                    self._base_fallback_chain = _def
                _fp = (_rt.get("fallback_policy") or "").strip().lower()
                if _fp in ("sticky", "reset"):
                    self.fallback_policy = _fp
                # provider 冷却参数（settings.json 可覆盖）：
                #   cooldown_seconds      = temp_ban/回退窗口基准（原 300s 语义，保留）
                #   cooldown_base_seconds = 斐波那契首项（默认 30s）
                #   cooldown_max_seconds  = 斐波那契封顶（默认 900s=15min）
                _cd = _rt.get("cooldown_seconds")
                if _cd is not None and str(_cd).strip() != "":
                    self._cooldown_seconds = max(0, float(_cd))
                _cb = _rt.get("cooldown_base_seconds")
                if _cb is not None and str(_cb).strip() != "":
                    self._cooldown_base_seconds = max(0, float(_cb))
                _cm = _rt.get("cooldown_max_seconds")
                if _cm is not None and str(_cm).strip() != "":
                    self._cooldown_max_seconds = max(0, float(_cm))
            except Exception:
                pass
        # reasoning 补全模型（p_ea32ad4f 场景化）：settings.json 显式配置优先；未配时走 completer
        # 场景链取链首（resolve_scenario 内部兼容旧 utility_model 键——老配置零破坏；
        # 显式配置的无效卡片在此过滤——原行为会在补全时才报错）
        try:
            _rt2 = config.load_runtime_settings()
            _rc = (_rt2.get("reasoning_completer") or "").strip()
        except Exception:
            _rc = ""
        if not _rc:
            _sc = config.resolve_scenario("completer")
            _rc = _sc[0] if _sc else ""
        if _rc and _rc not in config.MODELS:
            _rc = ""
        self.reasoning_completer: Optional[str] = (_rc or None)  # 思考模型只回 reasoning 无 content 时，用此非思考模型据 reasoning 补正文（None=关；默认=completer 场景→旧 utility_model）
        self.call_recorder = None   # Agent 注入：每次 LLM 调用追加一条到 llm_calls.jsonl（可观测性，供 /stats）
        self.on_switch = None       # Agent 注入：switch_model 尾部统一触发（用户切换/回退/冷却三路径）——档位建档 adopt-or-recalc 决策入口（meta.json 瘦身拆分 2026-11）
        # 显式缓存 key provider（Agent 注入：session.get_prompt_cache_key(provider, template)）——
        # 首次使用 explicit 模型时由 Session 生成并持久化稳定 key；未注入（utility/子 Agent 等
        # 无 session 上下文）时退化为无 key 请求（explicit 模式无断点也不缓存，不影响正确性）。
        self.prompt_cache_key_provider = None
        # 初始建链：_user_model（构造时的 model_name）提前 + base 其余。此前只在 switch_model(_user_initiated)
        # 时才 _rebuild_chain——新建实例（utility 通道 / llm_call 的 model 参数缓存 / 子 Agent llm）链恒为空，
        # 限流耗尽 token 后走"无回退链"直接抛（钩子工作流里 429 冒泡的根因）。
        self._rebuild_chain()
        self._apply_profile(profile)
        # 活体登记（auto-profile only）：快照 + 锁 + 弱引用注册——config.reload_models()
        # 经 refresh_live_clients() 通知全体重取 profile（设置页改 base_url/api_key 后
        # 已构造的客户端立即生效，不再需要重建实例）。
        self._applied_profile = dict(profile)
        self._profile_lock = threading.Lock()
        if self._auto_profile:
            with _LIVE_LOCK:
                _LIVE_CLIENTS.add(self)

    def refresh_profile(self) -> bool:
        """从进程级字典重取 profile（卡名 = key；用户裁定 2026-12-16）。仅 auto-profile
        客户端（显式 profile= 的调用方自持生命周期）。变化 → _apply_profile（重建底层
        client，token 轮换位归零）；【结构字段】（vision / max_effective_context_window——
        模型指纹 vision|window 的两元素）变化 → 触发 on_switch，走与手动 switch_model
        同一条档位建档 adopt-or-recalc / 旧形态 flush 路径。模型被删/改名 → 保留旧
        profile（冻结副本仍可用，不抛）。返回 True = profile 实际变了。线程安全（每实例锁）。"""
        if not getattr(self, "_auto_profile", False):
            return False
        with self._profile_lock:
            try:
                new = config.get_profile(self.model_name)
            except Exception:
                return False   # 模型已删/配置不可读：保留旧 profile
            if new == getattr(self, "_applied_profile", None):
                return False
            _prev = {"model_name": self.model_name,
                     "vision_supported": bool(getattr(self, "vision_supported", False))}
            _prev_window = getattr(self, "max_effective_context_window", None)
            self._apply_profile(new)
            self._applied_profile = dict(new)
        _struct = (bool(getattr(self, "vision_supported", False)) != _prev["vision_supported"]
                   or getattr(self, "max_effective_context_window", None) != _prev_window)
        if _struct and self.on_switch:
            try:
                self.on_switch(self.model_name, False, _prev)
            except Exception as e:
                _LOG.warning("refresh_profile on_switch 钩子失败（忽略，不影响刷新）：%s", e)
        return True

    def _apply_profile(self, profile: dict):
        """按 profile 配置 base_url/api_key/model/thinking，并重建底层 client。
        支持多 api_token 轮流使用。空 profile（无模型配置兜底）给空值，真正发请求时由 _ensure_config 拦截。"""
        self.base_url = profile.get("base_url", "")
        self.api_tokens = profile.get("api_tokens") or [profile.get("api_token", "")]
        self._token_idx = 0
        self.api_key = self.api_tokens[0]
        self.model = profile.get("model", "")
        # thinking 三态（用户提案 2026-08-31·GLM 思考档位）：bool（旧语义——true=发
        # enable_thinking=true / false=不发）或 str 档位（low/medium/high/max——GLM 类
        # "始终思考"模型：不发 enable_thinking（该参数对这类模型 400 code 1210「该模型
        # 始终思考，不支持关闭思考；请使用 low、high 或 max」），改发 thinking={"type": 档位}）
        _TIER = ("low", "medium", "high", "max")
        _th = profile.get("thinking", False)
        self.thinking_type = _th.strip().lower() if isinstance(_th, str) and _th.strip().lower() in _TIER else None
        self.thinking_supported = bool(_th) or self.thinking_type is not None
        self.vision_supported = profile.get("vision", False)   # 多模态能力：视觉模型投影时把 <img> 转成 image_url
        # 折叠目标线比例（用户提案 2026-08-30：缓存经济学 per-provider 差异）。
        # 语义（用户澄清）：【触发后保留多少】——不是触发阈值。触发线是 max_effective_context_window
        # 本身（投影涨到窗口线就触发毕业/折叠）；ratio 决定触发后压回的目标水位（target = win × ratio）。
        # 缓存经济学：GLM 未命中≈命中 4x、DeepSeek≈60x。折扣越悬殊越要避免【折叠】（不是避免升档）——
        # 升档只动历史段尾部档内轮、断缓存小；折叠改写历史段头部 fc 摘要、断缓存大（t206 实证）。
        # _plan_fold 先升档后折叠、都压到 ≤ target：低 ratio（如 0.5）= 触发后压得更狠、留更多余量、
        # 下次触发间隔更长（升档消化压力、少触发大折叠）→ DeepSeek(60x) 推荐低值；GLM(4x) 用默认 0.75。
        # None=引擎默认。clamp 0.5~0.99。
        _ftr = profile.get("fold_target_ratio")
        self.fold_target_ratio = float(_ftr) if _ftr else None
        if self.fold_target_ratio is not None:
            self.fold_target_ratio = min(0.99, max(0.5, self.fold_target_ratio))
        # 组间步距衰减（per-provider，模型卡片 detail_step；None=不衰减=0——用户裁定 2026-09-15：
        # 全局 settings 的 detail_step 字段已删，未填就是 0，不再回落全局）。填了按填的为准：
        # 所有组 limit 恒定的字节稳定被打破，换取投影更小（DeepSeek 类 60x 差价 provider 留空即最优）。
        _ds = profile.get("detail_step")
        self.profile_detail_step = int(_ds) if _ds is not None and str(_ds).strip() != "" else None
        if self.profile_detail_step is not None:
            self.profile_detail_step = max(0, min(200, self.profile_detail_step))
        # 参数硬约束（用户提案 2026-09-01）：① profile 的 param_lock/param_omit（显式定制——锁定
        # 的参数以 profile 值强制、无视全局/请求 override；omit 的永不发送）② 内置规则表的 set
        # 置位（requires_reasoning_in_history 等 profile 级标志——base_url+model 匹配自动生效）
        self.param_lock = [str(x) for x in (profile.get("param_lock") or [])]
        self.param_omit = [str(x) for x in (profile.get("param_omit") or [])]
        for r in self._match_provider_rules():
            for k, v in (r.get("set") or {}).items():
                if not getattr(self, k, False):
                    setattr(self, k, v)
        # max_tokens：profile 可显式指定；否则推理模型(thinking)用宽裕默认（防长 reasoning 被 provider
        # 默认小值截断 → content 空/半截），非推理模型用 None（交 provider 默认）。
        self.max_tokens = profile.get("max_tokens") or (_REASONING_DEFAULT_MAX_TOKENS if self.thinking_supported else None)
        # 分档上下文投影的最大有效窗口（token 估算）。None=不启用分档，走 Session 原 recent_window+summary。
        self.max_effective_context_window = profile.get("max_effective_context_window")
        # 保命阀阈值（per-provider，2026-11-10 用户裁定 panic 跟随模型卡片）：卡片
        # panic_context_window 显式值；None/0/非法=未配——由 Session.panic_window property 落到
        # 卡片窗口×2 的默认。消费链：settings 显式全局 > 卡片显式 > 卡片窗口×2。
        _pw = profile.get("panic_context_window")
        try:
            _pwv = int(_pw) if _pw is not None and str(_pw).strip() != "" else 0
        except (TypeError, ValueError):
            _pwv = 0
        self.profile_panic_window = _pwv if _pwv > 0 else None
        # DeepSeek 思考模式要求历史中带 tool_calls 的 assistant 消息必须有 reasoning_content 字段；
        # 跨模型混用时（非思考模型产生的 tool_calls 步骤无 reasoning）会 400。配此标志后发请求前自动补占位。
        # profile 显式配置优先；未显式配置（None）时保留内置规则表已 set 的置位（_match_provider_rules）
        _rr = profile.get("requires_reasoning_in_history")
        self.requires_reasoning_in_history = bool(_rr) if _rr is not None else getattr(self, "requires_reasoning_in_history", False)
        # 多 token 成功后预旋转开关（默认开）：ModelScope 等按号限每日额度的 provider 靠轮换分摊配额
        # （反正不吃缓存，换了无损失）；GLM/bigmodel 等 prompt cache 按 api_token 隔离的 provider 配
        # "token_rotate": false 保持 sticky（每次成功不换 token，缓存不被自己交错驱逐；限流轮换仍生效）。
        self.token_rotate = profile.get("token_rotate", True)
        # 显式提示词缓存（OpenAI GPT-5.6+ 特性，2026-12-06 用户提案）：
        # prompt_cache_mode="explicit" 时，① 请求层带 prompt_cache_options={mode:explicit} +
        # 稳定 prompt_cache_key；② Session 投影在稳定段边界把 content 转内容块并打
        # prompt_cache_breakpoint。两者配合才生效——只发开关不打卡，explicit 模式下不会缓存。
        # 非 explicit 模型两处都不介入（老 provider 带这些参数会 400 invalid_request_error）。
        _pcm = profile.get("prompt_cache_mode")
        self.prompt_cache_mode = str(_pcm).strip().lower() if _pcm is not None else ""
        # 只打标记模式（2026-12-06·basalt/Strata 用）：在投影内容块上标 prompt_cache_breakpoint，
        # 但【不发】prompt_cache_options（Strata 当前忽略该参数，其 PR 支持后按标记识别语义边界）。
        # 与 prompt_cache_mode=explicit 并存：显式缓存走全套（发 options + 打标记），
        # prompt_cache_breakpoints=true 走半套（只打标记，给还没支持 options 的 provider 铺路）。
        self.prompt_cache_breakpoints = bool(profile.get("prompt_cache_breakpoints", False))
        # 卡片可显式指定 key 模板（支持 {model}/{session} 占位）；未配则由框架首次使用时生成并持久化。
        self.prompt_cache_key_template = str(profile.get("prompt_cache_key") or "") or None
        # 按模型温度（profile.temperature）：不同 provider 对温度要求不同（如推荐 0.6 vs 1.0）。
        # None=未配置——回退实例默认（运行时全局 temperature）。优先级：请求 overrides > per-profile > 全局。
        self.profile_temperature = profile.get("temperature")
        # in-history system 能力位（2026-09-12·append-not-replace，spec s_eb14a8fd）：该 provider 端点
        # 支持读 messages 序列后部的 system 消息作为有效 prompt（实测 api.deepseek.com 支持：尾部
        # append 一条 system 前缀 hit 94.3% 完整命中）。True 时 SYSTEM 段变化走 append（前缀保持），
        # False（默认）走归一化（现状）。anthropic 形态（system 为顶层参数）天然不支持。
        self.in_history_system = bool(profile.get("in_history_system"))
        # 请求读超时（秒）：profile read_timeout > 全局 settings llm_read_timeout > 默认 240。
        # 语义=httpx read timeout：流式=相邻 chunk 最大间隔（防"卡一下后无限 hang"），
        # 非流式=响应体读窗。connect 恒 10s（秒级发现断网）。详见 _openai_client。
        _rt_cfg = profile.get("read_timeout")
        if _rt_cfg is None or str(_rt_cfg).strip() == "":
            try:
                _rt_cfg = config.load_runtime_settings().get("llm_read_timeout")
            except Exception:
                _rt_cfg = None
        self.read_timeout = (float(_rt_cfg) if _rt_cfg is not None and str(_rt_cfg).strip() != ""
                             else None)
        # connect / write 超时同样可配（2026-09-28 用户问诊：34.7s 就 APITimeoutError，而 read 是 240s
        # ——超时必发生在 connect(默认10s)/write(默认30s)/pool 三段；家庭网络上行慢时大请求体
        # 的 write 可能反复超时）。profile.connect_timeout / write_timeout > settings 同名键 > 默认。
        def _tm(key: str):
            v = profile.get(key)
            if v is None or str(v).strip() == "":
                try:
                    v = config.load_runtime_settings().get(f"llm_{key}")
                except Exception:
                    v = None
            try:
                return float(v) if v is not None and str(v).strip() != "" else None
            except (TypeError, ValueError):
                return None
        self.connect_timeout = _tm("connect_timeout")
        self.write_timeout = _tm("write_timeout")
        self._client = self._openai_client()

    def _ensure_config(self):
        """发请求前校验：无模型配置时给友好错误，指引用户去设置。"""
        if not (self.base_url and self.model):
            raise RuntimeError(
                "尚未配置任何模型。请运行 agt-web，在浏览器「设置」页添加第一个模型"
                "（填 base_url / api_token / model），或在 site-packages/src/ 下复制 "
                "models.example.py 为 models.py 并填入 token 后重启。"
            )

    def _openai_client(self) -> OpenAI:
        """构造 OpenAI SDK 客户端。OpenRouter 端点带归因头（X-Title / HTTP-Referer）——
        其公开 rankings/应用目录按这两个头把调用方识别为独立应用（Agt 消费即上榜，免费曝光）；
        其它 provider 忽略未知头，无影响。
        分级超时（用户提案 2026-09-26：家庭网络卡顿时请求 hang 十分钟没动静）——SDK 默认
        timeout=600s 太钝：connect=10s 秒级发现断网（快速进回退链），read=相邻 chunk 最大间隔
        （流式）/读窗（非流式），默认 240s 容忍长思考模型（DeepSeek 思考期 2-3 分钟不发 chunk）。
        profile `read_timeout`（模型卡片，秒）> settings `llm_read_timeout` > 240。
        max_retries=1：外层已有回退链+全链冷却，SDK 内层少重试一拍，失败更快浮上来。"""
        headers = {}
        if "openrouter.ai" in (self.base_url or ""):
            headers = {"HTTP-Referer": "https://github.com/vgp7758/Agt", "X-Title": "Agt"}
        import httpx
        _rt = float(self.read_timeout or 240)
        _ct = float(getattr(self, "connect_timeout", None) or 10.0)
        # write 默认 120s（2026-10-01 上调，原 30s：大上下文请求体 0.4~0.8MB × 家宽上行
        # 波动时发送期反复撞窗）；>256KB 的请求体另在 _build_kwargs 按体积自适应再放大。
        _wt = float(getattr(self, "write_timeout", None) or 120.0)
        return OpenAI(base_url=self.base_url or "unconfigured://", api_key=self.api_key or "unconfigured",
                      default_headers=headers or None,
                      timeout=httpx.Timeout(connect=_ct, read=_rt, write=_wt, pool=10.0),
                      max_retries=1)

    def _rotate_token(self):
        """轮流切换到下一个 api_token，返回是否成功切换。"""
        if len(self.api_tokens) <= 1:
            return False
        self._token_idx = (self._token_idx + 1) % len(self.api_tokens)
        self.api_key = self.api_tokens[self._token_idx]
        self._client = self._openai_client()
        return True

    def switch_model(self, name: str, _user_initiated: bool = False) -> "LLMClient":
        """运行时热切换模型。Agent 与 Session 共用同一个 LLMClient 对象，切换即全生效。
        _user_initiated=True 时（/model 或 WebUI 切换）：记为 _user_model 并重建有效回退链
        （user_model 提前到链首）；False 时（回退路径自动调用）：只换 profile，不动链。
        尾部统一触发 on_switch 钩子（meta.json 瘦身拆分 2026-11）：用户切换 / 回退 _advance /
        冷却重试三条路径都经本方法——Agent 侧档位建档 adopt-or-recalc 决策在钩子里统一做，
        回退路径此前根本不经过 Agent.switch_model（窗口副本不同步的已知缺口）由此修复。"""
        _prev = {"model_name": self.model_name,
                 "vision_supported": bool(getattr(self, "vision_supported", False))}
        self._apply_profile(config.get_profile(name))
        self.model_name = name
        if _user_initiated:
            self._user_model = name
            self._user_switch_epoch += 1   # 通知进行中的 chat 回退循环：链快照作废，从新链首重来
            self._rebuild_chain()
        if self.on_switch:   # 统一切换钩子（fire after profile applied——钩子内指纹/窗口按新档判）
            try:
                # prev 带旧 provider 名/vision 位：钩子据此 flush 旧 provider 建档（此刻
                # self.model_name 已是新档，直接取会把旧形态写进新 provider 的 tier 文件）
                self.on_switch(name, _user_initiated, _prev)
            except Exception as e:
                _LOG.warning("on_switch 钩子失败（忽略，不影响切换本身）：%s", e)
        return self

    def _cooldown_for(self, n: int) -> float:
        """第 n 次连续失败的冷却秒数（n 从 1 起）：斐波那契递推、封顶 _cooldown_max_seconds。
        种子为 (base, 2*base)：30, 60, 90, 150, 240, 390, 630, 900, 900...
        """
        base = self._cooldown_base_seconds
        cap = self._cooldown_max_seconds
        if n <= 1:
            return min(base, cap)
        if n == 2:
            return min(2 * base, cap)
        prev, cur = base, 2 * base   # 第 1、2 次
        for _ in range(2, n):
            prev, cur = cur, min(prev + cur, cap)
            if cur >= cap:
                break
        return min(cur, cap)

    def _cooldown_remain(self, key: str, now: Optional[float] = None) -> float:
        """该冷却 key 的剩余秒数（<=0 即到期）。读 per-key 实际时长（失败时记录），
        无记录则回退全局 _cooldown_seconds（兼容 temp_ban / 外部手工写入）。"""
        ts = self._provider_cooldown.get(key)
        if ts is None:
            return 0.0
        now = time.time() if now is None else now
        secs = getattr(self, "_cooldown_sec_by_key", {}).get(key, self._cooldown_seconds)
        return secs - (now - ts)

    def temp_ban(self, model: str, secs: float):
        """临时禁用某模型 secs 秒（loop_breaker·2026-11-22 用户提案：检测到重复工具调用
        循环时 ban 当前模型，让回退链下一位接管收尾）。复用 provider 冷却容器——时长按
        【预折旧时间戳】实现：写入 now-(窗口-secs)，全局 _cooldown_seconds 不动，剩余恰为
        secs（不改任何读取逻辑零侵入）。已有更长冷却的键不缩短（保守）。键与 _ck() 同构
        （model:token签名——多 token 轮换的其它签名不在冷却属已知边缘，注释存档）。"""
        import hashlib as _hl
        keys = [k for k in self._provider_cooldown if k.startswith(f"{model}:")]
        if not keys:
            _key = ""
            try:
                _key = str((config.get_profile(model) or {}).get("api_key") or "")
            except Exception:
                pass
            keys = [f"{model}:{_hl.md5(_key.encode()).hexdigest()[:8] if _key else '0'}"]
        ts = time.time() - max(0.0, self._cooldown_seconds - max(1.0, float(secs)))
        for k in keys:
            # 清掉动态退避时长——temp_ban 的语义是"恰好 secs"，按全局基准预折旧计算
            getattr(self, "_cooldown_sec_by_key", {}).pop(k, None)
            self._provider_cooldown[k] = max(ts, self._provider_cooldown.get(k, 0.0))

    def set_fallback(self, chain, policy: Optional[str] = None) -> "LLMClient":
        """设置本实例的回退链/策略（agent .yml 声明的 fallback 注入用，SubAgent 三路径调用）。
        chain: list[str] 或逗号分隔串（空 = 关回退——显式声明空即与全局 settings 隔离）；
        policy: sticky | reset，None = 不改。标记 _fallback_owned 后，WebUI/全局配置不再覆盖。"""
        if isinstance(chain, str):
            chain = [m.strip() for m in chain.split(",") if m.strip()]
        else:
            chain = [str(m).strip() for m in (chain or []) if str(m).strip()]
        self._base_fallback_chain = list(chain)
        self._fallback_owned = True
        if policy in ("sticky", "reset"):
            self.fallback_policy = policy
        self._rebuild_chain()
        return self

    def _rebuild_chain(self):
        """重建有效回退链：_user_model 始终在链首 + base_chain 其余按原序（去重）。
        base_chain 为空时 effective chain 也为空（无回退）。"""
        if self._base_fallback_chain:
            self.fallback_chain = ([self._user_model]
                                 + [m for m in self._base_fallback_chain if m != self._user_model])
        else:
            self.fallback_chain = []

    def _net_wait_max(self) -> float:
        """断网等待预算（秒）：settings `net_wait_max`，默认 300；<=0 关闭断网等待机制。"""
        try:
            v = config.load_runtime_settings().get("net_wait_max")
        except Exception:
            v = None
        try:
            return float(v) if v is not None else 300.0
        except Exception:
            return 300.0

    def _wait_net_recover(self, budget: float) -> float:
        """等网恢复循环（15s 间隔探测锚点）。返回实际等待秒数（恢复或预算耗尽都返回）。"""
        t0 = time.time()
        _LOG.warning("[网络] 确认本机断网（锚点全不通），暂停回退、等网恢复（本次调用预算 %.0fs）…", budget)
        while time.time() - t0 < budget:
            time.sleep(min(15.0, max(0.5, budget - (time.time() - t0))))
            if _probe_anchors() > 0:
                _LOG.warning("[网络] 已恢复（等待 %.0fs），重试 %s", time.time() - t0, self.model_name)
                return time.time() - t0
        _LOG.error("[网络] 等待 %.0fs 仍未恢复，交回回退链", time.time() - t0)
        return time.time() - t0

    def _head_cooldown_remain(self, model: str) -> float:
        """链首 model 的冷却剩余秒数（<=0 即可用）。键与回退循环 _ck() 同构（model:token签名，
        取该卡片首个 token）——_maybe_reset_to_head 据此决定本次是否切回：切进一个仍在冷却的
        链首只会被循环立刻跳过，白白触发两趟切换钩子（投影形态来回翻、链首的异步重定型被
        当场打断留下半截建档——20048 basalt 实锤）。"""
        try:
            _prof = config.get_profile(model) or {}
        except Exception:
            _prof = {}
        _tok = str(_prof.get("api_key") or "")
        if not _tok:
            _toks = _prof.get("api_tokens")
            if isinstance(_toks, (list, tuple)) and _toks:
                _tok = str(_toks[0])
        import hashlib as _hl
        _sig = _hl.md5(_tok.encode()).hexdigest()[:8] if _tok else "0"
        return self._cooldown_remain(f"{model}:{_sig}")

    def maybe_reset_to_head(self):
        """reset 策略：每次调用前若已偏离用户选的模型（_user_model），先切回去（公开入口——
        Agent._chat_msgs 在【投影装配之前】调，见那里的注释）。
        限流常是临时波动，首选模型可能已恢复，故下一轮重新从用户选的模型尝试。
        sticky 策略时不动作（回退后保持在回退到的模型，不自动切回）。
        链首仍在冷却 → 本次不切回（见 _head_cooldown_remain）。
        （2026-10-09 实锤修复：本方法此前只有 docstring 没有实现体——reset 从未生效，
        回退后永远停在后备模型，表现为"选了 reset 却一直不重置回来"。）"""
        if self.fallback_policy != "reset":
            return
        if self.model_name == self._user_model:
            return
        _remain = self._head_cooldown_remain(self._user_model)
        if _remain > 0:
            _LOG.info("[reset] 链首 %s 冷却中（剩余%.0fs）→ 本次保持 %s，不切回",
                      self._user_model, _remain, self.model_name)
            return
        _LOG.info("[reset] 回退策略 reset 生效：%s → 切回用户首选 %s（若临时故障已过即恢复）",
                  self.model_name, self._user_model)
        try:
            self.switch_model(self._user_model, _user_initiated=False)
        except Exception as e:
            _LOG.warning("[reset] 切回 %s 失败（保持 %s）：%s", self._user_model, self.model_name, e)

    _maybe_reset_to_head = maybe_reset_to_head   # 旧名兼容（chat 循环内两处调用）

    # ========== Provider 参数硬约束规则表（用户提案 2026-09-01：base_url+model 预检查） ==========
    # 已知各家 API 的硬性参数差异——请求前自动修正（用户无感知；profile 的 param_lock 是显式定制层，
    # 本表是内置兜底层：手配模型未走 onboarding 也受保护）。知识随版本分发。
    # url_has/model_has：base_url / model id 的子串匹配（大小写敏感按原文）；
    # fix：强制参数值（覆盖一切来源）；omit：永不发送的参数；set：自动置位的 profile 级标志。
    _PROVIDER_PARAM_RULES = [
        # Kimi（Moonshot 及聚合端点）：temperature 必须为 1（其它值 400——用户实测）
        {"url_has": "moonshot", "model_has": "imi", "fix": {"temperature": 1.0}},
        {"url_has": "modelscope", "model_has": "imi", "fix": {"temperature": 1.0}},
        # 智谱"始终思考"系（flash）：不能发 enable_thinking=false（400 code 1210）——
        # thinking 三态（profile 档位）是主路径；这里按 model 含 flash 双保险 omit
        {"url_has": "bigmodel", "model_has": "flash", "omit": ["enable_thinking"]},
        # DeepSeek 官方端点：历史中带 tool_calls 的 assistant 消息必须有 reasoning_content 字段
        {"url_has": "api.deepseek.com", "set": {"requires_reasoning_in_history": True}},
    ]

    def _match_provider_rules(self) -> list[dict]:
        """当前 profile（base_url+model）命中的内置规则集。"""
        hits = []
        for r in self._PROVIDER_PARAM_RULES:
            if r.get("url_has") and r["url_has"] not in (self.base_url or ""):
                continue
            if r.get("model_has") and r["model_has"] not in (self.model or ""):
                continue
            hits.append(r)
        return hits

    def _build_kwargs(self, messages, stream: bool, **overrides) -> dict:
        """组装请求参数。tools / tool_choice 等可通过 overrides 透传。
        enable_thinking / timeout 可经 overrides 按 call 覆盖实例默认值（工作流 LLM 节点 per-node 设置）。"""
        enable_thinking = overrides.pop("enable_thinking", self.enable_thinking)
        timeout = overrides.pop("timeout", None)
        temperature = overrides.pop("temperature",
                                    self.profile_temperature if self.profile_temperature is not None else self.temperature)
        # DeepSeek 思考模式要求历史中带 tool_calls 的 assistant 消息必须有 reasoning_content 字段；
        # 跨模型混用时（非思考模型产生的 tool_calls 步骤无 reasoning）会 400。
        # 这里给缺字段的补空串占位（DeepSeek 只校验字段存在性，空串即可）。
        msgs = messages
        if self.requires_reasoning_in_history:
            msgs = []
            for m in messages:
                if (m.get("role") == "assistant" and m.get("tool_calls")
                        and "reasoning_content" not in m):
                    m = dict(m)  # 浅拷贝，不修改原始
                    m["reasoning_content"] = ""
                msgs.append(m)
        if not self.vision_supported:
            # 出口保险（20048 t243 实锤）：非视觉模型发送前掩码残留的 image_url 块
            # （冻结渲染缓存/召回路径漏网）——防 glm-5.3 端点 1210 连环冷却回退。
            msgs = _mask_image_parts(msgs)
        kwargs = {
            "model": self.model,
            "messages": msgs,
            "temperature": temperature,
            "stream": stream,
        }
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        # enable_thinking 是 Qwen/ModelScope 专有透传参数；对不支持的 provider 不发，避免 400。
        # 档位模式（GLM 类"始终思考"模型，用户提案 2026-08-31）：不发 enable_thinking（对这类模型
        # 是 400 code 1210），改发 thinking={"type": 档位}；enable_thinking override 在档位模式下忽略。
        # 优先级：per-node 档位（工作流 LLM 节点 overrides thinking_tier）> profile 档位 > enable_thinking。
        _tier = overrides.pop("thinking_tier", None) or self.thinking_type
        if _tier:
            kwargs["extra_body"] = {"thinking": {"type": _tier}}
        elif self.thinking_supported:
            kwargs["extra_body"] = {"enable_thinking": enable_thinking}
        if timeout is not None:
            kwargs["timeout"] = timeout
        kwargs.update(overrides)
        # 显式提示词缓存（仅 prompt_cache_mode=explicit 的模型；OpenAI GPT-5.6+）：
        # prompt_cache_options 是 Responses API 顶层参数；Chat Completions 经 extra_body 透传。
        # 无 key 时只发 mode（此时框架仍会在消息内容块上打断点——单独发 mode 也有效）。
        if self.prompt_cache_mode == "explicit":
            # Chat Completions 走 extra_body 透传（OpenAI SDK 对未知顶层参数会 TypeError）；
            # 已有 extra_body（thinking 等）时合并，不覆盖。Response API 路径另在下方处理。
            _eb = kwargs.get("extra_body")
            if not isinstance(_eb, dict):
                _eb = {}
            _eb["prompt_cache_options"] = {"mode": "explicit"}
            _key = ""
            if self.prompt_cache_key_provider:
                try:
                    _key = self.prompt_cache_key_provider(self.model_name, self.prompt_cache_key_template)
                except Exception as e:
                    _LOG.warning("显式缓存 key 生成失败（降级无 key）：%s", e)
            if _key:
                _eb["prompt_cache_key"] = _key
            kwargs["extra_body"] = _eb
        # —— 参数硬约束尾段（优先级：内置规则 fix > profile param_lock > 请求 override > 全局）——
        # 内置规则 fix（API 会 400 的硬约束——如 Kimi temperature 必须 1）/ omit（如智谱 flash
        # 不能发 enable_thinking）——base_url+model 匹配，用户无感知自动修正
        for r in self._match_provider_rules():
            for k, v in (r.get("fix") or {}).items():
                kwargs[k] = v
            for k in (r.get("omit") or []):
                kwargs.pop(k, None)
                if isinstance(kwargs.get("extra_body"), dict):
                    kwargs["extra_body"].pop(k, None)
        # profile param_lock：锁定的参数以 profile 值强制（覆盖请求 override/全局）
        for k in self.param_lock:
            if k == "temperature" and self.profile_temperature is not None:
                kwargs["temperature"] = self.profile_temperature
        # profile param_omit：永不发送
        for k in self.param_omit:
            kwargs.pop(k, None)
            if isinstance(kwargs.get("extra_body"), dict):
                kwargs["extra_body"].pop(k, None)
        # write 超时按请求体自适应放大（>256KB 才介入；显式 timeout override / 硬约束优先——
        # 上面的 kwargs.update(overrides) 与 rules fix 已先落位，这里只补"没有显式设置"的场景）
        if "timeout" not in kwargs:
            _wt_cfg = float(getattr(self, "write_timeout", None) or 120.0)
            _wt_eff = _adaptive_write_timeout(kwargs, _wt_cfg)
            if _wt_eff > _wt_cfg:
                import httpx
                kwargs["timeout"] = httpx.Timeout(
                    connect=float(getattr(self, "connect_timeout", None) or 10.0),
                    read=float(self.read_timeout or 240),
                    write=_wt_eff, pool=10.0)
        return kwargs

    def _backoff(self, attempt: int) -> float:
        """退避序列：5, 6, 11, 17, 28……（5/6 起的斐波那契式增长）。
        初始间隔稍长，避免短间隔连撞限流被反复拒绝。"""
        a, b = 5, 6
        for _ in range(attempt):
            a, b = b, a + b
        return float(a)

    def _complete_via_completer(self, messages, reasoning: str) -> str:
        """用 reasoning_completer 指定的非思考模型，据 reasoning 补出 content。
        用临时 client，不扰动主 client 的模型/token 状态；失败返回 ''（回退原处理，不引入新故障）。"""
        try:
            p = config.get_profile(self.reasoning_completer)
            tok = (p.get("api_tokens") or [p.get("api_token", "")])[0]
            tmp = OpenAI(base_url=p["base_url"], api_key=tok)
            primed = list(messages) + [{"role": "system", "content":
                "下面是推理模型刚才的完整思考过程。请直接据此输出最终回答正文（结论/答案），"
                "不要复述思考过程：\n\n" + reasoning}]
            _t0 = time.time()
            r = tmp.chat.completions.create(model=p["model"], messages=primed,
                                            temperature=p.get("temperature", self.temperature))
            ch = r.choices or []
            content = ((ch[0].message.model_dump().get("content") if ch else "") or "").strip()
            self._record_call(messages=primed, attempt=1, max_tokens=None,
                              finish_reason=(ch[0].finish_reason if ch else None),
                              usage=(r.usage.model_dump() if r.usage else None),
                              elapsed=time.time() - _t0, outcome=("success" if content else "empty"),
                              content=content, completer=True, model=p["model"],
                              resp_model=getattr(r, "model", None), scene="completer")
            return content
        except Exception as e:
            self._record_call(messages=messages, attempt=1, max_tokens=None, finish_reason=None, usage=None,
                              elapsed=0.0, outcome="error", error=f"{type(e).__name__}: {str(e)[:200]}",
                              completer=True, model=self.reasoning_completer)
            _LOG.warning("reasoning_completer(%s) 补全失败：%s，回退原处理", self.reasoning_completer, e)
            return ""

    def chat(self, messages, scene: str = None, turn: int = None, step: int = None,
             _chain: list = None, cancel_event=None, **overrides) -> LLMResponse:
        """普通（非流式）调用。空响应退避重试；多 token 轮流；耗完后沿回退链切换模型。
        scene：调用时机标注（react主循环/hook:before_turn/recap/debug/wrap_up/completer...），
        记入 llm_calls.jsonl 供 /stats 折线 tooltip 展示；不传则取 hook 线程上下文（_HOOK_SCENE，
        本线程内跑的钩子工作流）或默认 'llm.chat'。不进 API 请求参数。
        turn/step：与投影转储（projections/t{turn}_s{step}_*.txt）同源的轮/步标记，记入
        llm_calls.jsonl——/stats tooltip 可显示 'react · t220 · s0' 直接对上投影文件。
        _chain：本次调用的回退链（用户裁定 2026-09-15）。list（含空 list）= 显式指定链
        （react 调用传 Agent 声明的链，空 list = 显式无回退）；None（默认）= 不覆盖，
        走实例链（钩子/工作流/utility 等非 react 调用：settings 默认链 / yml 声明链）。"""
        _sv_tok = _SCENE_CTX.set(scene or _HOOK_SCENE.get() or "llm.chat")   # 线程隔离：sink（日志面板）据此在日志尾部附场景
        _ts_tok = _TURNSTEP_CTX.set((turn, step)) if turn is not None else None
        # _chain 语义（用户裁定 2026-09-15）：list（含空 list）= 显式指定链（react 调用传 Agent 声明的链，
        # 空 list = 显式无回退）；None（默认）= 不覆盖，走实例链（钩子/工作流/utility 等非 react 调用）。
        _chain_tok = _CHAIN_OVERRIDE.set([str(m).strip() for m in (_chain or []) if str(m).strip()]) \
            if _chain is not None else None
        # cancel_event：立刻响应模式的中断令牌。非 None 时 _chat_inner 会切流式并在 chunk 间检查；
        # 置位抛 LLMCancelled（BaseException 子类，穿透回退链的 except Exception）。
        _cancel_tok = _CANCEL_CTX.set(cancel_event) if cancel_event is not None else None
        try:
            return self._chat_with_fallback(messages, **overrides)
        finally:
            _SCENE_CTX.reset(_sv_tok)
            if _ts_tok is not None:
                _TURNSTEP_CTX.reset(_ts_tok)
            if _chain_tok is not None:
                _CHAIN_OVERRIDE.reset(_chain_tok)
            if _cancel_tok is not None:
                _CANCEL_CTX.reset(_cancel_tok)

    def _chat_with_fallback(self, messages, **overrides) -> LLMResponse:
        """chat 的回退循环主体（token 轮换 → 模型回退链）。被 chat() 包住注入 scene/_chain 上下文。
        新增 provider 冷却（用户提案 2026-09-02）：model+token 签名失败后 N 秒内跳过——
        避免连续撞同一个故障端点/token。成功后自动清除冷却态。"""
        import hashlib
        # 回退链优先级（用户裁定 2026-09-15）：
        #   ① 本次调用的 _chain 覆盖（Agent 自己的 react 链——yml 声明 / 无声明=无回退）
        #   ② 否则用实例链（settings 全局链 / yml 声明链）——供钩子/工作流/utility 等非 react 调用
        # 覆盖走本地链、不写 self.fallback_chain：react 链写回实例会与非 react 调用互相覆盖
        # （utility client 可能被多线程并发共用），跨轮/切模型也不稳定（见 _CHAIN_OVERRIDE 注释）。
        _override = _CHAIN_OVERRIDE.get()
        if _override is not None:
            chain = [self._user_model] + [m for m in _override if m != self._user_model]
        else:
            self._rebuild_chain()
            chain = list(self.fallback_chain)
        self._maybe_reset_to_head()
        self.last_failures = []   # 每次调用重新收集（回退链全失败时 UI 生成充值入口）

        def _ck():
            tok_sig = hashlib.md5(self.api_key.encode()).hexdigest()[:8] if self.api_key else "0"
            return f"{self.model_name}:{tok_sig}"

        def _cooled(key):
            remain = self._cooldown_remain(key)
            if remain <= 0:
                self._provider_cooldown.pop(key, None)
                self._cooldown_sec_by_key.pop(key, None)
                return False
            return True

        def _nearest_cooldown():
            """回退链上仍在冷却的 (model, 剩余秒) 里剩余最短的一个；全不在冷却则 None。
            冷却键形如 model:token签名，前缀匹配到冒号为止即 model 名精确匹配。"""
            best = None
            now = time.time()
            for m in chain:
                for k, ts in self._provider_cooldown.items():
                    if not k.startswith(m + ":"):
                        continue
                    remain = self._cooldown_remain(k, now)
                    if remain > 0 and (best is None or remain < best[1]):
                        best = (m, remain)
            return best

        def _advance(reason, from_cooldown=False):
            """推进到下一个可用 provider。from_cooldown=True 表示冷却跳过（无退避）。"""
            # 用户切换检测（2026-09-28 用户实锤）：本次调用进行中用户切了模型——model_name 已是
            # 新链首，旧链快照作废（下方 chain.index 会 ValueError；即使恰好在链中也会踩掉刚切的
            # 模型）。不推进直接 return，让 while 循环顶部的重建逻辑接管（重建链+tried 清零+新链首试）。
            if self._user_switch_epoch != epoch0:
                _LOG.info("本调用进行中用户切换了模型 → 跳过 _advance，交由循环顶部重建链")
                return
            if self.model_name not in tried:
                tried.append(self.model_name)
            if not chain:
                _LOG.error("调用失败且无回退链: %s", reason)
                raise RuntimeError(f"调用失败且无回退链: {reason}")
            try:
                idx = chain.index(self.model_name)
            except ValueError:
                raise RuntimeError(f"当前模型 {self.model_name} 不在回退链中")
            next_m = None
            for m in chain[idx + 1:]:
                if m not in tried:
                    next_m = m
                    break
            if not next_m:
                # 全链已试尽。链上成员可能只是"冷却中"被跳过（失败即进冷却，冷却窗内重发会被整链跳过）。
                # 等待策略（2026-09-16 修正）：仅当最短冷却剩余 ≤ COOLDOWN_WAIT_MAX 才睡等重试；
                # 原实现无脑 sleep(剩余)（可达 300s）会把 react 整轮卡死五分钟（用户实测困惑：
                # "第一个模型失败后就没动静了"）。超阈值直接报错，并把各成员冷却剩余一并抛出
                # （UI 侧据 last_failures 显示重试/充值入口；并发场景也不该睡占工作线程）。
                near = _nearest_cooldown()
                _cd_now = time.time()
                _cd_best = {}                       # model → 最短剩余（同 model 多 token 签名只报最短一条）
                for _m in chain:
                    for _k, _ts in self._provider_cooldown.items():
                        if not _k.startswith(_m + ":"):
                            continue
                        _remain = self._cooldown_remain(_k, _cd_now)
                        if _remain > 0 and (_m not in _cd_best or _remain < _cd_best[_m]):
                            _cd_best[_m] = _remain
                cd_detail = ", ".join("%s 剩%.0fs" % (_m, _v) for _m, _v in _cd_best.items())
                if near and waits_left[0] > 0 and near[1] <= COOLDOWN_WAIT_MAX:
                    waits_left[0] -= 1
                    _LOG.warning("回退链全在冷却：等 %s 解冻(剩余%.0fs，≤%.0fs 阈值)后重试整链（等待配额剩%d）",
                                 near[0], near[1], COOLDOWN_WAIT_MAX, waits_left[0])
                    time.sleep(near[1] + 1.0)
                    tried[:] = [near[0]]
                    tried_tokens[0] = 0
                    self.switch_model(near[0])
                    return
                # 存档点（doctor 工具族 2026-10-16 用户裁定）：回退链耗尽、异常即将抛出前
                # 冻结本次失败请求全文 → self.last_failed_messages。req_inspect/req_probe
                # 据此逐条体检/试修；成功调用不清除——保留最近一次失败现场（诊断价值 > 内存）。
                try:
                    self.last_failed_messages = copy.deepcopy(messages)
                except Exception:
                    pass
                _LOG.error("回退链耗尽 tried=%s 原因=%s 冷却=%s", tried, reason, cd_detail or "无")
                # 冷却覆盖真实原因时找回链上最近一次真实失败（doctor 2026-11-12 诊断建议：
                # reason 被跳过路径覆盖成"冷却中(剩余Xs)"，spark 首败的 400 详情就此丢失，
                # 诊断方无从判断数据问题与否——从 last_failures 反查非 cooldown 记录补上）。
                if reason.startswith("冷却中"):
                    _real = next((f for f in reversed(getattr(self, "_failure_history", []))
                                  if f.get("cls") != "cooldown"), None)
                    if _real:
                        reason += (f"；链上最近真实失败: [{_real.get('model')}] "
                                   f"{_real.get('err')}: {str(_real.get('msg'))[:140]}")
                raise RuntimeError(
                    f"回退链不可用（已试: {', '.join(tried)}）：{reason}"
                    + (f"；其余成员冷却中: {cd_detail}" if cd_detail else ""))
            tried.append(next_m)
            tried_tokens[0] = 0
            if from_cooldown:
                _LOG.info("冷却跳过 %s→%s 原因=%s", self.model_name, next_m, reason)
            else:
                _LOG.warning("回退 %s→%s 原因=%s 退避%.0fs",
                             self.model_name, next_m, reason, self._backoff(len(tried) - 1))
                time.sleep(self._backoff(len(tried) - 1))
            self.switch_model(next_m)

        tried_tokens = [0]          # 用 list 包一层让 _advance 能修改（闭包）
        healed_img = [False]         # 坏图自愈已用标记（同 chat 调用最多一次，用户提案 2026-10-16）
        tried = [self.model_name]   # 本次调用内已试过的 model 名
        waits_left = [2]            # 全链冷却时的等待配额（防死等：至多睡两个冷却窗再真报错）
        net_waited = [0.0]          # 本次调用累计等网秒数（上限 net_wait_max，2026-09-26）
        epoch0 = self._user_switch_epoch   # 用户切换纪元快照（循环中变了=本次调用期间用户切了模型）

        def _rebuild_local_chain():
            """按当前上下文重建链（override 优先，否则实例链）——用户切换后旧链快照作废时用。"""
            if _override is not None:
                return [self._user_model] + [m for m in _override if m != self._user_model]
            self._rebuild_chain()
            return list(self.fallback_chain)

        while True:
            # ★ 用户切换检测（2026-09-28 用户实锤：轮进行中 WebUI 切模型，进行中的回退循环
            # 索引没重置、没立刻应用新链首）——旧循环的 chain 是切换前的快照：新模型不在旧链会
            # 炸"当前模型不在回退链中"；恰好在旧链则 _advance 踩掉刚切的模型。纪元变了 →
            # 重建链、tried 清零（旧失败成员的冷却仍在，_cooled 会正确跳过），从新链首重来。
            if self._user_switch_epoch != epoch0:
                epoch0 = self._user_switch_epoch
                chain = _rebuild_local_chain()
                tried = [self.model_name]
                tried_tokens[0] = 0
                net_waited[0] = 0.0
                _LOG.info("本次调用进行中用户切换了模型 → 重建回退链，从新链首 %s 开始", self.model_name)
                continue

            ck = _ck()

            # 冷却检查：该 model+token 组合还在冷却窗口 → 直接跳过（不走 _chat_inner）
            if _cooled(ck):
                remain = self._cooldown_remain(ck)
                self.last_failures.append({"model": self.model_name, "err": "Cooldown",
                                            "cls": "cooldown",
                                            "msg": f"冷却中跳过(剩余{remain:.0f}s，上次失败)",
                                            "provider": "", "url": ""})
                _advance(f"冷却中(剩余{remain:.0f}s)", from_cooldown=True)
                continue

            # 已试过（非冷却，如 reset 策略重复切回）→ 跳过
            if self.model_name in tried and tried.index(self.model_name) < len(tried) - 1:
                _advance("已尝试过", from_cooldown=True)
                continue

            if self.model_name not in tried:
                tried.append(self.model_name)

            try:
                resp = self._chat_inner(messages, **overrides)
                # 成功！清除该 provider+token 的冷却态（恢复即可用）
                # 斐波那契退避：只清【该 key】的连败计数——回退链上别的 provider 成功
                # 不动本 key 的退避进度（reset 策略下每轮主模型失败时才能持续爬升）
                self._provider_cooldown.pop(ck, None)
                self._cooldown_sec_by_key.pop(ck, None)
                self._fail_streak_by_key.pop(ck, None)
                self._window_exceeded.discard(self.model_name)   # 成功即解除超窗标记（投影已适配）
                if len(self.api_tokens) > 1 and self.token_rotate:
                    self._rotate_token()
                if (self.reasoning_completer and (resp.reasoning or "").strip()
                        and not (resp.content or "").strip() and not resp.tool_calls):
                    _LOG.info("思考模型只回 reasoning 无 content，交 %s 据 reasoning 补正文", self.reasoning_completer)
                    content = self._complete_via_completer(messages, resp.reasoning)
                    if content:
                        resp.content = content
                return resp
            except (RuntimeError, RateLimitError, APITimeoutError, APIConnectionError,
                    BadRequestError, InternalServerError,
                    PermissionDeniedError, AuthenticationError, NotFoundError,
                    UnicodeDecodeError) as e:
                # UnicodeDecodeError（2026-12-03 实锤）：provider 回包体含非法 UTF-8
                # （SDK 解响应体时炸，byte 0xb5 at pos 1）——属 provider 侧故障，
                # 必须走下面的冷却+回退链，否则穿透整条链炸掉整轮（此前漏捕获）。
                # 限流 → token 轮换（同 model 内部，不进冷却——只是配额问题）
                if isinstance(e, RateLimitError) and tried_tokens[0] < len(self.api_tokens) - 1:
                    tried_tokens[0] += 1
                    self._rotate_token()
                    _LOG.warning("限流，换 token 重试 (%d/%d) 原因=%s",
                                 tried_tokens[0] + 1, len(self.api_tokens), type(e).__name__)
                    continue
                # ★ 断网等待（2026-09-26 用户提案）：网络类失败且锚点确认本机断网 →
                #   换哪个 provider 都卡，回退链白烧一圈还全进冷却——等网恢复后重试
                #   同一个 provider（不记冷却、不 _advance）。累计预算 net_wait_max
                #   （settings，默认 300s，0=关闭）；等不回则落到下面原逻辑（冷却回退）。
                if isinstance(e, (APITimeoutError, APIConnectionError)):
                    _mw = self._net_wait_max()
                    if _mw > 0 and net_waited[0] < _mw and _net_is_down():
                        net_waited[0] += self._wait_net_recover(_mw - net_waited[0])
                        if _probe_anchors() > 0:
                            continue   # 网已恢复 → 原样重试当前 provider
                        # 预算耗尽仍断 → 落到下面原逻辑（记冷却、回退链）
                # 坏图剔除自愈（用户提案 2026-10-16）：400 且错误文本含图解码失败特征 →
                # 剔除消息里全部 image_url 部件后【同模型】重试（不记冷却、不回退、不换 token）。
                # 实锤场景：worker 施工三连炸——装配里混入坏图，glm-flash/glm/deepseek 全 400
                # 连锁冷却 → dispatch 钩子无限重派。图剔除后请求即正常（图本来就不该在那）。
                if isinstance(e, BadRequestError) and not healed_img[0] and _img_decode_reject(e):
                    healed_img[0] = True   # 每次调用最多自愈一次（防坏数据循环）
                    _n = _strip_image_parts(messages)
                    if _n:
                        _LOG.warning("坏图自愈：剔除 %d 个 image_url 部件，同模型重试（%s）", _n, str(e)[:110])
                        continue

                # ★ 超窗拒收识别（2026-11-29 20048 basalt 实锤）：错误文本是「prompt 超过 context
                # window」——不是 provider 故障，是投影没按该模型窗口压缩（reset 切回发生在投影
                # 装配之后 / 建档锚点失真）。记名 → 该 provider 档位建档作废，下次切入强制重算
                # （Session._decide_switch_shape 查 _window_exceeded）。冷却照记（防止每步白撞）。
                if _is_window_exceeded(e):
                    self._window_exceeded.add(self.model_name)
                    _LOG.warning("⚠️ %s 报超窗拒收（投影未按其窗口压缩）——其档位建档作废，下次切入强制重算：%s",
                                 self.model_name, str(e)[:160])

                # 其它失败 → 记录冷却（model+token 签名）
                # 401/403/404（鉴权/配额/模型不存在）也走回退（2026-09-08 用户调试 flatkey 余额 403 直接炸轮的根因）：
                # 该 provider 不可用不代表链上其它也不可用——冷却后切下一个，保证会话不断
                # 斐波那契退避：该 key 的连败次数 +1 → 实际冷却秒数（仅该 key 成功才清零）
                _streak = self._fail_streak_by_key.get(ck, 0) + 1
                self._fail_streak_by_key[ck] = _streak
                _fail_cd = self._cooldown_for(_streak)
                self._provider_cooldown[ck] = time.time()
                self._cooldown_sec_by_key[ck] = _fail_cd
                try:
                    _prov, _rurl = _recharge_url_for(self.model_name, str(e))
                except Exception:
                    _prov, _rurl = "", ""
                _stg = _timeout_stage(e) if isinstance(e, (APITimeoutError, APIConnectionError)) else ""
                # 端点拒图自愈（用户实锤 2026-09-30·glm-5.3 端点 1210）：卡片 vision=True
                # 但端点不支持 image_url → 降 vision 位并上抛 ImageUnsupportedError——
                # agent 捕获后重刷投影（文字占位）同模型重试，不进回退链换模型。
                if self.vision_supported and _is_img_reject(e):
                    self.vision_supported = False
                    raise ImageUnsupportedError(str(e)) from e
                self.last_failures.append({
                    "model": self.model_name, "err": type(e).__name__,
                    "cls": _classify_err(e), "msg": str(e)[:200] + (f" [{_stg}]" if _stg else ""),
                    "provider": _prov, "url": _rurl})
                # 跨调用滚动保留（冷却窗内的后续调用 raise 时要引用——见 _failure_history 注释）
                self._failure_history.append(self.last_failures[-1])
                if len(self._failure_history) > 50:
                    del self._failure_history[:-50]
                if isinstance(e, (PermissionDeniedError, AuthenticationError, NotFoundError)):
                    _LOG.warning("provider %s 鉴权/配额/模型错误（%s），冷却 %ds 并回退（连续失败第%d次）：%s",
                                 ck, getattr(e, "status_code", "?"), _fail_cd,
                                 _streak, str(e)[:200])
                else:
                    _LOG.warning("provider %s 失败，进入 %ds 冷却（连续失败第%d次）：%s%s",
                                 ck, _fail_cd, _streak, type(e).__name__,
                                 (f"（超时阶段：{_stg}）" if _stg else ""))
                _advance(str(e))

    def _record_call(self, *, messages, attempt, max_tokens, finish_reason, usage,
                     elapsed, outcome, content="", reasoning="", tool_calls=0,
                     error=None, completer=False, model=None, resp_model=None, scene=None):
        """把一次 LLM 调用记到 llm_calls 流水（供 /stats 聚合）。recorder 未注入则跳过。
        model=provider 名（如 proxy）；resp_model=API 回包里的实际模型字段（如 glm-5.2）。
        scene=调用时机（react/hook:before_turn/recap/debug/completer/llm.chat）；
        不传时取当前线程 scene 上下文（_SCENE_CTX，chat() 进入时注入）。"""
        rec = self.call_recorder
        if rec is None:
            return
        try:
            from llm_call_log import normalize_usage
            _ts = _TURNSTEP_CTX.get()   # (turn, step)：react 主循环的轮/步标记（对上 projections 文件名）
            rec({
                "ts": time.time(),
                "model": model or self.model_name,
                "resp_model": resp_model or "",
                "scene": scene or _SCENE_CTX.get() or "llm.chat",
                **({"turn": _ts[0], "step": _ts[1]} if _ts else {}),
                "attempt": attempt, "max_tokens": max_tokens,
                "finish_reason": finish_reason, "usage": normalize_usage(usage),
                "elapsed": round(elapsed, 2), "outcome": outcome,
                "content_len": len(content or ""), "reasoning_len": len(reasoning or ""),
                "tool_calls": tool_calls, "error": error, "completer": completer,
                "msgs_count": len(messages or []),
                "msgs_chars": sum(len(str((m or {}).get("content", "") or "")) for m in (messages or [])),
            })
        except Exception:
            pass

    def _chat_inner_cancellable(self, messages, cancel_event, **overrides) -> LLMResponse:
        """可取消的单模型调用（仅 interrupt_mode=immediate 的 react 主调用走此路）。
        与 _chat_inner 同职责（空响应重试 / 截断重试 / 记账），区别：
          ① stream=True 逐 chunk 聚合，chunk 间检查 cancel_event；
          ② 置位立即抛 LLMCancelled（BaseException），穿透回退链不被换模型重试吞掉；
          ③ 仅一次模型、无内部换模型——回退链仍由外层 _chat_with_fallback 管（取消不发生回退）。
        取消时的部分输出随 LLMCancelled.partial 带出，供 UI 展示"已取消"提示。"""
        self._ensure_config()
        cur_max_tokens = overrides.get("max_tokens", self.max_tokens)
        content_parts, reasoning_parts, tool_call_fragments = [], [], {}
        last_usage = None
        for attempt in range(self.max_retries):
            if cancel_event.is_set():
                raise LLMCancelled("".join(reasoning_parts) + "".join(content_parts))
            _t0 = time.time()
            kw = dict(overrides)
            if cur_max_tokens is not None:
                kw["max_tokens"] = cur_max_tokens
            try:
                stream = self._client.chat.completions.create(
                    **self._build_kwargs(messages, stream=True, **kw))
            except Exception as e:
                self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                  finish_reason=None, usage=None, elapsed=time.time() - _t0,
                                  outcome="error", error=f"{type(e).__name__}: {str(e)[:200]}")
                raise
            content_parts, reasoning_parts, tool_call_fragments = [], [], {}
            usage = None
            finish_reason = None
            try:
                for chunk in stream:
                    # 取消检查点：每个 chunk 都看，插话最快一个 token 间隔内生效
                    if cancel_event.is_set():
                        try:
                            stream.close()
                        except Exception:
                            pass
                        raise LLMCancelled("".join(reasoning_parts) + "".join(content_parts))
                    if chunk.usage:
                        usage = chunk.usage.model_dump()
                    if not chunk.choices:
                        continue
                    ch0 = chunk.choices[0]
                    if ch0.finish_reason:
                        finish_reason = ch0.finish_reason
                    delta = ch0.delta.model_dump()
                    if delta.get("reasoning_content"):
                        reasoning_parts.append(delta["reasoning_content"])
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                    for tc in (delta.get("tool_calls") or []):   # arguments 分块到达，按 index 累积
                        idx = tc.get("index", 0)
                        frag = tool_call_fragments.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                        if tc.get("id"):
                            frag["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            frag["name"] += fn["name"]
                        if fn.get("arguments"):
                            frag["arguments"] += fn["arguments"]
            finally:
                # 正常读完/异常/取消都关流，防 SDK 连接泄漏（取消路径 stream.close 上方已调，重复关无害）
                try:
                    stream.close()
                except Exception:
                    pass
            last_usage = usage
            _elapsed = time.time() - _t0
            if content_parts or reasoning_parts or tool_call_fragments:
                tool_calls = []
                for idx in sorted(tool_call_fragments):
                    f = tool_call_fragments[idx]
                    try:
                        args = json.loads(f["arguments"]) if f["arguments"] else {}
                    except json.JSONDecodeError:
                        args = {"_raw_arguments": f["arguments"]}
                    tool_calls.append({"id": f["id"], "name": f["name"], "arguments": args})
                if finish_reason == "length":
                    bumped = _bump_max_tokens(cur_max_tokens)
                    self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                      finish_reason="length", usage=usage, elapsed=_elapsed,
                                      outcome="truncated", resp_model=self.model_name)
                    _LOG.warning("⚠️ 流式响应被 max_tokens 截断(%s→%s)，重试 %d/%d",
                                 cur_max_tokens, bumped, attempt + 1, self.max_retries)
                    cur_max_tokens = bumped
                    if cancel_event.wait(self._backoff(attempt)):   # 退避期间也能被插话打断
                        raise LLMCancelled("".join(reasoning_parts) + "".join(content_parts))
                    continue
                self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                  finish_reason=finish_reason, usage=usage, elapsed=_elapsed,
                                  outcome="success", content="".join(content_parts),
                                  reasoning="".join(reasoning_parts), tool_calls=len(tool_calls),
                                  resp_model=self.model_name)
                return _postprocess_response(LLMResponse(
                    content="".join(content_parts), reasoning="".join(reasoning_parts),
                    tool_calls=tool_calls, usage=usage, finish_reason=finish_reason,
                ))
            self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                              finish_reason=None, usage=usage, elapsed=_elapsed, outcome="empty",
                              resp_model=self.model_name)
            _LOG.warning("流式空响应 重试 %d/%d 退避%.0fs", attempt + 1, self.max_retries,
                         self._backoff(attempt))
            if cancel_event.wait(self._backoff(attempt)):
                raise LLMCancelled("")
        raise RuntimeError(f"连续 {self.max_retries} 次流式调用返回空。最后 usage={last_usage}")

    def _chat_inner(self, messages, **overrides) -> LLMResponse:
        """单模型调用 + 重试（空响应 / max_tokens 截断）。被 chat() 的回退循环包裹。
        cancel_event 非 None（立刻响应模式）时改走可取消流式路径——boundary 模式
        完全走下面的原逻辑，零行为变化。"""
        _cancel = _CANCEL_CTX.get()
        if _cancel is not None:
            return self._chat_inner_cancellable(messages, _cancel, **overrides)
        self._ensure_config()
        last_info = None
        # 本轮可动态上调的 max_tokens（截断时加倍重试）；overrides 显式传的优先于 profile 默认
        cur_max_tokens = overrides.get("max_tokens", self.max_tokens)
        choices = []
        usage = None
        for attempt in range(self.max_retries):
            _t0 = time.time()
            _LOG.debug("尝试 %d/%d model=%s", attempt + 1, self.max_retries, self.model_name)
            kw = dict(overrides)
            if cur_max_tokens is not None:
                kw["max_tokens"] = cur_max_tokens
            try:
                resp = self._client.chat.completions.create(
                    **self._build_kwargs(messages, stream=False, **kw)
                )
            except Exception as _e:
                self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                  finish_reason=None, usage=None, elapsed=time.time() - _t0,
                                  outcome="error", error=f"{type(_e).__name__}: {str(_e)[:200]}")
                raise
            _elapsed = time.time() - _t0
            choices = resp.choices or []
            usage = resp.usage.model_dump() if resp.usage else None
            if choices:
                fr = choices[0].finish_reason
                if fr == "length":
                    # 被 max_tokens 截断（典型：长 reasoning 吃光预算 → content 空/半截）→ 加大上限重试
                    self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                      finish_reason="length", usage=usage, elapsed=_elapsed, outcome="truncated",
                                      resp_model=getattr(resp, "model", None))
                    bumped = _bump_max_tokens(cur_max_tokens)
                    _LOG.warning("⚠️ 响应被 max_tokens 截断(finish_reason=length, %s→%s) 重试 %d/%d model=%s",
                                 cur_max_tokens, bumped, attempt + 1, self.max_retries, self.model_name)
                    cur_max_tokens = bumped
                    last_info = (usage, "truncated finish_reason=length")
                    time.sleep(self._backoff(attempt))
                    continue
                _toks = usage.get("total_tokens") if usage else None
                # 成功请求也进日志面板（用户显式要求）：格式对齐 /stats tooltip——端点·场景·轮步·命中率·耗时
                try:
                    from llm_call_log import normalize_usage
                    _nu = normalize_usage(usage) if usage else None
                    _ptd = (_nu or {}).get("prompt_tokens_details") or {}
                    _cached = _ptd.get("cached_tokens") or 0
                    _pt = (_nu or {}).get("prompt_tokens") or 0
                    _scene = _SCENE_CTX.get() or "llm.chat"
                    _ts = _TURNSTEP_CTX.get()
                    _name = getattr(resp, "model", None) or self.model_name
                    _fk = lambda n: f"{n/1e6:.1f}M" if n >= 1e6 else f"{n/1e3:.1f}K"
                    _LOG.info("✅ %s · %s%s · 命中 %.0f%% (%s/%s) · %.1fs",
                              _name, _scene,
                              f" · t{_ts[0]}·s{_ts[1]}" if _ts else "",
                              100 * _cached / _pt if _pt else 0.0,
                              _fk(_cached), _fk(_pt), _elapsed)
                except Exception:
                    pass
                _LOG.debug("成功 model=%s tokens=%s 耗时%.1fs%s", self.model_name,
                           _toks, _elapsed, f" (重试{attempt}次)" if attempt else "")
                msg = choices[0].message.model_dump()
                self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                                  finish_reason=fr, usage=usage, elapsed=_elapsed, outcome="success",
                                  content=msg.get("content") or "", reasoning=msg.get("reasoning_content") or "",
                                  tool_calls=len(_parse_tool_calls(msg)),
                                  resp_model=getattr(resp, "model", None))
                return _postprocess_response(LLMResponse(
                    content=msg.get("content") or "",
                    reasoning=msg.get("reasoning_content") or "",
                    tool_calls=_parse_tool_calls(msg),
                    usage=usage,
                    finish_reason=fr,
                    raw_message=msg,
                ))
            last_info = (usage, str(resp.model_dump())[:300])
            self._record_call(messages=messages, attempt=attempt + 1, max_tokens=cur_max_tokens,
                              finish_reason=None, usage=usage, elapsed=_elapsed, outcome="empty",
                              resp_model=getattr(resp, "model", None))
            _LOG.warning("空响应(疑似限流) 重试 %d/%d 退避%.0fs 耗时%.1fs usage=%s",
                         attempt + 1, self.max_retries, self._backoff(attempt), _elapsed, usage)
            time.sleep(self._backoff(attempt))

        # 重试耗尽：若是 max_tokens 截断（仍有 choices），返回截断结果（保留 partial 内容）而非抛错；
        # 若是空响应，则抛错交给 chat() 走模型回退。
        if choices and choices[0].finish_reason == "length":
            _LOG.warning("⚠️ 加大 max_tokens 后仍截断，返回截断结果(输出可能不完整) model=%s max_tokens=%s",
                         self.model_name, cur_max_tokens)
            msg = choices[0].message.model_dump()
            return _postprocess_response(LLMResponse(
                content=msg.get("content") or "",
                reasoning=msg.get("reasoning_content") or "",
                tool_calls=_parse_tool_calls(msg),
                usage=usage,
                finish_reason="length",
                raw_message=msg,
            ))
        _LOG.error("连续 %d 次空响应，放弃 model=%s", self.max_retries, self.model_name)
        raise RuntimeError(
            f"连续 {self.max_retries} 次得到空 choices（疑似限流/服务波动）。"
            f" 最后 usage={last_info[0]} raw={last_info[1]}"
        )

    def chat_stream(
        self,
        messages,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_content: Optional[Callable[[str], None]] = None,
        **overrides,
    ) -> LLMResponse:
        """流式调用。逐块回调思考/正文，最后返回完整 LLMResponse。

        整条流一个 token 都没产出时退避重试。
        """
        self._maybe_reset_to_head()
        last_usage = None
        for attempt in range(self.max_retries):
            _t0 = time.time()
            _LOG.debug("流式尝试 %d/%d model=%s", attempt + 1, self.max_retries, self.model_name)
            stream = self._client.chat.completions.create(
                **self._build_kwargs(messages, stream=True, **overrides)
            )
            content_parts, reasoning_parts, tool_call_fragments = [], [], {}
            usage = None
            finish_reason = None
            for chunk in stream:
                if chunk.usage:
                    usage = chunk.usage.model_dump()
                if not chunk.choices:
                    continue
                ch0 = chunk.choices[0]
                if ch0.finish_reason:
                    finish_reason = ch0.finish_reason
                delta = ch0.delta.model_dump()
                if delta.get("reasoning_content"):
                    reasoning_parts.append(delta["reasoning_content"])
                    if on_reasoning:
                        on_reasoning(delta["reasoning_content"])
                if delta.get("content"):
                    content_parts.append(delta["content"])
                    if on_content:
                        on_content(delta["content"])
                # 工具调用的 arguments 是分块到达的，按 index 累积
                for tc in (delta.get("tool_calls") or []):
                    idx = tc.get("index", 0)
                    frag = tool_call_fragments.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        frag["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        frag["name"] += fn["name"]
                    if fn.get("arguments"):
                        frag["arguments"] += fn["arguments"]
            if content_parts or reasoning_parts or tool_call_fragments:
                tool_calls = []
                for idx in sorted(tool_call_fragments):
                    f = tool_call_fragments[idx]
                    try:
                        args = json.loads(f["arguments"]) if f["arguments"] else {}
                    except json.JSONDecodeError:
                        args = {"_raw_arguments": f["arguments"]}
                    tool_calls.append({"id": f["id"], "name": f["name"], "arguments": args})
                _toks = usage.get("total_tokens") if usage else None
                _LOG.debug("流式成功 model=%s tokens=%s 耗时%.1fs%s", self.model_name,
                           _toks, time.time() - _t0, f" (重试{attempt}次)" if attempt else "")   # debug：高频成功日志不进面板（llm_calls.jsonl 有更全记录）
                if finish_reason == "length":
                    _LOG.warning("⚠️ 流式响应被 max_tokens 截断(finish_reason=length) model=%s —— 输出可能不完整", self.model_name)
                return _postprocess_response(LLMResponse(
                    content="".join(content_parts),
                    reasoning="".join(reasoning_parts),
                    tool_calls=tool_calls,
                    usage=usage,
                    finish_reason=finish_reason,
                ))
            last_usage = usage
            _LOG.warning("流式空 重试 %d/%d 退避%.0fs usage=%s",
                         attempt + 1, self.max_retries, self._backoff(attempt), usage)
            time.sleep(self._backoff(attempt))

        _LOG.error("连续 %d 次流式空响应，放弃 model=%s", self.max_retries, self.model_name)
        raise RuntimeError(
            f"连续 {self.max_retries} 次流式调用都返回空（疑似限流/服务波动）。"
            f" 最后 usage={last_usage}"
        )


# ========== 图片代理描述（用户提案 2026-10-27） ==========
# 视觉代看提示词·详细版（用户提案：结构化输出 + 0-1000 归一化坐标定位）。
# 坐标采用 0-1000 归一化（Qwen-VL grounding 原生训练格式，视觉卡片输出最稳）。
# agent.py read_file 代看路径复用本常量（单一来源防漂移）；改版时同步 bump img_cache.PROMPT_VER。
IMG_DESC_INSTRUCTION = (
    "请看这张图片，用中文按以下结构输出；所有坐标用 0-1000 归一化值"
    "（[x1,y1→x2,y2]，左上角→右下角，对应图片宽高的千分比位置）：\n"
    "【整体】画面类型与主要内容（一句话）。\n"
    "【文字】画面中的文字信息，逐条列出并附位置坐标。\n"
    "【元素】主要界面元素/物体（≤8 项）：名称 + [x1,y1→x2,y2]。\n"
    "【细节】值得注意的细节：颜色/状态/异常/布局关系。"
)

# 视觉代看提示词·image_feed 简洁操作版（帧是实时画面，宿主按此决定下一步操作）：
# 描述只附加在投影尾部、不进存档（用户裁定）——不限字数，可交互元素上限放宽到 10 项；
# 坐标与结构化格式保持 0-1000 归一化。改版时同步 bump img_cache.PROMPT_VER。
IMG_FEED_INSTRUCTION = (
    "这是实时画面帧。用中文按操作视角结构化输出（坐标用 0-1000 归一化值"
    " [x1,y1→x2,y2]，左上角→右下角）：\n"
    "【画面】画面类型与主要内容（一句话）。\n"
    "【可交互】可点击/操作元素（≤10 项）：名称 + [x1,y1→x2,y2]。\n"
    "【文本】画面上的关键文字，逐条附位置坐标。\n"
    "【异常】错误弹窗/遮挡/加载中（无则省略此段）。"
)
# 视觉代看提示词·JSON 结构化版（用户提案 2026-11-06）：read_file 与 image_feed 共用。
# 要求只输出一个 JSON 对象（Qwen-VL 系输出 JSON 比自由文本稳；解析容错见 _parse_img_json），
# 坐标沿用 0-1000 归一化。解析失败由 describe_image_structured 回退文本版提示词（用户裁定）。
# 改版时同步 bump img_cache.PROMPT_VER。
IMG_DESC_JSON_INSTRUCTION = (
    "请看这张图片。只输出一个 JSON 对象，不要输出 markdown 代码围栏，也不要输出 JSON "
    "以外的任何文字。JSON 结构：\n"
    '{"summary": "画面类型与主要内容（一句话）", '
    '"texts": [{"t": "画面上的文字", "bbox": [x1,y1,x2,y2]}], '
    '"elements": [{"name": "界面元素/物体名称", "bbox": [x1,y1,x2,y2], "desc": "一句描述"}], '
    '"details": "值得注意的细节：颜色/状态/异常/布局关系（一句话）"}\n'
    "所有 bbox 用 0-1000 归一化坐标 [x1,y1,x2,y2]（左上→右下；x 对应宽度千分比、"
    "y 对应高度千分比）；texts ≤8 条、elements ≤10 项，均按重要性排序。"
)


def _parse_img_json(txt: str):
    """解析视觉代看的 JSON 输出，返回 dict；不像样返回 None（调用方回退文本姿势）。
    容错：剥 ```json 围栏 → json.loads 全文 → 失败再从首个 '{' 到末个 '}' 重试（前后杂文本）。
    合法判据（余者 None）：dict 且 elements 为合法列表（每项 name 非空字符串 + bbox 4 个数字）
    或 summary 为非空字符串；elements 想给但给坏了直接判不合法（不拿 summary 兜底）。"""
    if not isinstance(txt, str):
        return None
    t = txt.strip()
    if not t:
        return None
    if t.startswith("```"):
        t = re.sub(r"^```[^\n]*\n?", "", t, count=1)      # 开头围栏（```json / ```）
        t = re.sub(r"\n?```\s*$", "", t, count=1)          # 结尾围栏
        t = t.strip()
    cands = [t]
    _a, _b = t.find("{"), t.rfind("}")
    if _a >= 0 and _b > _a:
        cands.append(t[_a:_b + 1])
    obj = None
    for cand in cands:
        if not cand:
            continue
        try:
            o = json.loads(cand)
        except Exception:
            continue
        if isinstance(o, dict):
            obj = o
            break
    if obj is None:
        return None

    def _bbox_ok(v):
        return (isinstance(v, (list, tuple)) and len(v) == 4
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v))

    els = obj.get("elements")
    if isinstance(els, list) and els:
        ok = all(isinstance(e, dict) and isinstance(e.get("name"), str)
                 and e["name"].strip() and _bbox_ok(e.get("bbox")) for e in els)
        return obj if ok else None
    _sm = obj.get("summary")
    return obj if isinstance(_sm, str) and _sm.strip() else None


def _render_img_json(data: dict, frame_size=None, orig_size=None) -> str:
    """把 _parse_img_json 的结果渲染成注入文本（与 IMG_DESC_INSTRUCTION 输出同风格，
    坐标给「归一化 + 像素」两套）。像素基准：orig_size（原尺寸）优先、缺则 frame_size；
    两者都缺 → 省像素段与基准行，只留归一化坐标。返回多行文本（不含前后包裹说明）。"""
    W, H, _is_orig = None, None, False
    try:
        if orig_size:
            W, H, _is_orig = int(orig_size[0]), int(orig_size[1]), True
        elif frame_size:
            W, H = int(frame_size[0]), int(frame_size[1])
    except Exception:
        W = H = None

    def _nv(v):
        try:
            return int(round(max(0.0, min(1000.0, float(v)))))
        except Exception:
            return 0

    def _px(v, total):
        try:
            return int(round(max(0.0, min(1000.0, float(v))) * total / 1000.0))
        except Exception:
            return 0

    def _bbox_str(bb, mode="both"):
        """mode: both（归一化+像素）/ norm（只归一化）/ px（只像素，无基准时退归一化）"""
        if not (isinstance(bb, (list, tuple)) and len(bb) == 4):
            return ""
        s = ""
        if mode in ("both", "norm"):
            a, b, c, d = (_nv(x) for x in bb)
            s = f"归一化[{a},{b}→{c},{d}]"
        if mode in ("both", "px") and W and H:
            _p = (f"像素[{_px(bb[0], W)},{_px(bb[1], H)}→"
                  f"{_px(bb[2], W)},{_px(bb[3], H)}]")
            s = (s + " " + _p) if s else _p
        elif mode == "px":
            a, b, c, d = (_nv(x) for x in bb)
            s = f"归一化[{a},{b}→{c},{d}]"
        return s

    parts = []
    if W and H:
        _tag = "（原尺寸）" if _is_orig else " "
        parts.append(f"[坐标基准：{W}x{H}px{_tag}| 归一化=0-1000]")
    _sum = data.get("summary")
    if isinstance(_sum, str) and _sum.strip():
        parts.append(f"【整体】{_sum.strip()}")
    for e in (data.get("elements") or []):
        if not isinstance(e, dict):
            continue
        _ln = f"【元素】{str(e.get('name') or '').strip()}"
        _bs = _bbox_str(e.get("bbox"))
        if _bs:
            _ln += f" {_bs}"
        _d = e.get("desc")
        if isinstance(_d, str) and _d.strip():
            _ln += f"：{_d.strip()}"
        parts.append(_ln)
    for t in (data.get("texts") or []):
        if isinstance(t, str):
            parts.append(f"【文字】{t.strip()}")
            continue
        if not isinstance(t, dict):
            continue
        _tx = str(t.get("t") or "").strip()
        if not _tx:
            continue
        _bs = _bbox_str(t.get("bbox"), mode="px" if (W and H) else "norm")
        parts.append(f"【文字】{_tx}{(' ' + _bs) if _bs else ''}")
    _det = data.get("details")
    if isinstance(_det, str) and _det.strip():
        parts.append(f"【细节】{_det.strip()}")
    return "\n".join(parts)


def describe_image_with_vision(data_url: str, instruction: str = "",
                               tries: int = 3, timeout: float = 60.0):
    """非视觉模型的图片代理描述（p_ea32ad4f 场景化）：候选卡片优先走 agent-vision 场景链
    （resolve_scenario 过滤无效卡片；用户可编排视觉卡片顺序；链中**非视觉卡片自动忽略**
    ——2026-11-14 default 唯一兜底后未配置 agent-vision 会拿到 default 链，代看必须
    视觉卡片，链仅作排序偏好）；场景链无可用视觉卡片（含未配置/出厂空链）→
    原兜底：从 config.MODELS 按序取 vision=True 的卡片。最多 tries 个逐个尝试看图，
    首个成功返回 (卡片名, 描述文本)；全失败/无可用卡片返回 None。
    独立临时 LLMClient（fallback_chain=[] 显式空链——失败即抛，不滚全局链不碰调用方冷却；
    scene=img_proxy 记流水供 /stats 观测）。用途：
    ① 非视觉模型 read_file 图片 → _materialize_tool_result 委托代看，描述随结果返回；
    ② image_feed 非视觉宿主 → 帧描述文本替代 base64 注入（session._imgfeed_proxy_text）。"""
    chain = config.resolve_scenario("agent-vision")
    vis = [c for c in chain
           if isinstance((config.MODELS or {}).get(c), dict) and config.MODELS[c].get("vision")]
    cands = vis[:max(1, tries)] if vis else [
        n for n, p in (config.MODELS or {}).items()
        if isinstance(p, dict) and p.get("vision")][:max(1, tries)]
    if not cands:
        return None
    prompt = instruction or IMG_DESC_INSTRUCTION
    for n in cands:
        try:
            prof = config.get_profile(n)
            prof["vision"] = True
            c = LLMClient(prof, fallback_chain=[], enable_thinking=False)
            msgs = [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}}]}]
            r = c.chat(msgs, scene="img_proxy", timeout=timeout)
            txt = (getattr(r, "content", "") or "").strip()
            if txt:
                return n, txt
        except Exception as e:
            _LOG.warning("视觉代理 %s 描述失败：%s", n, str(e)[:120])
    return None


def describe_image_structured(data_url: str, frame_size=None, orig_size=None,
                              tries: int = 3, timeout: float = 60.0):
    """非视觉模型图片代看·JSON 结构化优先（用户提案 2026-11-06）：
    ① 先按 IMG_DESC_JSON_INSTRUCTION 让视觉卡片输出 JSON；
    ② 解析成功 → _render_img_json 渲染成带「坐标基准」说明的注入文本（归一化+像素两套坐标，
       像素基准 orig_size 优先、缺则 frame_size）；
    ③ 解析失败 / 无可用视觉卡片 → 回退 describe_image_with_vision 默认文本姿势原样返回
       （用户裁定：坏 JSON 退回现有文本处理，不做二次 JSON 重试）。
    返回 (卡片名, 文本) 或 None，语义与 describe_image_with_vision 一致；消费端
    （agent._materialize_tool_result / session._imgfeed_proxy_text）缓存的是渲染后文本。"""
    r = describe_image_with_vision(data_url, instruction=IMG_DESC_JSON_INSTRUCTION,
                                   tries=tries, timeout=timeout)
    if r:
        name, txt = r
        data = _parse_img_json(txt)
        if data is not None:
            return name, _render_img_json(data, frame_size=frame_size, orig_size=orig_size)
    return describe_image_with_vision(data_url, tries=tries, timeout=timeout)
