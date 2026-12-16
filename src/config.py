"""集中管理配置。模型来源优先级：
  1. ~/.agt/models.json（WebUI 可编辑的用户配置）
  2. models.py（项目根，向后兼容，含 token，已 gitignore）
.env 只保留 AgenTank 等非模型配置。
"""
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# 读与 config.py 同目录（项目根）的 .env，与启动 cwd 解耦——从任意目录启动都能拿到配置。
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

# models.py 在项目根(含 token, gitignored)，确保根目录在 sys.path
_root = Path(__file__).resolve().parent.parent
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

# === 用户配置目录（解析唯一真源在 paths.py：AGT_HOME env > 桌面 %APPDATA%\Agt > ~/.agt；
# 迁移逻辑也移至 paths.AGT_DIR，避免 session→config 循环 import）===
from paths import AGT_DIR as _AGT_DIR

def config_file(name: str) -> Path:
    """配置文件解析（用户裁定 2026-08-31·多实例组网前置）：
    <cwd>/.agent/<name> 优先（repo 级覆盖——每实例独立配置的基础：多 repo 角色实例
    各持自己的 main.yml/models.json/settings.json/mcp.json，认知与配置双隔离），
    缺省 ~/.agt/<name>（全局）。文件级覆盖（非字段合并）——本地存在即整份生效；
    写侧跟随读到的那份（本地被读→保存写本地，全局被读→写全局）。
    cwd 在 import 时锚定（进程启动目录=workspace，与 mcp_client 的 WORKSPACE 语义一致）。"""
    _local = Path.cwd() / ".agent" / name
    return _local if _local.exists() else _AGT_DIR / name


_AGT_MODELS = config_file("models.json")    # repo 级覆盖：<cwd>/.agent/models.json 优先


def config_file_scoped(name: str, scope: str = "auto") -> Path:
    """scope 解析（用户裁定 2026-08-31·UI 全局/本地选择）：auto=config_file（本地优先，现状）/
    local=强制 <cwd>/.agent/ / global=强制 ~/.agt/。UI 显式查看/编辑某一份时用。"""
    if scope == "local":
        return Path.cwd() / ".agent" / name
    if scope == "global":
        return _AGT_DIR / name
    return config_file(name)


def active_scope(name: str) -> str:
    """当前读侧生效的 scope：本地文件存在='local'（覆盖生效中），否则 'global'。"""
    return "local" if (Path.cwd() / ".agent" / name).exists() else "global"


def read_models_scoped(scope: str = "auto") -> dict:
    """读指定 scope 的 models.json 原始内容（UI 编辑视图；不动内存 MODELS）。"""
    p = config_file_scoped("models.json", scope)
    out: dict = {"models": {}, "default": "", "exists": False, "path": str(p)}
    if not p.exists():
        return out
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        out.update(models=data.get("models", {}) or {}, default=data.get("default", ""), exists=True)
    except Exception as e:
        out["error"] = str(e)
    return out


def save_models_scoped(models: dict, default: str = "", scope: str = "auto") -> dict:
    """写指定 scope 的 models.json。写生效份（scope==active 或 auto）时 reload_models()
    当前进程立即生效；写非生效份只落盘（如编辑全局但本地覆盖生效中——存档备用）。"""
    p = config_file_scoped("models.json", scope)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {"models": models, "default": default or (list(models.keys())[0] if models else "")}
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    hit = (scope == "auto") or (scope == active_scope("models.json"))
    if hit:
        reload_models()
    return {"ok": True, "path": str(p), "reloaded": hit}


def read_settings_scoped(scope: str = "auto") -> dict:
    """读指定 scope 的 settings.json 原始值（UI 编辑视图；运行时值走 commands.read_config）。"""
    p = config_file_scoped("settings.json", scope)
    out: dict = {"values": {}, "exists": False, "path": str(p)}
    if not p.exists():
        return out
    try:
        out.update(values=json.loads(p.read_text(encoding="utf-8")) or {}, exists=True)
    except Exception as e:
        out["error"] = str(e)
    return out


def save_settings_scoped(values: dict, scope: str = "auto") -> dict:
    """写指定 scope 的 settings.json（合并该份已有值后覆盖 values 非空键——表单部分保存语义）。"""
    p = config_file_scoped("settings.json", scope)
    p.parent.mkdir(parents=True, exist_ok=True)
    base: dict = {}
    if p.exists():
        try:
            base = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            base = {}
    base.update({k: v for k, v in values.items() if v is not None})
    p.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "path": str(p)}


def _load_models() -> tuple[dict, str]:
    """加载模型字典：优先 ~/.agt/models.json，其次 models.py。返回 (MODELS, DEFAULT_MODEL)。"""
    # 1) ~/.agt/models.json
    if _AGT_MODELS.exists():
        try:
            data = json.loads(_AGT_MODELS.read_text(encoding="utf-8"))
            models = data.get("models", {})
            default = data.get("default", list(models.keys())[0] if models else "glm")
            if models:
                return models, default
        except Exception:
            pass
    # 2) models.py 兜底
    try:
        from models import MODELS, DEFAULT_MODEL
        return MODELS, DEFAULT_MODEL
    except ImportError:
        pass
    # 3) 如果都没有——返回空，运行时 WebUI 可添加
    return {}, ""


def save_user_models(models: dict, default_model: str = ""):
    """保存模型配置到 ~/.agt/models.json（WebUI 用）。写盘后自动 reload_models()——当前进程内存立即生效。"""
    _AGT_DIR.mkdir(parents=True, exist_ok=True)
    data = {"models": models, "default": default_model or (list(models.keys())[0] if models else "")}
    _AGT_MODELS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    reload_models()


