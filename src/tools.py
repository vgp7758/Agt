"""tools.py —— 把普通 Python 函数变成模型可调用的"工具"。

核心：
  Tool     : 包装一个函数，从【类型注解 + docstring】自动生成 OpenAI function schema。
             写一个函数即得到一个工具，扩展到 Step 6（搜索/文件/代码执行）零成本。
  Toolbox  : 工具注册器，统一产出 API 需要的 tools 列表，并按名字派发执行。

设计原则（呼应前面的教训）：
  - 工具执行出错时不抛异常炸掉流程，而是把错误【如实以文本回传】给模型，让它有机会修正。
"""
from __future__ import annotations

import inspect
import json
from typing import Any as _TypingAny, Callable, get_args, get_origin, get_type_hints
from typing import Union as _typing_Union

from tool_briefs import TOOL_BRIEFS

# Python 类型 → JSON Schema 类型（str/int/float/bool/list/dict；Any 特判在 _type_to_schema）
_PY_TO_JSON_SCHEMA = {str: "string", int: "integer", float: "number", bool: "boolean",
                      list: "array", dict: "object"}


def _type_to_schema(ptype):
    """Python 类型 → JSON Schema 片段。支持 str/int/float/bool/list/dict。
    typing.Any → {}（空 schema = 任意类型）：工具参数/返回类型不确定时的标记，
    编辑器据此不锁死类型（用户可把它改成 object 逐字段连线组装）。
    Optional[X] → X 的 schema（0.28.1 修复：read_file 的 start_line 等参数用 Optional[int]
    注解时，PyPI 包在 Python 3.10 启动即炸 "类型 typing.Optional[int] 暂不支持"——
    editable 的开发机进程未重启所以没暴露）。"""
    if ptype is _TypingAny:
        return {}
    if ptype in _PY_TO_JSON_SCHEMA:
        return {"type": _PY_TO_JSON_SCHEMA[ptype]}
    if get_origin(ptype) is _typing_Union:
        args = [a for a in get_args(ptype) if a is not type(None)]
        if len(args) == 1:
            return _type_to_schema(args[0])   # Optional[X] → 退化为 X
    if get_origin(ptype) is list or ptype is list:
        return {"type": "array", "items": {}}
    if get_origin(ptype) is dict or ptype is dict:
        return {"type": "object"}
    return None


def _brief_from_desc(desc: str, limit: int = 44) -> str:
    """description 首句 → brief 兜底：截到第一个句末标点（。；.;）或换行，再限长。
    用于没写 brief 的工具（MCP 工具/未来新增工具）——工具箱里至少有句人话可显示。"""
    s = (desc or "").strip()
    for i, ch in enumerate(s):
        if ch in "。；;：:．.\n":
            s = s[:i]
            break
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s


class Tool:
    def __init__(self, func: Callable, outputs: list = None, hidden: bool = False,
                 param_descriptions: dict = None, param_schemas: dict = None,
                 brief: str = None):
        self.func = func
        self.name = func.__name__
        self.hidden = hidden   # True=注册在工具箱（plugin/编辑器可用）但不投影给 LLM（schemas 跳过）
        self.user_outputs = outputs   # 显式输出 schema（优先于返回注解推断；供 plugin 节点 outputs / 编辑器补全）
        # 各参数的描述（注入 schema 的 properties[name].description）；不传则仅靠参数名+首行描述。
        # 用于 version/行号语义等光靠名字说不清的参数。现有工具不传→schema 完全不变。
        self.param_descriptions = param_descriptions or {}
        # 显式参数 schema（完整 JSON Schema 片段，优先于类型注解自动推断）。
        # 用于复杂嵌套结构（如 ask_user 的 questions: 数组套对象），类型注解表达不了的。
        self.param_schemas = param_schemas or {}
        # docstring 第一行作为工具描述（模型靠它判断"该不该调这个工具"）
        first_line = (func.__doc__ or "").strip().split("\n", 1)[0].strip()
        if not first_line:
            raise ValueError(f"工具 {self.name} 必须有 docstring 作为描述")
        self.description = first_line
        # 用户视角一句话简介（WebUI 工具箱卡片/编辑器选工具时给人看的"选它干什么"）。
        # 优先级：显式传参 > tool_briefs.py 集中字典 > description 首句截断兜底。
        self.brief = brief or TOOL_BRIEFS.get(self.name) or _brief_from_desc(first_line)

        self._hints = get_type_hints(func)
        self._sig = inspect.signature(func)
        self.schema = self._build_schema()

    def _build_schema(self) -> dict:
        """生成 OpenAI function-calling 的 schema。支持 str/int/float/bool/list/dict。"""
        properties, required = {}, []
        for pname, param in self._sig.parameters.items():
            ptype = self._hints.get(pname, str)
            # 显式 schema 优先于类型注解自动推断（用于复杂嵌套结构）
            if pname in self.param_schemas:
                sch = self.param_schemas[pname]
            else:
                sch = _type_to_schema(ptype)
                if sch is None:
                    raise TypeError(f"工具 {self.name} 参数 {pname} 类型 {ptype} 暂不支持")
            if pname in self.param_descriptions:
                sch = {**sch, "description": self.param_descriptions[pname]}
            properties[pname] = sch
            # 有默认值的参数不算必填
            if param.default is inspect.Parameter.empty:
                required.append(pname)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }

    def run(self, **kwargs) -> str:
        """执行工具，返回字符串结果。出错也返回错误文本，不抛异常。
        list/dict 结果用 JSON 序列化（而非 str() 的单引号 repr），便于工作流节点解析回结构化对象。"""
        try:
            result = self.func(**kwargs)
        except Exception as e:
            result = f"[工具执行出错] {type(e).__name__}: {e}"
        if isinstance(result, (dict, list)):
            return json.dumps(result, ensure_ascii=False, default=str)
        return str(result)

    def __repr__(self):
        return f"Tool({self.name})"


