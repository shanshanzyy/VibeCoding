"""远端工作区的搜索与替换计划（M24 / ADR-053）。

与 `agent_core/search.py`（M23，本机）的分工：

    grep / 远端 python 只负责**筛候选**
    → 本机逐候选读回，用同一份 `compile_query` 复核并生成命中行/列号/上下文

这样远端结果形状与本地逐字段一致（仅多 `connection`），也不会把 grep 的
输出格式差异带进界面。本模块是纯计算：搜索与预览**不写远端、不发事件**；
真正落盘由宿主 `Session` 负责（留底 → 写 → 回读 → 台账 → 审计）。

为什么候选发现有两种实现：
    - 字面量：`grep -rlF` 与 Python 的 `re.escape` 语义完全一致，且最快；
    - 正则：POSIX `grep -E` 与 Python `re` 并不等价（`\\d`、`\\b`、前后瞻等），
      拿它当前置筛选会漏文件。远端有 python3 时就用 `re` 精确筛；
      没有时才退回 `grep -E`，并在响应里带 `degraded` 如实说明可能漏检。
"""

from __future__ import annotations

import fnmatch
import hashlib
import posixpath
from typing import Any

from .errors import RemoteError


def _core() -> Any:
    """延迟导入：`agent_core.search` 会拉起 `tools`，避免 import 期成环。"""
    from .. import search as core

    return core


def _max_scan_bytes() -> int:
    from ..tools.base import MAX_SCAN_BYTES

    return MAX_SCAN_BYTES


def _failure(reason: str, query: str, regex: bool, connection: str) -> dict[str, Any]:
    """与本机 `search_text` 失败结构逐字段同形，只多 `connection`。"""
    return {
        "ok": False,
        "reason": reason,
        "query": query,
        "regex": bool(regex),
        "files": [],
        "filesScanned": 0,
        "hits": 0,
        "truncated": False,
        "connection": connection,
    }


def _to_rel(workspace: Any, item: str) -> str:
    """把候选路径收敛成工作区相对路径；越界或空值一律丢弃。"""
    text = str(item or "").strip()
    if not text:
        return ""
    try:
        if text.startswith("/"):
            return workspace.guard.relative(text)
        return workspace.guard.relative(workspace.guard.check_read(text))
    except Exception:  # noqa: BLE001 — 候选越界只可能来自异常软链，丢弃即可
        return ""


def _read_for_search(workspace: Any, rel: str) -> Any:
    """读一个候选文件；读失败/超上限与本地「OSError 跳过」同一口径。"""
    try:
        return workspace.read(rel, max_bytes=_max_scan_bytes())
    except (RemoteError, OSError):
        return None