def reload_models():
    """重读 ~/.agt/models.json → 刷新模块级 MODELS/DEFAULT_MODEL 及兼容别名。
    WebUI 保存模型配置后自动调用；/reload models 手动触发（改 models.py 后也用它）。
    注意：LLMClient 实例的 profile 是创建时固化的——reload 后需重建实例才用新配置
    （主 Agent 的 self.llm 由调用方按需 switch_model；utility_client 由 /config utility_model 清缓存）。"""
    global MODELS, DEFAULT_MODEL, _NO_MODELS, _active
    MODELS, DEFAULT_MODEL = _load_models()
    _NO_MODELS = not MODELS
    _active = get_profile(DEFAULT_MODEL) if not _NO_MODELS else {}
    # 兼容别名同步刷新
    global MODELSCOPE_BASE_URL, LLM_BASE_URL, MODELSCOPE_API_KEY, LLM_API_KEY
    global MODEL_NAME, LLM_MODEL, LLM_THINKING_SUPPORTED
    MODELSCOPE_BASE_URL = LLM_BASE_URL = _active.get("base_url", "")
    MODELSCOPE_API_KEY = LLM_API_KEY = (_active.get("api_tokens") or [""])[0]
    MODEL_NAME = LLM_MODEL = _active.get("model", "")
    LLM_THINKING_SUPPORTED = _active.get("thinking", False)
    # 记录本次加载的 mtime——get_profile 的惰性检查据此判断磁盘是否又变了
    global _MODELS_MTIME
    _MODELS_MTIME = _AGT_MODELS.stat().st_mtime if _AGT_MODELS.exists() else 0.0
    # 进程级活体客户端就地刷新（用户裁定 2026-12-16）：LLMClient 曾在构造时固化 profile
    # 副本——设置页保存 / /reload models / 磁盘变更惰性检测后，已构造的客户端（主 self.llm、
    # scenario 缓存、在跑的 sub-agent）看不到新 base_url/api_key。活体表弱引用不泄漏；
    # 单客户端刷新异常自保（refresh_live_clients 内逐个 try）。必须在 _MODELS_MTIME 更新后
    # （否则刷新里的 get_profile 触发 _maybe_reload_models 递归——重入保护也兜着）。
    try:
        import llm_client as _lc
        _lc.refresh_live_clients()
    except Exception:
        pass


# === 加载模型 ===
# 允许空启动：首次安装时用户尚无任何模型配置，此时不报错——让 WebUI 能起来，
# 由用户在设置页添加第一个模型。真正发 LLM 请求时若仍无模型，LLMClient 会给友好提示。
MODELS, DEFAULT_MODEL = _load_models()
_NO_MODELS = not MODELS
_MODELS_MTIME = _AGT_MODELS.stat().st_mtime if _AGT_MODELS.exists() else 0.0
_MODELS_RELOADING = False   # 重入保护（reload 内部调 get_profile 时不重入检查）


def _maybe_reload_models():
    """models.json 磁盘变化时惰性重读（get_profile 入口检查，stat 一次开销可忽略）。
    消除"MODELS 快照比 models.json 旧"这一类故障——手改配置加条目后无需 /reload models，
    运行中进程下次取 profile 自动可见（recap_gen 模型路由三轮排查的根因修复）。"""
    global _MODELS_MTIME, _MODELS_RELOADING
    if _MODELS_RELOADING:
        return   # reload 内部（_active = get_profile(...)）重入——直接跳过，防递归
    try:
        m = _AGT_MODELS.stat().st_mtime
    except OSError:
        return
    if m != _MODELS_MTIME:
        _MODELS_RELOADING = True
        try:
            reload_models()   # 尾部会刷新 _MODELS_MTIME
        finally:
            _MODELS_RELOADING = False
if _NO_MODELS:
    print("⚠️ 尚未配置任何模型。请运行 agt-web，在浏览器「设置」页添加第一个模型，"
          "或在 site-packages/src/ 下复制 models.example.py 为 models.py 并填入 token。")


def get_profile(name: str) -> dict:
    """按名字取模型 profile；未知名字抛 KeyError。
    api_token 统一为 list（支持多账号轮流）。"""
    _maybe_reload_models()   # 磁盘变了自动重读——新加的条目立即可见
    if name not in MODELS:
        raise KeyError(f"未知模型 '{name}'，可用：{list(MODELS)}")
    p = dict(MODELS[name])
    tok = p.get("api_token", "")
    if isinstance(tok, str):
        # 支持逗号分隔的多 token 字符串（直接编辑 models.json 时的写法）
        p["api_tokens"] = [t.strip() for t in tok.split(",") if t.strip()]
    elif isinstance(tok, list):
        p["api_tokens"] = tok
    else:
        p["api_tokens"] = [str(tok)]
    return p

# ========== 预设 provider 模板（随包播种，spec s_d4241d58） ==========
# models.preset.json：WebUI 下拉框开箱可选的预设条目。运行时只读合并（不写用户 models.json）；
# api_tokens 占位语义：'free trial'=该 provider 有免费额度（引导领取）/ 'require an key'=须申请——
# 选中占位条目时前端弹 onboarding（register_url 引导 + key 输入），落地后写用户文件生效。
_PRESET_PATH = Path(__file__).parent / "assets" / "models.preset.json"

def _load_preset() -> dict:
    try:
        return json.loads(_PRESET_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}

def _norm_bu(bu: str) -> str:
    """base_url 归一化（宽松匹配用）：小写 + 去尾斜杠。"""
    return str(bu or "").strip().lower().rstrip("/")


def _norm_mid(mid: str) -> str:
    """model id 归一化：小写 + 去 org 命名空间前缀 + 去非字母数字。
    应对同平台多写法（zai-org/GLM-5.2 / Zhipu/GLM-5.2 / ZhipuAI/GLM-5.2 本是一家）。"""
    s = str(mid or "").strip().lower()
    if "/" in s:
        s = s.split("/", 1)[1]
    return "".join(ch for ch in s if ch.isalnum())


