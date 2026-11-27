"""办公产物工具（M35-G 最小路径）。

`artifact_write` 只做两件事：把结构化数据渲染成 Markdown / CSV / HTML 文本，
然后走 **``write_file`` 的同一条落盘管线**（PathGuard / 检查点 / diff / 审批 /
审计）。因此它不是一个新写盘通道，也不会绕开 ADR-004 / ADR-008。

默认关（``VIBE_ARTIFACTS=0``）：关着时本模块的 spec 不会被
``build_default_registry`` 注册，工具清单与 ``tools.__all__`` 逐字节不变。
"""

from __future__ import annotations

from ..artifacts import (
    ArtifactError,
    render_csv,
    render_html,
    render_markdown,
)
from ..errors import ToolError
from ..sandbox import Risk
from .base import ToolContext, ToolPreview, ToolResult, ToolSpec
from .fs import preview_text_write, write_text_file

_FORMATS = ("md", "csv", "html")


def _render(args: dict) -> tuple[str, str]:
    """渲染并返回 ``(format, text)``；任何坏输入都转成稳定的 ToolError。"""
    fmt = str(args.get("format") or "").strip().lower()
    if fmt not in _FORMATS:
        raise ToolError("format 只支持：" + " / ".join(_FORMATS))
    try:
        if fmt == "csv":
            text = render_csv(
                args.get("rows") or [],
                header=args.get("header"),
            )
        elif fmt == "md":
            text = render_markdown(
                str(args.get("title") or ""),
                args.get("blocks") or [],
            )
        else:
            text = render_html(
                str(args.get("title") or ""),
                args.get("blocks") or [],
            )
    except ArtifactError as exc:
        raise ToolError(str(exc)) from exc
    return fmt, text


def _write(ctx: ToolContext, args: dict) -> ToolResult:
    # 双保险：正常路径下门控关闭时根本不会注册；这里再挡一次，避免
    # 有人手工把 spec 塞进 registry 绕过开关。
    if not ctx.config.artifact_enabled:
        raise ToolError("办公产物未启用（VIBE_ARTIFACTS=0）")
    fmt, text = _render(args)
    result = write_text_file(
        ctx,
        str(args["path"]),
        text,
        overwrite=bool(args.get("overwrite")),
    )
    return ToolResult(
        ok=True,
        content=(
            f"[artifact_write:{fmt}] {len(text)} 字符\n" + result.content
        ),
        meta={**result.meta, "format": fmt, "chars": len(text)},
        diff=result.diff,
    )


def _preview(ctx: ToolContext, args: dict) -> ToolPreview:
    try:
        _fmt, text = _render(args)
    except ToolError as exc:
        return ToolPreview(kind="error", error=str(exc), blocking=True)
    return preview_text_write(
        ctx,
        str(args.get("path") or ""),
        text,
        overwrite=bool(args.get("overwrite")),
    )


ARTIFACT_WRITE_SPEC = ToolSpec(
    name="artifact_write",
    description=(
        "把结构化数据渲染成 Markdown / CSV / HTML 单文件并落盘。\n"
        "落盘与 write_file **完全同一条审批管线**（路径 Jail、检查点、diff、"
        "审计），恒 REVIEW 级；覆盖已有文件必须显式 overwrite=true。\n"
        "参数：path（相对工作区）、format（md / csv / html）；"
        "md/html 用 title + blocks（heading / text / list / table）；"
        "csv 用 header + rows（二维数组）。\n"
        "刻意不做 PPTX / XLSX / PDF —— 需要第三方库，违反零依赖约束。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "写入路径（相对工作区，例如 docs/report.md）",
            },
            "format": {
                "type": "string",
                "enum": ["md", "csv", "html"],
                "description": "产物格式",
            },
            "title": {
                "type": "string",
                "description": "md / html 的标题",
            },
            "blocks": {
                "type": "array",
                "description": (
                    "md / html 内容块：{type: heading|text|list|table, ...}"
                ),
                "items": {"type": "object"},
            },
            "header": {
                "type": "array",
                "description": "csv 表头（可选）",
                "items": {},
            },
            "rows": {
                "type": "array",
                "description": "csv 数据行（二维数组）",
                "items": {"type": "array"},
            },
            "overwrite": {
                "type": "boolean",
                "description": "覆盖已有文件时必须为 true（需用户同意）",
            },
        },
        "required": ["path", "format"],
    },
    handler=_write,
    risk=Risk.REVIEW,
    previewer=_preview,
)


__all__ = ["ARTIFACT_WRITE_SPEC"]