def search_workspace(
    workspace: Any,
    query: str,
    *,
    glob: str = "",
    regex: bool = False,
    case_sensitive: bool = False,
    context_lines: int = 2,
    max_results: int = 200,
    max_candidates: int = 2000,
) -> dict[str, Any]:
    """在远端工作区内跨文件检索，结果按文件分组。只读。"""
    core = _core()
    connection = workspace.conn.name
    pattern, reason = core.compile_query(query, regex, case_sensitive)
    if pattern is None:
        return _failure(reason, query, regex, connection)

    context_lines = max(0, min(int(context_lines), 5))
    max_results = max(1, min(int(max_results), 2_000))
    max_candidates = max(1, int(max_candidates))

    caps = workspace.capabilities()
    degraded = ""
    if regex and getattr(caps, "has_python", False):
        candidates = workspace.transport.python_search(
            query,
            path=workspace.guard.root_resolved,
            ignore_case=not case_sensitive,
            max_files=max_candidates,
        )
    else:
        candidates = workspace.transport.grep_files(
            query,
            path=workspace.guard.root_resolved,
            fixed=not regex,
            ignore_case=not case_sensitive,
            max_files=max_candidates,
        )
        if regex:
            degraded = "grep-e"

    from ..tools.search import looks_binary_bytes

    files_out: list[dict[str, Any]] = []
    files_scanned = 0
    hits_total = 0
    truncated = len(candidates) >= max_candidates

    for item in candidates:
        if hits_total >= max_results:
            truncated = True
            break
        rel = _to_rel(workspace, item)
        if not rel:
            continue
        if (
            glob
            and not fnmatch.fnmatch(rel, glob)
            and not fnmatch.fnmatch(posixpath.basename(rel), glob)
        ):
            continue
        read_result = _read_for_search(workspace, rel)
        if read_result is None or looks_binary_bytes(read_result.data):
            continue
        files_scanned += 1
        lines = read_result.text.split("\n")
        file_hits: list[dict[str, Any]] = []
        stop_file = False
        for index, line in enumerate(lines):
            # 一行可能有多处命中：按 finditer 逐条记，列号才对得上「下一个」。
            for match in pattern.finditer(line):
                if len(file_hits) >= core.MAX_FILE_HITS or hits_total >= max_results:
                    truncated = True
                    stop_file = True
                    break
                lo = max(0, index - context_lines)
                hi = min(len(lines), index + 1 + context_lines)
                file_hits.append(
                    {
                        "line": index + 1,
                        "column": match.start() + 1,
                        "text": line[: core.MAX_LINE_CHARS],
                        "match": match.group(0)[: core.MAX_LINE_CHARS],
                        "before": [
                            lines[i][: core.MAX_LINE_CHARS] for i in range(lo, index)
                        ],
                        "after": [
                            lines[i][: core.MAX_LINE_CHARS]
                            for i in range(index + 1, hi)
                        ],
                    }
                )
                hits_total += 1
            if stop_file:
                break
        if file_hits:
            files_out.append({"path": rel, "hits": file_hits})

    if hits_total >= max_results:
        truncated = True
    payload: dict[str, Any] = {
        "ok": True,
        "query": query,
        "regex": bool(regex),
        "files": files_out,
        "filesScanned": files_scanned,
        "hits": hits_total,
        "truncated": truncated,
        "connection": connection,
    }
    if degraded:
        payload["degraded"] = degraded
    return payload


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


def plan_remote_replace(
    workspace: Any,
    rel: str,
    query: str,
    replacement: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """重新读远端文件、重新匹配，算出一个文件的替换计划。**不落盘**。

    返回里额外带 `oldBytes` / `digest` / `encoding` / `had_bom` / `newline` /
    `trailingNewline`，供宿主的留底与保真写回使用；预览会把这些字段裁掉，
    只把 path/hits/added/removed/diff 回给界面。
    """
    core = _core()
    from ..edit.patcher import _diff
    from ..tools.search import looks_binary_bytes

    rel = str(rel or "").replace("\\", "/").strip()
    if not rel:
        return _replace_failure("路径不能为空", rel)

    # 越界直接抛 SandboxViolation（403），不在这里吞掉。
    abs_path = workspace.guard.check_write(rel)
    rel_path = workspace.guard.relative(abs_path)
    try:
        read_result = workspace.read(rel_path, max_bytes=_max_scan_bytes())
    except RemoteError as exc:
        return _replace_failure(f"读取文件失败：{exc}", rel_path)
    except OSError as exc:
        return _replace_failure(f"读取文件失败：{exc}", rel_path)

    if looks_binary_bytes(read_result.data):
        return _replace_failure("二进制文件不支持替换", rel_path)

    pattern, reason = core.compile_query(query, regex, case_sensitive)
    if pattern is None:
        return _replace_failure(reason, rel_path)

    new_text, hits = core.apply_replace_text(
        read_result.text,
        query,
        replacement,
        regex=regex,
        case_sensitive=case_sensitive,
    )
    if hits == 0:
        return _replace_failure("未命中查询词", rel_path)

    diff, added, removed = _diff(read_result.text, new_text, rel_path)
    return {
        "ok": True,
        "path": rel_path,
        "changed": read_result.text != new_text,
        "hits": hits,
        "added": added,
        "removed": removed,
        "diff": diff,
        "oldText": read_result.text,
        "newText": new_text,
        "oldBytes": read_result.data,
        "digest": hashlib.sha256(read_result.data).hexdigest()[:16],
        "encoding": read_result.encoding,
        "had_bom": read_result.had_bom,
        "newline": read_result.newline,
        "trailingNewline": read_result.trailing_newline,
        "reason": "",
    }


__all__ = ["plan_remote_replace", "search_workspace"]