class Toolbox:
    def __init__(self, *tools: Tool, hidden: bool = False):
        self._tools: dict[str, Tool] = {}
        for t in tools:
            self.register(t)
        if hidden:   # 整箱标 hidden（如 LIGHT_TOOLS：注册可用但不投影给 LLM）
            for t in tools:
                t.hidden = True

    def register(self, tool: Tool) -> "Toolbox":
        if tool.name in self._tools:
            raise ValueError(f"工具 {tool.name} 已注册")
        self._tools[tool.name] = tool
        return self

    def register_or_replace(self, tool: Tool) -> "Toolbox":
        """注册工具，同名则覆盖（用于工作流每轮刷新：删了再加等价，但更省事）。"""
        self._tools[tool.name] = tool
        return self

    def drop(self, prefix: str) -> int:
        """删除所有名字以 prefix 开头的工具，返回删除数（工作流刷新前清掉旧的 wf_*）。"""
        gone = [k for k in self._tools if k.startswith(prefix)]
        for k in gone:
            del self._tools[k]
        return len(gone)

    def unregister(self, name: str) -> bool:
        """按名字删一个工具，返回是否删除（用于每轮清理上次注册的用户工具）。"""
        if name in self._tools:
            del self._tools[name]
            return True
        return False

    def schemas(self, include_hidden: bool = False) -> list[dict]:
        """产出传给 API 的 tools 列表（默认跳过 hidden：它们注册在箱但不投影给 LLM）。
        include_hidden=True 连 hidden 一起返回——get_tool_schemas 用：工作流 ReAct 要拿
        LIGHT_TOOLS（算术工具/三件套）的 schema，它们对主 LLM 是 hidden 的。"""
        return [t.schema for t in self._tools.values()
                if include_hidden or not getattr(t, "hidden", False)]

    def call(self, name: str, arguments: dict) -> str:
        """按名字派发执行。未知工具也返回文本提示，不抛异常。"""
        tool = self._tools.get(name)
        if tool is None:
            return f"[未知工具] 模型想调用 '{name}'，但工具箱里没有"
        # 最后一道防线：arguments 非 mapping（provider 回 null / 上游漏兜底）→ 空 dict，
        # 绝不把 **None 抛成 TypeError 炸掉整轮（违反本类「出错不抛异常」契约）。
        if not isinstance(arguments, dict):
            arguments = {}
        return tool.run(**arguments)

    def __iter__(self):  # 方便遍历：for t in toolbox
        return iter(self._tools.values())

    def __contains__(self, name):
        return name in self._tools

    def __repr__(self):
        return f"Toolbox({list(self._tools)})"


# === 玩具工具（演示机制用；真实强力工具在 Step 6） ===
def add(a: float, b: float) -> float:
    """两个数相加，返回它们的和。"""
    return a + b


def subtract(a: float, b: float) -> float:
    """用 a 减去 b，返回差值。"""
    return a - b


def multiply(a: float, b: float) -> float:
    """两个数相乘，返回乘积。"""
    return a * b


def divide(a: float, b: float) -> float:
    """用 a 除以 b，返回商。除数为 0 会报错。"""
    return a / b


# 开箱即用的默认工具箱
DEFAULT_TOOLS = Toolbox(Tool(add), Tool(subtract), Tool(multiply), Tool(divide))
