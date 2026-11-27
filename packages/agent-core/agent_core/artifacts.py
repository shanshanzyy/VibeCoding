"""办公产物渲染（M35-G 最小路径，纯文本单文件）。

只做 Markdown / CSV / HTML 三种**纯文本**产物：零第三方依赖，输出确定、
可 diff、可回滚。PPTX / XLSX / PDF 需要 OOXML 或 PDF 底层实现，刻意不做。

这里只负责「把结构化数据渲染成文本」，**不写盘**。落盘由工具层的
``artifact_write`` 复用 ``write_file`` 的 PathGuard / 检查点 / diff / 审批 /
审计完成 —— 产物不是一条新的写盘通道。

三条纪律：
1. 超限**报错**而不是静默截断：截断后的 CSV / HTML 是坏数据，比失败更危险。
2. CSV 做公式注入防护；HTML 只接受结构化块，任何原始 HTML 都不透传。
3. 所有输入先校验类型与边界，错误统一 ``ArtifactError``。
"""

from __future__ import annotations

import csv
import html
import io
import re
from typing import Any, Mapping, Sequence

#: 单次产物输出上限（字符）。超过要求拆分，不做静默截断。
MAX_OUTPUT_CHARS = 256 * 1024
#: Markdown / HTML 的默认上限（比总上限更严，留出扩展空间）。
MAX_TEXT_CHARS = 100_000
MAX_ROWS = 5000
MAX_COLUMNS = 64
MAX_CELL_CHARS = 32767

_ALLOWED_BLOCKS = ("heading", "text", "list", "table")
_NUMERIC = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


class ArtifactError(ValueError):
    """产物参数或渲染结果不合法。"""