def preset_models_view() -> dict:
    """预设条目合并视图（下拉框/onboarding 用）：{name: {provider/base_url/register_url/
    model/thinking/status/configured/config_name...}}。
    匹配规则（用户提案 2026-09-02）：用户条目按 base_url+model 与预设比对——命中的预设
    条目标 configured=true + config_name（前端 provider 组内直接可选 ✅，"已配置"组的
    重复项隐藏——选完模型贴完 key 它还在原地，只是从占位变已配置）；未命中的保持占位
    （选中弹 onboarding）。同名用户条目优先，其次 (base_url, model) 首个命中（MODELS 保序）。
    宽松兜底（2026-09-08）：精确 bm 不中再试归一化 bm（大小写/尾斜杠/org 前缀/分隔符差异）——
    ModelScope 等平台同一模型常有多写法 id，精确匹配会让用户卡片永远合不进 provider 组。
    get_profile 链路不经过这里（预设条目经 onboarding 落地进 MODELS 后才可切换）。"""
    # (base_url, model) → 用户条目名：首个命中稳定（同组合多配置不摇摆）；空字段不参与
    _by_bm = {}
    _by_bm_norm = {}
    for k, v in MODELS.items():
        bu, mo = v.get("base_url", ""), v.get("model", "")
        if bu and mo:
            _by_bm.setdefault((bu, mo), k)
            _by_bm_norm.setdefault((_norm_bu(bu), _norm_mid(mo)), k)
    out = {}
    for pname, pv in (_load_preset().get("providers") or {}).items():
        toks = pv.get("api_tokens") or []
        status = "free_trial" if any("free" in str(t).lower() for t in toks) else "require_key"
        for mname, mv in (pv.get("models") or {}).items():
            bm = (pv.get("base_url", ""), mv.get("model", ""))
            same = MODELS.get(mname)
            hit = mname if same and (same.get("base_url", ""), same.get("model", "")) == bm else ""
            if not hit:
                hit = _by_bm.get(bm, "") or _by_bm_norm.get((_norm_bu(bm[0]), _norm_mid(bm[1])), "")
            out[mname] = {"name": mname, "provider": pname, "base_url": pv.get("base_url", ""),
                          "register_url": pv.get("register_url", ""), "provider_desc": pv.get("desc", ""),
                          "provider_brief": pv.get("brief", ""), "provider_icon": pv.get("icon", ""),
                          "model": mv.get("model", ""), "thinking": mv.get("thinking", False),
                          "vision": bool(mv.get("vision", False)), "model_desc": mv.get("desc", ""),
                          "starred": bool(mv.get("starred", False)),   # 收藏标记（2026-09-05）：onboarding 级联只落 starred
                          "status": status,
                          "configured": bool(hit), "config_name": hit or ""}
    return out

def preset_entry(mname: str) -> dict:
    """按模型名取单条预设条目（onboarding 保存拼完整 profile 用）；无则 {}。"""
    return preset_models_view().get(mname) or {}


def preset_recharge_map() -> dict:
    """充值入口映射（回退链全失败时 UI 一键打开，用户提案 2026-09-08）：
    {norm(base_url): {provider, recharge_url, register_url}}。
    recharge_url=preset 显式配置的充值页；register_url 兜底（注册/控制台页）。"""
    out = {}
    for pname, pv in (_load_preset().get("providers") or {}).items():
        bu = _norm_bu(pv.get("base_url", ""))
        if bu:
            out[bu] = {"provider": pname,
                       "recharge_url": pv.get("recharge_url", ""),
                       "register_url": pv.get("register_url", "")}
    return out

# 空配置兜底：无模型时不调 get_profile（会 KeyError），给空 profile 让兼容别名有值。
_active = get_profile(DEFAULT_MODEL) if not _NO_MODELS else {}


# 向后兼容别名（step0_hello.py 等旧代码引用）—— 指向当前默认 profile；无模型时空值
MODELSCOPE_BASE_URL = LLM_BASE_URL = _active.get("base_url", "")
MODELSCOPE_API_KEY = LLM_API_KEY = (_active.get("api_tokens") or [""])[0]
MODEL_NAME = LLM_MODEL = _active.get("model", "")
LLM_THINKING_SUPPORTED = _active.get("thinking", False)

# === 运行时设置持久化 ===
_AGT_SETTINGS = config_file("settings.json")   # repo 级覆盖：<cwd>/.agent/settings.json 优先

def load_runtime_settings() -> dict:
    """加载运行时设置（config_file 解析：<cwd>/.agent/settings.json 存在则整份生效，否则全局 ~/.agt）。
    2026-11-11 修复：原实现 import 时把路径锚死在 _AGT_SETTINGS——运行中 local 份被创建后
    （如 UI 切「📦 本地」保存），active_scope 判 local 而本函数仍读写旧份，读写链分裂，
    设置页两个保存按钮因写不同文件而"互相覆盖"（用户实锤）。改为每次动态解析。"""
    p = config_file("settings.json")
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def save_runtime_settings(settings: dict):
    """写入运行时设置（与 load_runtime_settings 同一份——config_file 动态解析，2026-11-11）。"""
    p = config_file("settings.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")


def load_max_level() -> int:
    """全局最大分档级别（~/.agt/settings.json 的 max_level；默认 4，<1 视为 4）。
    分档投影里超过此级别的老档不再顺移压缩（保住前缀缓存 + 防远古信息被压没）。"""
    try:
        ml = int(load_runtime_settings().get("max_level", 4))
    except Exception:
        ml = 4
    return ml if ml >= 1 else 4


