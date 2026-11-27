"""用户级模型设置（单一真源）。

背景：模型名 / 接入地址 / API Key 原先只能靠环境变量或桌面壳的 config.json，
用户想在界面里改就得手改文件。这里把「界面里保存的模型配置」落成一个**用户级**
文件（默认 ``~/.vibe/settings.json``，可用环境变量 ``VIBE_SETTINGS`` 覆盖路径），
与工作区无关 —— 换项目不必重配模型。

优先级（高到低）：**环境变量 > settings.json > 命令行参数 > 内核默认**。
桌面壳的 config.json 依旧通过 ``--model/--base-url/--api-key`` 传进来，落在
「命令行参数」这一层 —— 因此界面保存的值会盖过它，这正是本特性想要的行为。

为什么必须在这里算优先级、而不是直接把这些值塞进 ``Config.load(**overrides)``：
``Config.load`` 先用环境变量建配置、最后才 ``replace(**overrides)``，overrides 会
**盖过**环境变量。要让环境变量保持最高优先级，就只能「环境变量已设置时不给该字段
传 override」，把决定权留给 ``Config.load`` 自己。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

# 允许持久化的字段（白名单）。解释器路径属桌面壳专有，不进这里。
# 联网检索的字符串键（M7）与模型三件套同一「空串=不改」规则。
_SETTINGS_KEYS: tuple[str, ...] = (
    "model",
    "base_url",
    "api_key",
    "web_search_provider",
    "web_search_url",
    "web_allow_hosts",
    "web_deny_hosts",
    "agent_cli_allowed",
    # 本地分发（M35-C）：包签名密钥。只在本机落盘，绝不导出、绝不回显。
    "distribution_key",
    # 办公生态连接器（M35-F）：飞书自定义机器人 webhook。属用户级密钥，
    # 只在本机落盘；读取时只回 host，绝不回全 URL。
    "connector_webhook",
    # 连接器渠道（M35 遗留收口）：feishu / wecom / dingtalk。非密钥，可回显。
    # 默认 feishu —— 空值即默认，关闭态不会多出这个键。
    "connector_provider",
    # 图片输入（多模态）：off / auto / on。默认 off —— 图片会随请求发往模型
    # 端点，必须由用户显式开启；这里是界面保存的持久化位置。
    "vision_mode",
)

# 字符串键里不属于「模型覆盖」的那些（由各自的 effective_* 处理）。
# 外部后端白名单必须放在**用户级**设置：工作区里的连接清单不能给自己授权命令。
_NON_MODEL_STR_KEYS: frozenset[str] = frozenset(
    {
        "agent_cli_allowed",
        "distribution_key",
        "connector_webhook",
        "connector_provider",
        "vision_mode",
    }
)

# 类型化设置（D3+）：补全参数，与字符串三件套共享同一个 settings.json。
# 它们不能套用「空串=不改」的规则 —— 0 / False 都是合法值，必须按「显式存在」判断。
_BOOL_KEYS: tuple[str, ...] = (
    "fim_enabled",
    "mcp_enabled",
    "web_enabled",
    "web_fetch_allow_private",
    "multi_agent_enabled",
    "collaboration_enabled",
    # 本地分发（M35-C）：配置密钥后，是否强制要求包带签名。
    "distribution_require_signed",
    # 记忆治理（M35-E4）：是否允许模型提议写入记忆（注册 remember 工具）。
    "memory_auto_write",
    # Qoder 式记忆面板：全局 / 项目两个注入开关。
    "memory_global_enabled",
    "memory_project_enabled",
    # 输入区 V2（Composer）：SAFE 级是否自动放行。REVIEW 恒人工确认，
    # 该字段只影响 SAFE 级，不能关闭高危审批（ADR-008）。
    "auto_approve_safe",
)
_INT_KEYS: tuple[str, ...] = (
    "completion_max_tokens",
    "completion_prefix_chars",
    "completion_suffix_chars",
    "web_timeout",
    "web_max_bytes",
    "web_search_max_results",
)
_TYPED_KEYS: tuple[str, ...] = _BOOL_KEYS + _INT_KEYS
# 补全参数专用键集（不含 MCP / web）—— completion overrides 只处理这一组，
# 免得把别的开关也塞进「补全」的覆盖项里。
_COMPLETION_TYPED_KEYS: tuple[str, ...] = ("fim_enabled", "completion_max_tokens", "completion_prefix_chars", "completion_suffix_chars")
# 联网检索键集（M7）—— effective_web_overrides 只处理这一组。
_WEB_STR_KEYS: tuple[str, ...] = (
    "web_search_provider",
    "web_search_url",
    "web_allow_hosts",
    "web_deny_hosts",
)
_WEB_TYPED_KEYS: tuple[str, ...] = (
    "web_enabled",
    "web_fetch_allow_private",
    "web_timeout",
    "web_max_bytes",
    "web_search_max_results",
)
# provider 枚举（与 config._env_choice 同一集合）：settings.json 里的非法值
# 不进 overrides —— 坏文件不该把非法枚举塞进运行时 Config。
_WEB_PROVIDERS: frozenset[str] = frozenset({"gateway", "searxng"})
# 图片输入枚举（与 config._VISION_MODES 同一集合）。
_VISION_MODES: frozenset[str] = frozenset({"off", "auto", "on"})

# 字段 -> 对应的环境变量名（环境变量恒为最高优先级）。
_ENV_FOR_FIELD: dict[str, str] = {
    "model": "VIBE_MODEL",
    "base_url": "VIBE_BASE_URL",
    "api_key": "VIBE_API_KEY",
    "web_search_provider": "VIBE_WEB_SEARCH",
    "web_search_url": "VIBE_WEB_SEARCH_URL",
    "web_allow_hosts": "VIBE_WEB_ALLOW_HOSTS",
    "web_deny_hosts": "VIBE_WEB_DENY_HOSTS",
    "agent_cli_allowed": "VIBE_AGENT_CLI_ALLOW",
    "distribution_key": "VIBE_DISTRIBUTION_KEY",
    # 图片输入（多模态）：环境变量恒为最高优先级。
    "vision_mode": "VIBE_VISION",
}
_ENV_FOR_TYPED: dict[str, str] = {
    "fim_enabled": "VIBE_FIM",
    "mcp_enabled": "VIBE_MCP",
    "completion_max_tokens": "VIBE_COMPLETION_MAX_TOKENS",
    "completion_prefix_chars": "VIBE_COMPLETION_PREFIX_CHARS",
    "completion_suffix_chars": "VIBE_COMPLETION_SUFFIX_CHARS",
    "web_enabled": "VIBE_WEB",
    "web_fetch_allow_private": "VIBE_WEB_ALLOW_PRIVATE",
    "web_timeout": "VIBE_WEB_TIMEOUT",
    "web_max_bytes": "VIBE_WEB_MAX_BYTES",
    "web_search_max_results": "VIBE_WEB_MAX_RESULTS",
    "multi_agent_enabled": "VIBE_MULTI_AGENT",
    "collaboration_enabled": "VIBE_COLLABORATION",
    "distribution_require_signed": "VIBE_DISTRIBUTION_REQUIRE_SIGNED",
    "memory_auto_write": "VIBE_MEMORY_AUTO_WRITE",
    "memory_global_enabled": "VIBE_MEMORY_GLOBAL",
    "memory_project_enabled": "VIBE_MEMORY_PROJECT",
    "auto_approve_safe": "VIBE_AUTO_APPROVE_SAFE",
}


def settings_path() -> Path:
    """设置文件路径：``VIBE_SETTINGS`` 优先，否则 ``~/.vibe/settings.json``。"""
    override = (os.environ.get("VIBE_SETTINGS") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".vibe" / "settings.json"


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """读取设置。读不到 / 坏 JSON / 类型不对一律回空 dict —— 绝不拦服务启动。

    与 ``SessionStore`` 的「坏库自愈」同一纪律：设置文件坏了只是「回到默认」，
    不该让整个后端起不来。类型化键严格校验（bool 只收 JSON bool；int 只收
    非负整数且拒绝 bool 混入），非法值**逐键忽略**而非整份作废。
    """
    target = path or settings_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {}
    for key in _SETTINGS_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            result[key] = value.strip()
    for key in _BOOL_KEYS:
        value = raw.get(key)
        if isinstance(value, bool):
            result[key] = value
    for key in _INT_KEYS:
        value = raw.get(key)
        # bool 是 int 的子类，必须显式排除，否则 True 会被当成 1 落盘
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            result[key] = value
    return result


def save_settings(
    patch: Mapping[str, Any],
    path: Path | None = None,
    remove: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """合并写入设置（只认白名单键）。

    字符串键沿用「空字符串 = 不修改」（界面里 apiKey 留空表示「保持原值」）；
    类型化键按「**显式存在且值合法**」落盘 —— `0` / `False` 是合法值，不能被
    空串规则误伤。`remove` 用于**清空**某个键（空串的语义是「不改」，无法表达
    「删掉」）；只允许白名单键。写入用「同目录临时文件 + ``os.replace``」保证
    原子性：中途失败不会留下半截 JSON。
    """
    target = path or settings_path()
    current = load_settings(target)
    for key in _SETTINGS_KEYS:
        if key not in patch:
            continue
        value = patch.get(key)
        if key == "agent_cli_allowed" and isinstance(value, (list, tuple)):
            # 界面传数组；文件里统一存逗号分隔字符串，与 Config 的环境变量同形。
            text = ",".join(str(item).strip() for item in value if str(item).strip())
        else:
            text = "" if value is None else str(value).strip()
        if text:
            current[key] = text
    for key in _BOOL_KEYS:
        if key in patch and isinstance(patch[key], bool):
            current[key] = patch[key]
    for key in _INT_KEYS:
        value = patch.get(key)
        if key in patch and isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            current[key] = value
    for key in remove:
        if key in _SETTINGS_KEYS or key in _TYPED_KEYS:
            current.pop(key, None)
    document: dict[str, Any] = {"version": 1, **current}
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return current


def effective_connector_webhook(
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> str:
    """连接器 webhook：环境变量 > settings.json > 空。

    刻意**不**进 ``_ENV_FOR_FIELD``：那样 ``envLocked`` 会多出一个键，
    即使连接器关闭也会改变 ``GET /api/settings`` 的响应形状，违背
    「关闭态逐字节一致」。这里在读取时现算，关闭态根本不会调用。
    """
    source = env if env is not None else os.environ
    override = str(source.get("VIBE_CONNECTOR_WEBHOOK") or "").strip()
    if override:
        return override
    return str(settings.get("connector_webhook") or "").strip()


def effective_connector_provider(
    settings: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
) -> str:
    """连接器渠道：环境变量 > settings.json > ``feishu``。

    与 webhook 同一纪律：**不**进 ``_ENV_FOR_FIELD``，避免关闭态
    ``GET /api/settings`` 的 ``envLocked`` 多键。非法值一律回退 ``feishu``
    —— 渠道写错时宁可发默认渠道，也不能把通知发到未知发送器上。
    """
    source = env if env is not None else os.environ
    # 延迟导入：settings 是宿主最底层的模块，不在导入期绑定 connector。
    from ..connector import PROVIDERS

    for raw in (
        source.get("VIBE_CONNECTOR_PROVIDER"),
        settings.get("connector_provider"),
    ):
        value = str(raw or "").strip().lower()
        if value:
            return value if value in PROVIDERS else "feishu"
    return "feishu"


def env_locked_fields(env: Mapping[str, str] | None = None) -> dict[str, bool]:
    """哪些模型/补全字段被环境变量锁定（界面应置灰并提示「改这里不生效」）。"""
    source = env if env is not None else os.environ
    mapping = {**_ENV_FOR_FIELD, **_ENV_FOR_TYPED}
    # 只列「确有环境变量映射」的字段：连接器 webhook 刻意不进映射，
    # 这样关闭态下 envLocked 不多键、GET /api/settings 形状不变。
    return {
        field: bool(str(source.get(mapping[field]) or "").strip())
        for field in (*_SETTINGS_KEYS, *_TYPED_KEYS)
        if field in mapping
    }


def effective_model_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, str],
    cli: Mapping[str, Any],
) -> dict[str, str]:
    """算出喂给 ``Config.load(**overrides)`` 的模型字段覆盖项。

    逐字段按 ``环境变量 > settings.json > 命令行 > 默认`` 取舍：
    - 环境变量已设置 → **不传** override（让 ``Config.load`` 自己读，保住最高优先级）；
    - 否则 settings.json 有值 → 用它；
    - 否则命令行参数有值 → 用它；
    - 都没有 → 不传（用内核默认）。
    """
    result: dict[str, str] = {}
    for field in _SETTINGS_KEYS:
        if field in _NON_MODEL_STR_KEYS:
            continue
        if str(env.get(_ENV_FOR_FIELD[field]) or "").strip():
            continue
        value = str(settings.get(field) or "").strip() or str(cli.get(field) or "").strip()
        if not value:
            continue
        result[field] = value.rstrip("/") if field == "base_url" else value
    return result


def effective_completion_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出喂给 ``Config.load(**overrides)`` 的补全参数覆盖项。

    纪律同 ``effective_model_overrides``：环境变量已设 → **不传** override，
    把最高优先级留给 ``Config.load`` 自己；否则用 settings.json 里的合法值。
    传入的 ``settings`` 应是 ``load_settings()`` 的结果（已过类型校验）。
    """
    result: dict[str, Any] = {}
    for field in _COMPLETION_TYPED_KEYS:
        if str(env.get(_ENV_FOR_TYPED[field]) or "").strip():
            continue
        if field in settings:
            result[field] = settings[field]
    return result


