"""M35-D：Spec 工具（仅在 `VIBE_SPEC=1` 时注册）。

两条边界与 `update_plan` 同范式：

- `spec_write` 恒 `Risk.REVIEW`：落盘走既有审批浮层；台账 digest 守卫让
  「已确认规格」无法被后续轮次静默改写（必须显式 confirm=true）。
- `spec_tasks` 恒 `Risk.SAFE`：只做确定性转换 + 只读校验，不写盘、不执行。
"""
from __future__ import annotations

from ..errors import ToolError
from ..sandbox import Risk
from ..spec import SpecError, SpecService
from .base import ToolContext, ToolPreview, ToolResult, ToolSpec


def _service(ctx: ToolContext) -> SpecService:
    config = ctx.config
    if not getattr(config, "spec_enabled", False):
        raise ToolError("Spec 驱动开发未启用（设 VIBE_SPEC=1）")
    return SpecService(config.workspace, verify=None, audit=ctx.audit)


def _preview_write(ctx: ToolContext, args: dict) -> ToolPreview:
    """审批前预演：展示将要落盘的正文，不碰台账、不碰文件。"""
    slug = str(args.get("slug") or "").strip()
    markdown = str(args.get("markdown") or "")
    raw = args.get("acceptance")
    count = len(raw) if isinstance(raw, list) else 0
    return ToolPreview(
        kind="text",
        body=markdown,
        summary=f"写入 docs/specs/{slug}.md（{count} 条验收）",
    )


def _write(ctx: ToolContext, args: dict) -> ToolResult:
    service = _service(ctx)
    try:
        result = service.write(
            slug=str(args.get("slug") or ""),
            title=str(args.get("title") or ""),
            markdown=str(args.get("markdown") or ""),
            acceptance=args.get("acceptance"),
            confirm=args.get("confirm") is True,
        )
    except SpecError as exc:
        raise ToolError(str(exc)) from exc
    except OSError as exc:
        raise ToolError(f"spec 写入失败：{exc}") from exc
    digest = str(result["digest"])[:12]
    lines = [
        f"[spec_write] 已落盘 {result['path']}（{len(result['acceptance'])} 条验收，"
        f"sha256 前缀 {digest}）。",
        "台账已记录；后续改写必须征得用户同意并以 confirm=true 重试。",
        "验证报告可在执行完成后用 /spec verify 生成。",
    ]
    return ToolResult(
        ok=True,
        content="\n".join(lines),
        meta={
            "slug": result["slug"],
            "acceptance": len(result["acceptance"]),
            "overwrite": result["overwrite"],
        },
    )


def _tasks(ctx: ToolContext, args: dict) -> ToolResult:
    service = _service(ctx)
    raw = args.get("tasks")
    try:
        if isinstance(raw, list) and raw:
            from ..collaboration.service import CollaborationError, validate_plan

            try:
                plan = validate_plan(raw)
            except CollaborationError as exc:
                raise ToolError(str(exc)) from exc
            spec = service.summary()
            result = {
                "plan": plan,
                "summary": {"slug": (spec or {}).get("slug", ""), "tasks": len(plan)},
                "spec": {"slug": (spec or {}).get("slug", ""),
                         "path": (spec or {}).get("path", "")},
            }
        else:
            result = service.convert_tasks(str(args.get("slug") or "") or None)
    except SpecError as exc:
        raise ToolError(str(exc)) from exc
    lines = [
        f"[spec_tasks] 已生成协作计划：{len(result['plan'])} 个任务"
        f"（spec: {result['spec']['slug'] or '（无）'}）。"
    ]
    for task in result["plan"]:
        outputs = "、".join(task.get("outputs") or []) or "（无交付物）"
        lines.append(f"  {task['id']} {task['goal'][:80]} → {outputs}")
    lines.append("把这份计划交给「作为任务下发」入口即可；本工具未写盘、未执行。")
    return ToolResult(
        ok=True,
        content="\n".join(lines),
        meta={"tasks": len(result["plan"]), "slug": result["spec"]["slug"]},
    )


SPEC_WRITE_SPEC = ToolSpec(
    name="spec_write",
    description=(
        "把一份已确认的 SPEC 落盘到 docs/specs/<slug>.md，并在台账记录验收结构与 digest。\n"
        "**只在用户明确确认草稿后调用**；落盘走审批。已确认的 spec 内容变化时，"
        "必须再征得用户同意并传 confirm=true，否则会被拒绝。\n"
        "参数：slug（小写短横线标识）、title、markdown（必须含 "
        "'# SPEC: …' 与目标/非目标/验收条件/风险/影响面五个章节）、"
        "acceptance（数组；每项 text，可带 check）、confirm（布尔，可选）。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "slug": {"type": "string", "description": "小写字母/数字/短横线，1–49 字符"},
            "title": {"type": "string", "description": "标题，1–200 字"},
            "markdown": {"type": "string", "description": "完整 SPEC 正文（Markdown）"},
            "acceptance": {
                "type": "array",
                "description": "1–32 条验收条件；每项 text，可选 check（与协作计划同结构）",
                "items": {"type": "object"},
            },
            "confirm": {
                "type": "boolean",
                "description": "改写已确认 spec 时必须为 true（需先征得用户同意）",
            },
        },
        "required": ["slug", "title", "markdown", "acceptance"],
    },
    handler=_write,
    risk=Risk.REVIEW,
    previewer=_preview_write,
)

SPEC_TASKS_SPEC = ToolSpec(
    name="spec_tasks",
    description=(
        "把当前 spec 的验收条件确定性转成协作计划（按 check.path 分组），"
        "并用协作计划的校验器复核。纯只读：不写盘、不执行、不派子 Agent。\n"
        "可选参数 tasks：直接提交一份现成计划接受同一套校验；"
        "省略时读取已确认 spec 自动转换。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "slug": {"type": "string", "description": "指定 spec；省略 = 当前 active"},
            "tasks": {
                "type": "array",
                "description": "可选：现成的协作任务数组（省略则自动转换）",
                "items": {"type": "object"},
            },
        },
        "required": [],
    },
    handler=_tasks,
    risk=Risk.SAFE,
)


__all__ = ["SPEC_TASKS_SPEC", "SPEC_WRITE_SPEC"]