def get_utility_model() -> str:
    """统一的辅助模型（settings.json 的 utility_model；空 = 跟随主模型）。
    所有 LLM 短调用场景共用：recap 总结 / RAG 检索抽关键字精排 / reasoning 补全默认 /
    工作流 LLM 节点与意图识别节点的默认模型。建议配便宜非思考模型。
    兼容旧字段：retrieval_model / recap_model（已弃用，读取时作 fallback）。"""
    try:
        rt = load_runtime_settings()
        m = (rt.get("utility_model", "") or "").strip()
        if not m:
            m = (rt.get("retrieval_model", "") or "").strip()   # 旧字段兼容
        if not m:
            m = (rt.get("recap_model", "") or "").strip()       # 旧字段兼容
    except Exception:
        m = ""
    return m


def get_retrieval_model() -> str:
    """[兼容别名] = get_utility_model()，兜底 DEFAULT_MODEL。旧调用点用。"""
    return get_utility_model() or DEFAULT_MODEL


# ========== 调用场景（scenario）抽象层（p_ea32ad4f） ==========
# settings.json 的 scenarios 键：{场景名: {desc: 描述, chain: [模型卡片名有序数组]}}。
# 所有 LLM 调用点从「选模型」改为「选场景」：播种资产（sub-agent yml / 工作流节点 /
# 内置工具）不再硬编码本地卡片名——分发后用户没有这些卡片时链退化为空 = 跟随主模型。
# 场景名与卡片名同名冲突：scenarios 优先（resolve_scenario 是消费方判定的唯一入口）。
_FACTORY_SCENARIOS: dict = {
    "default":      {"desc": "兜底场景（未识别/未配置的场景名都回退到此；空链=跟随主模型）；可改不可删",
                     "chain": []},
    "agent-work":   {"desc": "sub-agent 干活（react 主调用链）", "chain": []},
    "agent-vision": {"desc": "视觉任务（img_proxy 代看 / 视觉 sub-agent；链中非视觉卡片自动忽略）", "chain": []},
    "short-req":    {"desc": "短调用：recap/摘要/命名/RAG/意图/工作流 LLM 默认（兼容旧 utility_model 键）",
                     "chain": []},
    "explore":      {"desc": "外置探索 explore（react 探索循环；未配置回退 default，2026-11-14 用户提案独立成场景）",
                     "chain": []},
    "completer":    {"desc": "reasoning 补全（思考模型只回 reasoning 时据其补正文；兼容旧 utility_model 键）",
                     "chain": []},
}
# 旧键兼容场景：链为空（且用户未在 settings.json 显式配置该场景）时回退
# settings.utility_model 单元素链——老用户升级零破坏（旧配置继续生效，挂到场景体系下）。
_LEGACY_UTILITY_SCENARIOS = ("short-req", "completer")
_SCENARIO_WARNED: set = set()   # (场景名, 卡片名) 一次性 warning 去重


def load_scenarios(scope: str = "auto", seed: bool = True) -> dict:
    """读场景表（settings.json 的 scenarios 键；scope 语义同 save_scenarios，2026-11-11）。
    seed=True（默认，运行时语义）：出厂场景自动补齐——用户没写的场景用出厂值补进来
    （default 保证存在；损坏条目丢弃）。
    seed=False（2026-11-14 用户裁定，设置页用途）：**只返回用户显式配置过的场景**
    ——用户视角下装完只有 default，其它内置场景需手动添加后才出现（内置场景的名字/
    描述由 factory_scenarios() 单独供给给「添加场景」弹框，不再预置进表）。
    返回 {名称: {"desc": str, "chain": [str, ...]}}。"""
    out: dict = {}
    try:
        _p = (config_file_scoped("settings.json", scope) if scope in ("local", "global")
              else config_file("settings.json"))
        saved = (json.loads(_p.read_text(encoding="utf-8")) or {}).get("scenarios") if _p.exists() else None
    except Exception:
        saved = None
    if isinstance(saved, dict):
        for k, v in saved.items():
            k = str(k).strip()
            if not k or not isinstance(v, dict):
                continue   # 损坏条目丢弃
            chain = []
            for c in (v.get("chain") or []):
                if c is None:
                    continue
                c = str(c).strip()
                if c:
                    chain.append(c)
            out[k] = {"desc": str(v.get("desc", "") or ""), "chain": chain}
    if seed:
        for k, v in _FACTORY_SCENARIOS.items():   # 出厂兜底（浅拷贝链防共享可变）
            out.setdefault(k, {"desc": v["desc"], "chain": list(v["chain"])})
    return out


def factory_scenarios() -> dict:
    """内置（出厂）场景定义——供设置页「添加场景」弹框展示可选内置场景及其描述
    （2026-11-14 用户提案：内置场景名是代码里的魔法字符串，用户删了场景再想加回来
    已不记得名字，必须做成可点击选择而非文本输入）。返回 {名称: {desc, chain}}。"""
    return {k: {"desc": v["desc"], "chain": list(v["chain"])}
            for k, v in _FACTORY_SCENARIOS.items()}


