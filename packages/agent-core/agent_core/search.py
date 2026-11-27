"""跨文件搜索与批量替换（M23）。

与 `tools/search.py` 的区别：
    - 那份是**喂给模型**的 grep，结果是一行一条文本；
    - 这份是**给人看**的搜索面：命中按文件分组、带行内列号与上下文，
      并提供「预览 diff → 批量落盘」的替换链路。

三条纪律（ADR-052）：
    1. 只重读工作区：替换请求不接收前端正文，服务端重新读盘、重新匹配。
    2. 字面量替换：正则只用于匹配；替换词里的 ``\\1`` / ``$1`` 原样写入。
    3. 纯函数不落盘：本模块只计算，写盘与检查点由宿主 `Session` 负责。
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

from .edit.patcher import TextDoc, _diff
from .tools.base import MAX_SCAN_BYTES
from .tools.search import iter_files, looks_binary

# 单文件命中的展示上限：再多人也看不完，且会把界面拖慢。
MAX_FILE_HITS = 50
# 每行展示的字符上限，与 Agent grep 的 300 字符口径一致。
MAX_LINE_CHARS = 300


def compile_query(
    query: str, regex: bool = False, case_sensitive: bool = False
) -> tuple[re.Pattern[str] | None, str]:
    """编译查询词。返回 `(pattern, "")` 或 `(None, reason)`。

    与 Agent grep 不同，这里**不静默把非法正则降级为字面量**：
    界面必须明确告诉用户「表达式写错了」，否则空结果会被误读成「没有命中」。
    """
    if not query:
        return None, "查询词不能为空"
    flags = 0 if case_sensitive else re.IGNORECASE
    candidate = query if regex else re.escape(query)
    try:
        return re.compile(candidate, flags), ""
    except re.error as exc:
        return None, f"正则表达式非法：{exc}"


def _replace_with(
    pattern: re.Pattern[str], text: str, replacement: str
) -> tuple[str, int]:
    """按已编译的 pattern 替换；替换词用函数形式写入，避免 `\\1` 被展开。"""
    new_text, hits = pattern.subn(lambda _match: replacement, text)
    return new_text, int(hits)


def apply_replace_text(
    old_text: str,
    query: str,
    replacement: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
) -> tuple[str, int]:
    """纯函数：返回 `(替换后的文本, 命中次数)`，不读盘、不写盘。"""
    pattern, reason = compile_query(query, regex, case_sensitive)
    if pattern is None:
        raise ValueError(reason)
    return _replace_with(pattern, old_text, replacement)


def _rel_path(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def search_text(
    root: Path,
    query: str,
    *,
    glob: str = "",
    regex: bool = False,
    case_sensitive: bool = False,
    context_lines: int = 2,
    max_results: int = 200,
    max_files: int = 20_000,
) -> dict[str, Any]:
    """在工作区内跨文件检索，结果按文件分组。只读。"""
    root = Path(root)
    pattern, reason = compile_query(query, regex, case_sensitive)
    if pattern is None:
        return {
            "ok": False,
            "reason": reason,
            "query": query,
            "regex": bool(regex),
            "files": [],
            "filesScanned": 0,
            "hits": 0,
            "truncated": False,
        }
    if not root.exists():
        return {
            "ok": False,
            "reason": "工作区不存在",
            "query": query,
            "regex": bool(regex),
            "files": [],
            "filesScanned": 0,
            "hits": 0,
            "truncated": False,
        }

    context_lines = max(0, min(int(context_lines), 5))
    max_results = max(1, min(int(max_results), 2_000))
    targets = [root] if root.is_file() else list(iter_files(root, max_files=max_files))

    files_out: list[dict[str, Any]] = []
    files_scanned = 0
    hits_total = 0
    truncated = False

    for path in targets:
        if hits_total >= max_results:
            truncated = True
            break
        rel = _rel_path(root, path)
        if glob and not fnmatch.fnmatch(rel, glob) and not fnmatch.fnmatch(path.name, glob):
            continue
        if looks_binary(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files_scanned += 1
        lines = text.split("\n")
        file_hits: list[dict[str, Any]] = []
        stop_file = False
        for index, line in enumerate(lines):
            # 一行可能有多处命中：按 finditer 逐条记，列号才对得上「下一个」。
            for match in pattern.finditer(line):
                if len(file_hits) >= MAX_FILE_HITS or hits_total >= max_results:
                    truncated = True
                    stop_file = True
                    break
                lo = max(0, index - context_lines)
                hi = min(len(lines), index + 1 + context_lines)
                file_hits.append(
                    {
                        "line": index + 1,
                        "column": match.start() + 1,
                        "text": line[:MAX_LINE_CHARS],
                        "match": match.group(0)[:MAX_LINE_CHARS],
                        "before": [lines[i][:MAX_LINE_CHARS] for i in range(lo, index)],
                        "after": [lines[i][:MAX_LINE_CHARS] for i in range(index + 1, hi)],
                    }
                )
                hits_total += 1
            if stop_file:
                break
        if file_hits:
            files_out.append({"path": rel, "hits": file_hits})

    if hits_total >= max_results:
        truncated = True
    return {
        "ok": True,
        "query": query,
        "regex": bool(regex),
        "files": files_out,
        "filesScanned": files_scanned,
        "hits": hits_total,
        "truncated": truncated,
    }


def _replace_failure(reason: str, rel: str) -> dict[str, Any]:
    return {
        "ok": False,
        "path": rel,
        "changed": False,
        "hits": 0,
        "added": 0,
        "removed": 0,
        "diff": "",
        "oldText": "",
        "newText": "",
        "reason": reason,
    }


def plan_replace(
    root: Path,
    rel: str,
    query: str,
    replacement: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """重新读盘、重新匹配，算出一个文件的替换计划。**不落盘**。"""
    root = Path(root)
    rel = str(rel or "").replace("\\", "/").strip()
    if not rel:
        return _replace_failure("路径不能为空", rel)

    target = Path(rel)
    if target.is_absolute() or ".." in target.parts:
        return _replace_failure("路径必须位于工作区内", rel)
    abs_path = root / target
    try:
        abs_path.resolve().relative_to(root.resolve())
    except ValueError:
        return _replace_failure("路径必须位于工作区内", rel)

    if not abs_path.exists():
        return _replace_failure("文件不存在", rel)
    if not abs_path.is_file():
        return _replace_failure("不是普通文件", rel)
    try:
        if abs_path.stat().st_size > MAX_SCAN_BYTES:
            return _replace_failure(
                f"文件超过 {MAX_SCAN_BYTES // (1024 * 1024)} MiB 上限，已跳过", rel
            )
    except OSError as exc:
        return _replace_failure(f"读取文件失败：{exc}", rel)
    if looks_binary(abs_path):
        return _replace_failure("二进制文件不支持替换", rel)

    pattern, reason = compile_query(query, regex, case_sensitive)
    if pattern is None:
        return _replace_failure(reason, rel)

    try:
        doc = TextDoc.load(abs_path)
    except Exception as exc:  # noqa: BLE001 — 读盘失败如实回原因，不中断整批预检
        return _replace_failure(f"读取文件失败：{exc}", rel)

    new_text, hits = _replace_with(pattern, doc.text, replacement)
    if hits == 0:
        return _replace_failure("未命中查询词", rel)

    diff, added, removed = _diff(doc.text, new_text, rel)
    return {
        "ok": True,
        "path": rel,
        "changed": doc.text != new_text,
        "hits": hits,
        "added": added,
        "removed": removed,
        "diff": diff,
        "oldText": doc.text,
        "newText": new_text,
        "reason": "",
    }


__all__ = [
    "MAX_FILE_HITS",
    "MAX_LINE_CHARS",
    "apply_replace_text",
    "compile_query",
    "plan_replace",
    "search_text",
]
