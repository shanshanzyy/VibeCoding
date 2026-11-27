"""按议题自动识别讨论角色（M35-A）。

此前讨论的参与者来自固定档案（内置「架构师 / 务实派 / 质疑者」）。这里改成：
先让模型读一遍议题，识别**为了解决它必须完成哪些具体任务/需要哪些专业视角**，
再据此临时生成本场讨论的角色；模型不可用时按关键词规则兜底。

三条纪律：

1. **不落盘**：产出的角色只在内存里，由宿主映射成临时 `AgentProfile` 注入讨论；
   `.vibe/agents.json` 不被读写，用户档案库不被污染。
2. **只做一次模型调用**：`temperature=0.2`、不带工具；失败一律走规则兜底，
   规划失败不能阻塞用户发起讨论。
3. **不套用固定泛化角色**：提示词明确要求按议题识别任务面；规则兜底也不产出
   「架构师 / 务实派 / 质疑者」这类通用角色。

角色 id 由调用方分配（`auto-1`…），本模块不接触 id。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .discussion import MAX_PARTICIPANTS, _extract_json
from .profile import MAX_NAME_CHARS, MAX_PROMPT_BYTES

MIN_PARTICIPANTS = 2
MAX_ROLE_CHARS = 60
MAX_FOCUS_CHARS = 120
MAX_RATIONALE_CHARS = 400


@dataclass(frozen=True)
class PlanRole:
    """规划出的一个临时角色（名称 / 定位 / 任务 / 发言提示词）。"""

    name: str
    role: str
    focus: str
    system_prompt: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "role": self.role,
            "focus": self.focus,
            "systemPrompt": self.system_prompt,
        }


@dataclass(frozen=True)
class RolePlan:
    """一场讨论的角色规划结果。`source` 区分模型识别与规则兜底。"""

    participants: tuple[PlanRole, ...]
    moderator: PlanRole
    rationale: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rationale": self.rationale,
            "source": self.source,
            "participants": [item.to_dict() for item in self.participants],
            "moderator": self.moderator.to_dict(),
        }


_SYSTEM_PROMPT = (
    "你是多智能体讨论的组织者。给定一个议题，识别为了解决它**必须完成哪些具体任务、"
    "需要哪些专业视角**，并据此设计讨论参与者。\n"
    "硬性要求：\n"
    "1. 角色必须贴合议题本身，不要使用「架构师 / 务实派 / 质疑者」这类固定的泛化角色；\n"
    "2. 每个角色负责一个具体任务面，彼此不重复；\n"
    "3. 参与者 2–{limit} 人；\n"
    "4. 另外给 1 个主持人，职责是归纳分歧并裁决；主持人不得与参与者同名。\n"
    "只输出 JSON，不要解释。格式：\n"
    '{{"rationale":"为什么需要这些角色",'
    '"participants":[{{"name":"不超过12字","role":"一句话定位",'
    '"focus":"要完成的具体任务","systemPrompt":"该角色的发言提示词，不超过600字"}}],'
    '"moderator":{{"name":"主持人","role":"归纳分歧并裁决",'
    '"focus":"汇总主张、指出未决分歧","systemPrompt":"主持人的发言提示词"}}}}'
)


@dataclass(frozen=True)
class _Rule:
    """规则兜底的一条任务视角。"""

    name: str
    role: str
    focus: str
    keywords: tuple[str, ...]
    prompt: str


# 关键词 → 任务面。命中越多越靠前；都不命中时用下面的 _FILL 补齐。
_RULES: tuple[_Rule, ...] = (
    _Rule(
        "性能与容量",
        "识别性能瓶颈与容量风险",
        "评估延迟、吞吐与内存上限，给出可验证的性能目标",
        ("性能", "慢", "延迟", "吞吐", "内存"),
        "你负责性能与容量：指出瓶颈、量化目标与压测方式；没有数据时说明需要补什么指标。",
    ),
    _Rule(
        "安全与权限",
        "审查安全边界与权限模型",
        "检查鉴权、注入、密钥与审计链路",
        ("安全", "权限", "注入", "密钥", "审计"),
        "你负责安全与权限：列出攻击面、越权路径与最小权限要求；对未验证的风险明确标注。",
    ),
    _Rule(
        "数据与迁移",
        "评估数据模型与兼容迁移",
        "检查存储选型、迁移步骤与回滚兼容",
        ("数据", "迁移", "存储", "数据库", "兼容"),
        "你负责数据与迁移：给出数据模型、迁移顺序与不兼容点；优先指出不可逆步骤。",
    ),
    _Rule(
        "交互与可用性",
        "评估交互流程与可用性",
        "检查界面路径、提示文案与异常反馈",
        ("前端", "界面", "交互", "样式", "体验"),
        "你负责交互与可用性：描述用户路径、失败提示与可访问性；避免只谈视觉。",
    ),
    _Rule(
        "测试与回归",
        "设计验证与回归方案",
        "给出测试用例、回归范围与验收标准",
        ("测试", "回归", "质量", "覆盖率"),
        "你负责测试与回归：给出必须覆盖的场景、回归范围与失败判据。",
    ),
    _Rule(
        "发布与运维",
        "规划发布与回滚",
        "检查部署方式、监控指标与回滚路径",
        ("部署", "发布", "监控", "回滚"),
        "你负责发布与运维：给出上线步骤、监控指标与回滚条件。",
    ),
    _Rule(
        "文档与规范",
        "维护文档与规范一致性",
        "检查接口说明、约定与变更记录",
        ("文档", "规范", "说明"),
        "你负责文档与规范：指出需要同步的说明、约定与变更记录。",
    ),
)

# 关键词命中不足 2 个时的补齐项（与固定三角色无关，仍按任务面描述）。
_FILL: tuple[_Rule, ...] = (
    _Rule(
        "目标与约束",
        "对齐目标、约束与验收口径",
        "明确要解决的问题、边界与成功标准",
        (),
        "你负责目标与约束：先把问题、边界与验收标准说清楚，再谈方案。",
    ),
    _Rule(
        "实现方案",
        "比较实现方案与代价",
        "给出可行方案、取舍与工作量判断",
        (),
        "你负责实现方案：给出至少两个可行选项及取舍，说明推荐理由。",
    ),
    _Rule(
        "验证与回归",
        "设计验证与回归",
        "给出验证步骤、回归范围与失败判据",
        (),
        "你负责验证与回归：给出验证步骤与失败判据，避免只给结论。",
    ),
)


def plan_roles(topic: str, client: Any, *, max_participants: int = 3) -> RolePlan:
    """按议题识别 2–4 个参与者与 1 个主持人。

    模型优先；模型报错、输出非法或数量越界时回落到关键词规则。
    `topic` 为空直接抛 `ValueError`（调用方据此 400）。
    """
    clean_topic = str(topic or "").strip()
    if not clean_topic:
        raise ValueError("议题不能为空")
    try:
        limit = int(max_participants)
    except (TypeError, ValueError):
        limit = 3
    limit = max(MIN_PARTICIPANTS, min(MAX_PARTICIPANTS, limit))

    if client is not None:
        try:
            plan = _plan_with_model(clean_topic, client, limit)
        except Exception:  # noqa: BLE001 — 规划失败必须能兜底，不能阻塞开始
            plan = None
        if plan is not None:
            return plan
    return _plan_with_rules(clean_topic, limit)


def _plan_with_model(topic: str, client: Any, limit: int) -> RolePlan | None:
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT.format(limit=limit)},
        {"role": "user", "content": f"议题：{topic}"},
    ]
    response = client.chat(messages, tools=None, temperature=0.2)
    data = _extract_json(str(getattr(response, "content", "") or ""))
    if not isinstance(data, Mapping):
        return None
    raw_participants = data.get("participants")
    if not isinstance(raw_participants, list):
        return None
    if not MIN_PARTICIPANTS <= len(raw_participants) <= MAX_PARTICIPANTS:
        return None

    used: set[str] = set()
    participants: list[PlanRole] = []
    for item in raw_participants[:limit]:
        role = _role_from(item, used)
        if role is None:
            return None
        participants.append(role)
    if len(participants) < MIN_PARTICIPANTS:
        return None

    moderator_raw = data.get("moderator")
    if isinstance(moderator_raw, Mapping) and str(moderator_raw.get("name") or "").strip() in used:
        # 主持人重名时换成通用名，避免出现「XX 2」这种可笑的仲裁者。
        moderator_raw = {**moderator_raw, "name": "主持人"}
    moderator = _role_from(moderator_raw, used)
    if moderator is None:
        moderator = _role_from(_default_moderator().to_dict(), used) or _default_moderator()

    rationale = _clip(str(data.get("rationale") or "").strip(), MAX_RATIONALE_CHARS)
    return RolePlan(
        participants=tuple(participants),
        moderator=moderator,
        rationale=rationale or "按议题识别出必须完成的任务视角",
        source="model",
    )


def _role_from(raw: Any, used: set[str]) -> PlanRole | None:
    """把模型给出的一项角色规整为 `PlanRole`；名称缺失视为非法。"""
    if not isinstance(raw, Mapping):
        return None
    name = _clip(str(raw.get("name") or ""), MAX_NAME_CHARS)
    if not name:
        return None
    name = _unique_name(name, used)
    role = _clip(str(raw.get("role") or ""), MAX_ROLE_CHARS)
    focus = _clip(str(raw.get("focus") or ""), MAX_FOCUS_CHARS)
    prompt = _clip_bytes(
        str(raw.get("systemPrompt") or raw.get("system_prompt") or ""),
        MAX_PROMPT_BYTES,
    )
    if not prompt:
        prompt = f"你负责「{name}」：{focus or role or '围绕议题给出具体判断'}。"
    return PlanRole(name=name, role=role, focus=focus, system_prompt=prompt)


def _unique_name(name: str, used: set[str]) -> str:
    """重名自动加序号，且不突破档案名称的 24 字上限。"""
    if name not in used:
        used.add(name)
        return name
    index = 2
    while True:
        suffix = str(index)
        base = name[: max(1, MAX_NAME_CHARS - len(suffix))]
        candidate = f"{base}{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        index += 1


def _plan_with_rules(topic: str, limit: int) -> RolePlan:
    scored: list[tuple[int, _Rule]] = []
    for rule in _RULES:
        score = sum(topic.count(keyword) for keyword in rule.keywords)
        if score > 0:
            scored.append((score, rule))
    scored.sort(key=lambda item: item[0], reverse=True)
    picked = [rule for _, rule in scored[:limit]]

    if len(picked) < MIN_PARTICIPANTS:
        for rule in _FILL:
            if len(picked) >= limit:
                break
            if all(rule.name != item.name for item in picked):
                picked.append(rule)

    used: set[str] = set()
    participants = tuple(
        PlanRole(
            name=_unique_name(rule.name, used),
            role=rule.role,
            focus=rule.focus,
            system_prompt=rule.prompt,
        )
        for rule in picked
    )
    names = "、".join(item.name for item in participants)
    return RolePlan(
        participants=participants,
        moderator=_role_from(_default_moderator().to_dict(), used) or _default_moderator(),
        rationale=f"按议题关键词识别出：{names}（模型不可用，已使用规则兜底）",
        source="rule",
    )


def _default_moderator() -> PlanRole:
    return PlanRole(
        name="主持人",
        role="归纳分歧并给出可执行结论",
        focus="汇总各方主张、指出未决分歧并裁决",
        system_prompt=(
            "你是讨论主持人：如实汇总一致结论；存在分歧时选择最可行的方案"
            "并说明依据，不伪造共识。"
        ),
    )


def _clip(text: str, limit: int) -> str:
    cleaned = str(text or "").strip()
    return cleaned if len(cleaned) <= limit else cleaned[:limit]


def _clip_bytes(text: str, limit: int) -> str:
    """按 UTF-8 字节截断 —— 与档案层的提示词上限同口径（中文 1 字 3 字节）。"""
    cleaned = str(text or "").strip()
    encoded = cleaned.encode("utf-8")
    if len(encoded) <= limit:
        return cleaned
    return encoded[:limit].decode("utf-8", "ignore")


__all__ = [
    "MAX_FOCUS_CHARS",
    "MAX_PROMPT_BYTES",
    "MAX_ROLE_CHARS",
    "MIN_PARTICIPANTS",
    "PlanRole",
    "RolePlan",
    "plan_roles",
]