def save_scenarios(scenarios: dict, scope: str = "auto"):
    """写场景表到 settings.json 的 scenarios 键（整键覆盖；desc/chain 归一化）。
    default 出厂必有、不可删——缺失时自动补回出厂定义。
    **其余出厂场景不自动补回**（2026-11-14 用户裁定）：设置页只展示用户显式配置过的
    场景，删掉就是删掉（运行时未配置场景统一回退 default 链——resolve_scenario 同日
    裁定 default 唯一兜底；出厂表只供「添加场景」弹框展示名与描述）。
    scope（2026-11-11）：auto=生效份（config_file 动态解析）；local/global=写指定份
    （与设置页 scope 切换一致——此前恒写生效份，切 scope 保存时与运行时保存写不同文件，
    UI 上表现为两个保存按钮互相覆盖，用户实锤）。"""
    if scope in ("local", "global") and scope != "auto":
        p = config_file_scoped("settings.json", scope)
    else:
        p = config_file("settings.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    rt = {}
    if p.exists():
        try:
            rt = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            rt = {}
    out: dict = {}
    for k, v in (scenarios or {}).items():
        k = str(k).strip()
        if not k or not isinstance(v, dict):
            continue
        chain = []
        for c in (v.get("chain") or []):
            if c is None:
                continue
            c = str(c).strip()
            if c:
                chain.append(c)
        out[k] = {"desc": str(v.get("desc", "") or ""), "chain": chain}
    if "default" not in out:
        out["default"] = {"desc": _FACTORY_SCENARIOS["default"]["desc"], "chain": []}
    rt["scenarios"] = out
    p.write_text(json.dumps(rt, ensure_ascii=False, indent=2), encoding="utf-8")
    _SCENARIO_WARNED.clear()   # 场景表变了，无效卡片 warning 重新评估


def resolve_scenario(name: str) -> list:
    """场景名 → 有效回退链（单一真源；所有 LLM 调用点消费它）。
    解析规则（2026-11-14 用户裁定：default 是唯一兜底）：
      ① name 在显式场景表（settings.json scenarios 键，seed=False）命中 → 其 chain；
      ② miss（含内置场景名未配置）→ default 的 chain（显式 default；无则出厂空链=跟随主模型）；
      ③ 过滤 MODELS 中不存在的卡片（一次性 warning——分发环境常见，链退化不致命）。
    链可空 = 消费方跟随主模型/当前模型（与 utility_model 时代行为一致）。
    旧键兼容：short-req / completer 未被用户显式配置时，回退 settings.utility_model
    单元素链（老配置继续生效；只在未配置时触发，优先于 default 兜底）。
    场景名与卡片名同名冲突：scenarios 优先（本函数就是消费方判定“是不是场景名”的入口）。"""
    key = str(name or "").strip()
    explicit = load_scenarios(seed=False)   # 显式配置表（=设置页所见，用户视角的场景表）
    hit = explicit.get(key) or explicit.get("default") \
        or {"desc": _FACTORY_SCENARIOS["default"]["desc"], "chain": []}
    raw = list(hit["chain"])
    chain: list = []
    for c in raw:
        if c in MODELS:
            chain.append(c)
        elif (key, c) not in _SCENARIO_WARNED:
            _SCENARIO_WARNED.add((key, c))
            print(f"⚠️ 场景 {key}：链中的模型卡片 '{c}' 未配置（models.json 无此卡片），已跳过")
    if not chain and key in _LEGACY_UTILITY_SCENARIOS and key not in explicit:
        um = get_utility_model()
        if um and um in MODELS:
            chain = [um]
    return chain


def load_detail_base() -> int:
    """步距衰减的初始摘要字数（settings.json 的 detail_base；默认 1500）。"""
    try:
        return int(load_runtime_settings().get("detail_base", 1500))
    except Exception:
        return 1500


def load_detail_base_opt():
    """detail_base 的【显式配置检测】：settings.json 配了 detail_base 返回 int，否则 None。
    None 时消费方（Session.detail_base）按 max_effective_context_window 自动推导——
    大窗口放宽/小窗口收紧（用户提案：base 应是窗口的函数，而非恒定 1500）。"""
    try:
        v = load_runtime_settings().get("detail_base")
        return int(v) if v is not None else None
    except Exception:
        return None


def load_panic_window() -> int:
    """轮内保命阀阈值（settings.json 的 panic_context_window；0=跟随 max_effective_context_window）。
    独立于分档窗口：分档窗口常设为总窗口 ~50%（_plan_fold 折到 75%×它），保命线可设为
    总窗口 ~80%——轮内投影在 75%×win ~ panic 之间纯追加零调整（缓存最优），超 panic 才应急。"""
    try:
        return int(load_runtime_settings().get("panic_context_window", 0) or 0)
    except Exception:
        return 0


def load_panic_window_opt():
    """panic_context_window 的【显式配置检测】（2026-11-10 用户裁定 panic 跟随模型卡片）：
    settings.json 配了（>0）返回 int，否则 None。None 时消费方（Session.panic_window property）
    走卡片链：模型卡片 panic_context_window > 卡片 max_effective_context_window × 2。"""
    try:
        v = load_runtime_settings().get("panic_context_window")
        return int(v) if v else None
    except Exception:
        return None


def load_watchdog_stuck_secs() -> int:
    """工具/Agent 卡死判定阈值秒（settings.json 的 watchdog_stuck_secs；默认 1200，下限 10）。
    双消费（p_aa314b2f 看门狗）：① agent.py 工具硬超时——超时注入「判卡死」结果让宿主继续；
    ② agent_watchdog.py 巡检——_react_running 且心跳静默超此值 → py-spy dump + 拉 doctor 诊断。"""
    try:
        return max(10, int(load_runtime_settings().get("watchdog_stuck_secs", 1200)))
    except Exception:
        return 1200


def load_max_steps_default() -> int:
    """Agent react 循环最大步数的出厂默认（settings.json 的 max_steps；默认 200，下限 1）。
    消费：Agent.__init__ 未显式传 max_steps 时读它（用户裁定 2026-11-15：默认 50→200，且构造时
    从盘读——主/子 Agent、resume 重建等一切构造路径同源跟随，不再依赖启动链一次性恢复）。"""
    try:
        v = int(load_runtime_settings().get("max_steps", 200))
        return max(1, v)
    except Exception:
        return 200


def load_tool_timeout() -> int:
    """run_python/run_shell 执行超时的出厂默认秒数（settings.json 的 tool_timeout；默认 10）。
    消费：Agent.__init__ 读它作实例初始值（用户裁定 2026-11-15：超时实例级化——
    settings 存出厂默认，各 Agent 实例化时继承；运行中各自 set_tool_timeout 独立调整，互不影响）。"""
    try:
        v = int(load_runtime_settings().get("tool_timeout", 10))
        return v if 1 <= v <= 7200 else 10
    except Exception:
        return 10


def load_hook_timeout() -> int:
    """同步钩子工作流超时秒数（settings.json 的 hook_timeout；默认 300，0=不限）。
    超时的钩子结果丢弃（auto_wf_error 标记），其它已完成的照常注入——主循环不被卡住。
    async 钩子不受此限制。"""
    try:
        return max(0, int(load_runtime_settings().get("hook_timeout", 300)))
    except Exception:
        return 300


def load_hook_timeout_before_turn() -> int:
    """before_turn 检索钩子的专用超时（settings.json 的 hook_timeout_before_turn；默认 60，0=不限）。
    用户裁定 2026-09-21：before_turn 挂在主循环入口（用户发消息后最先跑），300s 等待体验太差；
    独立成 60s——超时时组内已完成的工作流照常组装注入，未完成的跳过（部分组装语义同 hook_timeout）。"""
    try:
        return max(0, int(load_runtime_settings().get("hook_timeout_before_turn", 60)))
    except Exception:
        return 60


def load_jev_config() -> dict:
    """NanoJev 意图服务配置（settings.json 的 jev_base_url / jev_api_token；用户提案 2026-09-22：
    intent_nano 节点通用化——用户可指自己的 Jev 兼容服务）。
    未配置 → 空值：节点先试本机 8766（lfm_services.json 的 nanojev 默认），再降级 LLM 生成式。"""
    try:
        s = load_runtime_settings()
        return {"base_url": str(s.get("jev_base_url") or "").strip(),
                "api_token": str(s.get("jev_api_token") or "").strip()}
    except Exception:
        return {"base_url": "", "api_token": ""}


def load_fold_deep_tools() -> bool:
    """超深档工具调用折叠（settings.json 的 fold_deep_tools；默认 False）。
    开启后：真实档位（未封顶 level）超过 max_level 的早期轮，工具调用过程整体折叠成
    一行标注（"---- 已折叠共N次工具调用 ----"）+ 保留最终回复原文与 reasoning 原文——
    不再按 max_level(187字/步) 逐调用残缺摘要（该信息密度下残缺参数/结果意义有限）。"""
    try:
        return bool(load_runtime_settings().get("fold_deep_tools", False))
    except Exception:
        return False


def load_condense_history_reasoning() -> bool:
    """历史轮 reasoning 瘦身（settings.json 的 condense_history_reasoning；默认 True）。
    开启后：历史轮（非当前轮）的 reasoning_content 只保留最后一句——历史轮成果已沉淀为
    answer 与工具调用，reasoning 膨胀快、对当前轮 CoT 价值有限（用户裁定 2026-12-06）；
    当前轮 reasoning 恒全量（CoT 价值最高）。关闭后：旧行为（档1 原样 / 档2+ 按 rcap 截断）。"""
    try:
        return bool(load_runtime_settings().get("condense_history_reasoning", True))
    except Exception:
        return True


def load_interrupt_mode() -> str:
    """用户中途插话的响应模式（settings.json 的 interrupt_mode；默认 boundary）。
    boundary = 边界响应（现状/Claude Code 做法）：等当前推理/工具结束，下一步才带插话；
    immediate = 立刻响应（WorkBuddy 做法）：插话到达即打断当前步——正在跑的
    run_python/run_shell 转后台、sleep/wait_until 立即返回、LLM 推理取消并带插话重推。
    白名单校验防脏值写进 settings.json 后把主循环带偏。"""
    try:
        v = str(load_runtime_settings().get("interrupt_mode", "boundary") or "boundary").strip().lower()
        return v if v in ("boundary", "immediate") else "boundary"
    except Exception:
        return "boundary"


def load_tiering_mode() -> str:
    """分档算法模式（settings.json 的 tiering_mode；默认空 = 现行「轮数卫生毕业 + 体积压力收敛」算法）。
    "steps" = 按步数分档的确定性阶梯（用户提案 2026-10-10）：档1≤500步（溢出划最早 ≤300 步给档2）/
    档2≤600（全档→档3）/ 档3≤1200（→档4）/ 档4≤2400（→工具折叠档）/ 工具折叠档≤4800（→fc 结构摘要）；
    resp 实测 total 顶窗 → 档2/3/4 一次性划入工具折叠档 + fc→sos。"""
    try:
        return str(load_runtime_settings().get("tiering_mode", "") or "").strip().lower()
    except Exception:
        return ""


def load_tier_char_ratio() -> float:
    """steps 分档模式的字符阈值系数（settings.json 的 tier_char_ratio；默认 0.4）。
    触发口径（用户裁定 2026-10-13）：各档【渲染字符数】> max_effective_context_window × 此系数
    → 该档触发升档（每档独立判断；从最高超阈档起级联下移一格，档1 至少留 1 轮）。"""
    try:
        return max(0.05, float(load_runtime_settings().get("tier_char_ratio", 0.4) or 0.4))
    except Exception:
        return 0.4


def load_tier_steps() -> dict:
    """steps 分档模式的阶梯参数（settings.json 的 tier_steps[5] / tier1_flush_steps）。
    caps = [档1, 档2, 档3, 档4, 工具折叠档] 步数上限；flush = 档1 溢出时单刀划走的步数预算（至少 1 轮）。
    默认值即用户提案数字；工具折叠档上限 4800 = 阶梯倍增规律的下一级（提案未指定，可配）。"""
    s = load_runtime_settings()
    caps = [500, 600, 1200, 2400, 4800]
    try:
        v = s.get("tier_steps")
        if isinstance(v, list) and len(v) == 5:
            caps = [max(1, int(x)) for x in v]
    except Exception:
        pass
    try:
        flush = max(1, int(s.get("tier1_flush_steps", 300) or 300))
    except Exception:
        flush = 300
    return {"caps": caps, "flush": flush}




def _to_bool_setting(v) -> bool:
    """配置布尔归一：非字符串直接 bool()；字符串认 false/0/off/no 为假。"""
    return bool(v) if not isinstance(v, str) else str(v).strip().lower() not in ("false", "0", "off", "no")


def _snapshots_state_path() -> Path:
    """repo 级快照开关状态文件（<cwd>/.agent/snapshots_state.json）。
    用户裁定 2026-10-05：回溯快照开关跟 repo 走（与钩子开关 .agent/hooks_state.json 同范式）。"""
    return Path.cwd() / ".agent" / "snapshots_state.json"


def load_enable_snapshots() -> bool:
    """回溯快照开关（默认 True）。读取优先级（用户裁定 2026-10-05「跟 repo」）：
    ① <cwd>/.agent/snapshots_state.json 的 enabled（repo 级主源）；
    ② settings.json 的 enable_snapshots（旧位置，向后兼容）；
    ③ 默认 True。
    false = 每轮不打影子 git 快照（.agt/snapshots 不再增长，/rewind 不可用）。
    改完下一轮生效（每轮读盘）。"""
    try:
        p = _snapshots_state_path()
        if p.exists():
            v = json.loads(p.read_text(encoding="utf-8")).get("enabled")
            if v is not None:
                return _to_bool_setting(v)
    except Exception:
        pass
    try:
        v = load_runtime_settings().get("enable_snapshots")
        if v is None:
            return True
        return _to_bool_setting(v)
    except Exception:
        return True


def save_enable_snapshots(on: bool) -> None:
    """写 repo 级快照开关（唯一写口：WebUI 设置「其它」页签 + /config 命令共用）。
    同步清理 settings.json 旧键（值已迁移到 repo 级，避免双源歧义）。"""
    p = _snapshots_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"enabled": bool(on)}, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        s = load_runtime_settings()
        if "enable_snapshots" in s:
            s.pop("enable_snapshots", None)
            save_runtime_settings(s)
    except Exception:
        pass