def _require_sequence(value: Any, name: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ArtifactError(f"{name} 必须是数组")
    return value


def _cell_text(value: Any, *, where: str) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        text = str(value)
    else:
        raise ArtifactError(f"{where} 只接受标量（字符串 / 数字 / 布尔 / null）")
    if len(text) > MAX_CELL_CHARS:
        raise ArtifactError(f"{where} 超过 {MAX_CELL_CHARS} 字符，请拆分")
    return text


def _check_output(text: str, *, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) > limit:
        raise ArtifactError(
            f"产物超过 {limit} 字符（实际 {len(text)}），请拆分后再导出"
        )
    return text


def _block_rows(block: Mapping[str, Any]) -> tuple[list[str], list[list[str]]]:
    """校验表格块并返回 (header, rows)。"""
    header_raw = block.get("header")
    header: list[str] = []
    if header_raw is not None:
        header = [
            _cell_text(cell, where="表格表头")
            for cell in _require_sequence(header_raw, "block.header")
        ]
        if len(header) > MAX_COLUMNS:
            raise ArtifactError(f"表格列数超过 {MAX_COLUMNS}")
    rows_raw = _require_sequence(block.get("rows") or [], "block.rows")
    if len(rows_raw) > MAX_ROWS:
        raise ArtifactError(f"表格行数超过 {MAX_ROWS}")
    rows: list[list[str]] = []
    for index, row in enumerate(rows_raw):
        cells = _require_sequence(row, f"block.rows[{index}]")
        if len(cells) > MAX_COLUMNS:
            raise ArtifactError(f"表格列数超过 {MAX_COLUMNS}")
        rows.append(
            [_cell_text(cell, where=f"block.rows[{index}]") for cell in cells]
        )
    return header, rows


def _markdown_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def render_markdown(
    title: str,
    blocks: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = MAX_TEXT_CHARS,
) -> str:
    """把 ``heading/text/list/table`` 块渲染成 Markdown。"""
    lines: list[str] = []
    clean_title = str(title or "").strip()
    if clean_title:
        lines.extend([f"# {clean_title}", ""])
    for index, block in enumerate(_require_sequence(blocks, "blocks")):
        if not isinstance(block, Mapping):
            raise ArtifactError(f"blocks[{index}] 必须是对象")
        kind = str(block.get("type") or "")
        if kind == "heading":
            level = block.get("level", 2)
            if isinstance(level, bool) or not isinstance(level, int):
                raise ArtifactError(f"blocks[{index}].level 必须是 1–6 的整数")
            level = max(1, min(6, level))
            lines.extend([f"{'#' * level} {str(block.get('text') or '').strip()}", ""])
        elif kind == "text":
            lines.extend([str(block.get("text") or "").rstrip(), ""])
        elif kind == "list":
            items = _require_sequence(block.get("items") or [], f"blocks[{index}].items")
            for item in items:
                value = _cell_text(item, where=f"blocks[{index}].items")
                lines.append(f"- {value.replace(chr(10), ' ').replace(chr(13), ' ')}")
            lines.append("")
        elif kind == "table":
            header, rows = _block_rows(block)
            width = max([len(header), *(len(row) for row in rows)], default=0)
            if width == 0:
                lines.append("")
                continue
            header = header + [""] * (width - len(header))
            lines.append("| " + " | ".join(_markdown_cell(c) for c in header) + " |")
            lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
            for row in rows:
                row = row + [""] * (width - len(row))
                lines.append("| " + " | ".join(_markdown_cell(c) for c in row) + " |")
            lines.append("")
        else:
            raise ArtifactError(f"未知的产物块类型: {kind!r}")
    return _check_output("\n".join(lines).rstrip() + "\n", limit=max_chars)


def _csv_safe(text: str) -> str:
    """公式注入防护：以 ``= + @`` / 制表 / 回车开头的单元格加单引号前缀。

    ``-`` 开头只有**不是合法数字**时才加前缀 —— ``-1`` / ``-1.5`` 是正常数据，
    一视同仁地转义会让所有负数变成文本。
    """
    stripped = text.lstrip(" \t\r\n")
    if stripped.startswith(("=", "+", "@", "\t", "\r")):
        return "'" + text
    if stripped.startswith("-") and not _NUMERIC.fullmatch(stripped.strip()):
        return "'" + text
    return text


def _csv_cell(value: Any, *, where: str, limit: int) -> str:
    text = _cell_text(value, where=where)
    if limit > 0 and len(text) > limit:
        raise ArtifactError(f"{where} 超过 {limit} 字符，请拆分")
    return _csv_safe(text)


def render_csv(
    rows: Sequence[Sequence[Any]],
    *,
    header: Sequence[Any] | None = None,
    max_rows: int = MAX_ROWS,
    max_cell_chars: int = MAX_CELL_CHARS,
) -> str:
    """渲染 CSV（UTF-8、``\\n`` 换行、最小引号）。"""
    data = _require_sequence(rows, "rows")
    if len(data) > max_rows:
        raise ArtifactError(f"rows 超过 {max_rows} 行，请拆分")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    if header is not None:
        head = _require_sequence(header, "header")
        if len(head) > MAX_COLUMNS:
            raise ArtifactError(f"header 列数超过 {MAX_COLUMNS}")
        writer.writerow(
            [
                _csv_cell(cell, where="header", limit=max_cell_chars)
                for cell in head
            ]
        )
    for index, row in enumerate(data):
        cells = _require_sequence(row, f"rows[{index}]")
        if len(cells) > MAX_COLUMNS:
            raise ArtifactError(f"rows[{index}] 列数超过 {MAX_COLUMNS}")
        writer.writerow(
            [
                _csv_cell(
                    cell, where=f"rows[{index}]", limit=max_cell_chars
                )
                for cell in cells
            ]
        )
    return _check_output(buffer.getvalue())


def _html_text(value: Any, *, where: str) -> str:
    return html.escape(_cell_text(value, where=where), quote=True)


def render_html(
    title: str,
    blocks: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = MAX_TEXT_CHARS,
) -> str:
    """渲染自包含 HTML。只接受结构化块，原始 HTML / 脚本 / 外链一律不透传。"""
    clean_title = str(title or "").strip()
    parts: list[str] = [
        "<!doctype html>",
        '<html lang="zh-CN">',
        '<head><meta charset="utf-8">',
        f"<title>{html.escape(clean_title)}</title>",
        "<style>",
        "body{font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
        "line-height:1.6;margin:2rem auto;max-width:60rem;padding:0 1rem;color:#222}",
        "table{border-collapse:collapse;width:100%;margin:1rem 0}",
        "th,td{border:1px solid #ccc;padding:.4rem .6rem;text-align:left}",
        "th{background:#f5f5f5}",
        "</style></head>",
        "<body>",
    ]
    if clean_title:
        parts.append(f"<h1>{html.escape(clean_title)}</h1>")
    for index, block in enumerate(_require_sequence(blocks, "blocks")):
        if not isinstance(block, Mapping):
            raise ArtifactError(f"blocks[{index}] 必须是对象")
        kind = str(block.get("type") or "")
        if kind == "heading":
            level = block.get("level", 2)
            if isinstance(level, bool) or not isinstance(level, int):
                raise ArtifactError(f"blocks[{index}].level 必须是 1–6 的整数")
            level = max(1, min(6, level))
            parts.append(
                f"<h{level}>{html.escape(str(block.get('text') or ''))}</h{level}>"
            )
        elif kind == "text":
            body = html.escape(str(block.get("text") or "")).replace("\n", "<br>")
            parts.append(f"<p>{body}</p>")
        elif kind == "list":
            items = _require_sequence(block.get("items") or [], f"blocks[{index}].items")
            parts.append("<ul>")
            for item in items:
                parts.append(f"<li>{_html_text(item, where=f'blocks[{index}].items')}</li>")
            parts.append("</ul>")
        elif kind == "table":
            header, rows = _block_rows(block)
            parts.append("<table>")
            if header:
                parts.append("<thead><tr>")
                parts.extend(f"<th>{html.escape(cell)}</th>" for cell in header)
                parts.append("</tr></thead>")
            parts.append("<tbody>")
            for row in rows:
                parts.append("<tr>")
                parts.extend(f"<td>{html.escape(cell)}</td>" for cell in row)
                parts.append("</tr>")
            parts.append("</tbody></table>")
        else:
            raise ArtifactError(f"未知的产物块类型: {kind!r}")
    parts.extend(["</body>", "</html>"])
    return _check_output("\n".join(parts), limit=max_chars)


__all__ = [
    "ArtifactError",
    "MAX_OUTPUT_CHARS",
    "MAX_ROWS",
    "MAX_COLUMNS",
    "MAX_CELL_CHARS",
    "render_csv",
    "render_html",
    "render_markdown",
]