def effective_mcp_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出 MCP 开关（``mcp_enabled``）的覆盖项。

    纪律同模型/补全：环境变量已设 → **不传** override，把最高
    优先级留给 ``Config.load`` 自己；否则用 settings.json 里的合法 boolean。
    """
    if str(env.get(_ENV_FOR_TYPED["mcp_enabled"]) or "").strip():
        return {}
    if isinstance(settings.get("mcp_enabled"), bool):
        return {"mcp_enabled": settings["mcp_enabled"]}
    return {}


def effective_vision_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出图片输入（``vision_mode``）的覆盖项。

    默认保持内核的 ``off``；环境变量 ``VIBE_VISION`` 已设时不传 override。
    settings.json 里的非法枚举**不进 overrides**，坏文件不拦启动。
    """
    if str(env.get(_ENV_FOR_FIELD["vision_mode"]) or "").strip():
        return {}
    value = str(settings.get("vision_mode") or "").strip().lower()
    if value not in _VISION_MODES:
        return {}
    return {"vision_mode": value}


def effective_web_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出联网检索九字段（M7）的覆盖项。

    纪律同模型/补全/MCP：环境变量已设 → **不传** override，把最高优先级
    留给 ``Config.load`` 自己（它有 ``_env_choice`` 的枚举校验）；否则用
    settings.json 里的合法值。provider 是枚举，settings.json 里的非法值
    **不进 overrides**（回退内核默认 ``gateway``）—— 坏文件不拦启动、
    也不把非法枚举塞进运行时。
    """
    result: dict[str, Any] = {}
    for field in _WEB_STR_KEYS:
        if str(env.get(_ENV_FOR_FIELD[field]) or "").strip():
            continue
        value = str(settings.get(field) or "").strip()
        if not value:
            continue
        if field == "web_search_provider" and value not in _WEB_PROVIDERS:
            continue
        result[field] = value
    for field in _WEB_TYPED_KEYS:
        if str(env.get(_ENV_FOR_TYPED[field]) or "").strip():
            continue
        if field in settings:
            result[field] = settings[field]
    return result


def effective_approval_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出审批模式（``auto_approve_safe``）的覆盖项。

    纪律同其它开关：环境变量已设 → 不传 override，把最高优先级留给
    ``Config.load``；否则用 settings.json 里的合法 boolean。只影响 SAFE
    级，REVIEW 级审批闸门不读该字段（ADR-008）。
    """
    if str(env.get(_ENV_FOR_TYPED["auto_approve_safe"]) or "").strip():
        return {}
    if isinstance(settings.get("auto_approve_safe"), bool):
        return {"auto_approve_safe": settings["auto_approve_safe"]}
    return {}