# === RAG 配置持久化（全局 embed + per-repo 索引策略） ===
# 全局：~/.agt/rag.json 只存 embed 相关（provider/model_path/api_*），供所有 repo 共用。
# Per-repo：~/.agt/repos/<hash>/rag.json 存 enabled/docs_dir/exts/top_k 等索引策略 +
#   session_vec 开关等 per-repo 字段。embed 字段在 load 时从全局 merge 补全，
#   在 save 时自动提升到全局——WebUI 侧只需一张表单。
#   旧存量 repo 级 embed 字段首次 load 时自动迁移到全局。

_GLOBAL_EMBED_KEYS = frozenset({
    "embed_provider", "embed_model_path",
    "embed_api_url", "embed_api_token", "embed_api_model", "embed_api_dim",
})

# 拼 DEFAULT_RAG_CONFIG 时仅保 per-repo 字段；embed 由 merge 补
_REPO_RAG_KEYS = frozenset({
    "enabled", "docs_dir", "exts", "exclude_globs", "index_dir",
    "vector_store_type", "top_k", "reranker_enabled", "reranker_path",
    "rerank_pool", "lines_per", "overlap", "batch",
    "session_index_enabled", "session_search_top_k",
})

DEFAULT_RAG_CONFIG = {
    "embed_provider": "local",      # global
    "embed_model_path": "",         # global
    "embed_api_url": "",            # global
    "embed_api_token": "",          # global
    "embed_api_model": "",          # global
    "embed_api_dim": 0,             # global
    "enabled": False,
    "docs_dir": "",
    "exts": [".md", ".txt", ".json"],
    "exclude_globs": ["*_Audit.*"],
    "index_dir": "",
    "vector_store_type": "faiss_hnsw",
    "top_k": 5,
    "reranker_enabled": False,
    "reranker_path": "",
    "rerank_pool": 0,
    "lines_per": 60,
    "overlap": 15,
    "batch": 32,
    "session_index_enabled": False,
    "session_search_top_k": 5,
}

# 全局 embed 配置路径
_GLOBAL_RAG_PATH = _AGT_DIR / "rag.json"


def _rag_config_path(workspace) -> Path:
    """RAG 配置 per-repo 存用户目录：~/.agt/repos/<fixed-cwd>/rag.json（与 sessions 同根，不污染项目仓库）。"""
    from session import REPOS_DIR, _repo_key   # 局部 import 避免循环
    return REPOS_DIR / _repo_key(workspace) / "rag.json"


def load_global_rag_config() -> dict:
    """加载全局 embed 配置 (~/.agt/rag.json)。不存在返回默认（只含 embed 字段）。"""
    if _GLOBAL_RAG_PATH.exists():
        try:
            data = json.loads(_GLOBAL_RAG_PATH.read_text(encoding="utf-8"))
            out = {}
            for k in _GLOBAL_EMBED_KEYS:
                out[k] = data.get(k, DEFAULT_RAG_CONFIG[k])
            return out
        except Exception:
            pass
    return {k: DEFAULT_RAG_CONFIG[k] for k in _GLOBAL_EMBED_KEYS}


def save_global_rag_config(cfg: dict):
    """写入全局 embed 配置到 ~/.agt/rag.json（只写 embed 字段）。"""
    _AGT_DIR.mkdir(parents=True, exist_ok=True)
    data = {}
    # 先读已有（保留非 embed 的杂项字段，虽然正常情况下只有 embed）
    if _GLOBAL_RAG_PATH.exists():
        try:
            data = json.loads(_GLOBAL_RAG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    for k in _GLOBAL_EMBED_KEYS:
        if k in cfg:
            data[k] = cfg[k]
    _GLOBAL_RAG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _maybe_migrate_embed_to_global(workspace: Path | str):
    """如果全局尚无 embed 配置，但从 repo 或任意存量里能挖到，自动迁移。

    逻辑：遍历 ~/.agt/repos/*/rag.json，找到第一个有 embed 字段的 → 提到全局。
    只做一次（全局已有则跳过）。此函数在每次 load_rag_config 时调用，开销 = 全局文件
    存在性检查（几乎零成本）。"""
    try:
        if _GLOBAL_RAG_PATH.exists():
            return   # 已迁移过
        from session import REPOS_DIR   # _repo_hash 不再需要——_rag_config_path 已用 _repo_key
        ws = Path(workspace) if isinstance(workspace, str) else workspace
        # 先试当前 workspace 的 repo config
        repo_p = _rag_config_path(ws)
        for candidate in (repo_p,):
            if not candidate.exists():
                continue
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                continue
            embed_section = {k: data[k] for k in _GLOBAL_EMBED_KEYS & data.keys()
                             if data.get(k)}
            if embed_section:
                _AGT_DIR.mkdir(parents=True, exist_ok=True)
                _GLOBAL_RAG_PATH.write_text(
                    json.dumps(embed_section, ensure_ascii=False, indent=2), encoding="utf-8")
                # 从 repo 里剥掉 embed 字段并重写
                stripped = {k: v for k, v in data.items() if k not in _GLOBAL_EMBED_KEYS}
                candidate.write_text(json.dumps(stripped, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
                return
        # 兜底：扫描所有 repo 目录找 embed（仅当前 candidate 为空时）
        if REPOS_DIR.exists():
            for repo_dir in REPOS_DIR.iterdir():
                rcf = repo_dir / "rag.json"
                if not rcf.exists() or rcf == repo_p:
                    continue
                try:
                    data = json.loads(rcf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                embed_section = {k: data[k] for k in _GLOBAL_EMBED_KEYS & data.keys()
                                 if data.get(k)}
                if embed_section:
                    _AGT_DIR.mkdir(parents=True, exist_ok=True)
                    _GLOBAL_RAG_PATH.write_text(
                        json.dumps(embed_section, ensure_ascii=False, indent=2),
                        encoding="utf-8")
                    stripped = {k: v for k, v in data.items() if k not in _GLOBAL_EMBED_KEYS}
                    rcf.write_text(json.dumps(stripped, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
                    return
    except Exception:
        pass   # 迁移失败不阻断主流程


def load_rag_config(workspace) -> dict:
    """加载 RAG 配置（repo 级 merge 全局 embed）。repo 字段优先，空的 embed 字段从全局补全。

    首次调用时自动迁移旧 repo 级 embed → 全局（_maybe_migrate_embed_to_global）。"""
    _maybe_migrate_embed_to_global(workspace)
    cfg = dict(DEFAULT_RAG_CONFIG)              # 全字段默认
    # 合并全局 embed
    gcfg = load_global_rag_config()
    for k in _GLOBAL_EMBED_KEYS:
        cfg[k] = gcfg.get(k, cfg[k])
    # 合并 repo 字段
    p = _rag_config_path(workspace)
    if p.exists():
        try:
            repo = json.loads(p.read_text(encoding="utf-8"))
            cfg.update(repo)   # repo 字段优先（覆盖默认，也覆盖全局 embed——若 repo 里碰巧有旧 embed 残留）
        except Exception:
            pass
    return cfg


def save_rag_config(workspace, cfg: dict):
    """保存 RAG 配置：embed 字段自动提升到全局 (~/.agt/rag.json)，
    其余存入 repo (~/.agt/repos/<hash>/rag.json)。WebUI 无需感知分层。"""
    # 1) 全局：只写 embed 字段
    embed_section = {k: cfg[k] for k in _GLOBAL_EMBED_KEYS if k in cfg}
    save_global_rag_config(embed_section)
    # 2) Repo：只写 per-repo 字段（不写 embed）
    repo_section = {k: v for k, v in cfg.items()
                    if k in _REPO_RAG_KEYS}
    p = _rag_config_path(workspace)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(repo_section, ensure_ascii=False, indent=2), encoding="utf-8")


def seed_rag_config(workspace) -> bool:
    """首次播种：seed 全局 embed + repo 配置。返回是否新建 repo 配置。"""
    # seed 全局 embed（如果不存在）
    _AGT_DIR.mkdir(parents=True, exist_ok=True)
    if not _GLOBAL_RAG_PATH.exists():
        save_global_rag_config({k: DEFAULT_RAG_CONFIG[k] for k in _GLOBAL_EMBED_KEYS})
    # seed repo 配置
    p = _rag_config_path(workspace)
    if p.exists():
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    legacy = Path(workspace) / ".agent" / "rag.json"
    if legacy.exists():
        import shutil
        shutil.copy2(legacy, p)
        # 旧项目里的 embed 字段提到全局
        _maybe_migrate_embed_to_global(workspace)
        return True
    repo_default = {k: v for k, v in DEFAULT_RAG_CONFIG.items() if k in _REPO_RAG_KEYS}
    p.write_text(json.dumps(repo_default, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


# === AgenTank 比赛配置 ===
AGT_BASE_URL = os.getenv("AGT_BASE_URL", "https://agentank.ai")
AGT_TANK_KEY = os.getenv("AGT_TANK_KEY") or os.getenv("AGT_AGENT_KEY")
AGT_NAME = os.getenv("AGT_NAME", "Qwen")  # 发布代码时的 submittedBy 徽章名

if not _active.get("api_tokens"):
    if not _NO_MODELS:
        print("⚠️ 默认模型缺 api_token。请在 WebUI 设置中完善模型配置。")