def effective_agent_mode_overrides(
    env: Mapping[str, str],
    settings: Mapping[str, Any],
) -> dict[str, Any]:
    """算出多智能体讨论 / 协作执行的开关覆盖项（M30）。

    纪律同模型 / 补全 / MCP / 联网：环境变量已设 → **不传** override，把
    最高优先级留给 ``Config.load`` 自己；否则用 settings.json 里的合法
    boolean。默认不写文件 → 两项都回退内核默认 ``False``（fail-closed）。
    """
    result: dict[str, Any] = {}
    for field in ("multi_agent_enabled", "collaboration_enabled"):
        if str(env.get(_ENV_FOR_TYPED[field]) or "").strip():
            continue
        if isinstance(settings.get(field), bool):
            result[field] = settings[field]
    # M34-B：外部后端白名单（逗号分隔）与开关同一条优先级链。
    if not str(env.get("VIBE_AGENT_CLI_ALLOW") or "").strip():
        allowed = str(settings.get("agent_cli_allowed") or "").strip()
        if allowed:
            result["agent_cli_allowed"] = allowed
    return result


def _truthy(text: str) -> bool:
    return text.strip().lower() in ("1", "true", "yes", "on")


def distribution_settings(
    env: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """本地分发（M35-C）的用户级策略：签名密钥 + 是否强制签名。

    优先级与其余设置一致：环境变量 > settings.json > 默认。密钥只在内存中
    传给校验器，**绝不写进包、绝不经 GET /api/settings 回显**。
    """
    source = env if env is not None else os.environ
    stored = load_settings(path)
    key = str(source.get("VIBE_DISTRIBUTION_KEY") or "").strip()
    if not key:
        key = str(stored.get("distribution_key") or "").strip()
    require_signed = bool(stored.get("distribution_require_signed", False))
    raw = str(source.get("VIBE_DISTRIBUTION_REQUIRE_SIGNED") or "").strip()
    if raw:
        require_signed = _truthy(raw)
    return {"key": key, "require_signed": require_signed}
