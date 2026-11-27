"""代码导航的本地纯函数（M25）：快速打开与本地符号扫描降级。

两件事都只读、有界、零第三方依赖：

- `quick_open`：按工作区相对路径做子序列模糊匹配，供 Ctrl+P 使用；
- `scan_symbols`：语言服务器不支持 `workspace/symbol` 时，用既有的
  `tools.symbols.scan_file` 做一次有界扫描，结果明确标注降级。

本模块不写盘、不发事件、不起子进程；上限由调用方传入。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_core.tools.base import MAX_SCAN_BYTES
from agent_core.tools.search import iter_files, looks_binary_bytes
from agent_core.tools.symbols import scan_file, supports

# 与 `tools/symbols.py` 的 kind 常量保持一致（type / func）。
_KIND_LABELS = {"type": "类型", "func": "函数"}


def fuzzy_score(query: str, path: str) -> int | None:
    """路径模糊匹配。命中返回分数（越大越靠前），不命中返回 None。

    评分顺序：文件名精确 > 文件名前缀 > 文件名包含 > 路径段前缀 > 连续命中 >
    子序列；同分时由调用方按路径升序稳定排序。大小写不敏感。
    """
    needle = query.strip().lower()
    if not needle:
        return 0
    haystack = path.replace("\\", "/").lower()
    positions: list[int] = []
    cursor = 0
    for char in needle:
        found = haystack.find(char, cursor)
        if found < 0:
            return None
        positions.append(found)
        cursor = found + 1

    basename = haystack.rsplit("/", 1)[-1]
    segments = haystack.split("/")
    score = 0
    if basename == needle:
        score += 1200
    elif basename.startswith(needle):
        score += 1000
    elif needle in basename:
        score += 600
    elif any(seg.startswith(needle) for seg in segments):
        score += 300

    # 最长连续命中：`app` 打 `app.js` 应比 `a_p_p.py` 更靠前。
    best_run = 1
    run = 1
    for previous, current in zip(positions, positions[1:]):
        if current == previous + 1:
            run += 1
            best_run = max(best_run, run)
        else:
            run = 1
    score += best_run * 40

    # 命中越靠前、路径越短，优先级略高；避免 20000 文件里同分乱序。
    score += max(0, 200 - positions[0])
    score += max(0, 100 - len(haystack) // 2)
    return score


def quick_open(
    root: Path,
    query: str,
    *,
    limit: int = 200,
    max_files: int = 20000,
) -> dict[str, Any]:
    """列出匹配的工作区相对路径（本机 only）。

    空查询返回按路径字典序的前 `limit` 条，保证界面首次打开是稳定结果。
    `scanned` 是实际遍历到的文件数；`truncated` 在「扫描触顶」或
    「匹配数超过 limit」时为真，不静默丢数据。
    """
    limit = max(1, int(limit))
    max_files = max(1, int(max_files))
    root_resolved = root.resolve()
    scored: list[tuple[int, str]] = []
    scanned = 0
    scan_hit_cap = False

    for path in iter_files(root_resolved, max_files=max_files):
        scanned += 1
        try:
            rel = path.relative_to(root_resolved)
        except ValueError:
            continue
        rel_text = str(rel).replace("\\", "/")
        score = fuzzy_score(query, rel_text)
        if score is None:
            continue
        scored.append((score, rel_text))

    scan_hit_cap = scanned >= max_files
    if query.strip():
        scored.sort(key=lambda item: (-item[0], item[1]))
    else:
        scored.sort(key=lambda item: item[1])

    files = [
        {"path": rel, "score": score} for score, rel in scored[:limit]
    ]
    return {
        "files": files,
        "scanned": scanned,
        "truncated": scan_hit_cap or len(scored) > limit,
    }


def scan_symbols(
    root: Path,
    query: str,
    *,
    limit: int = 500,
    max_files: int = 2000,
) -> dict[str, Any]:
    """本地符号扫描降级（LSP 未声明 `workspaceSymbolProvider` 时用）。

    只读 `tools.symbols` 支持的后缀；单文件超过 2 MiB 或含 NUL 跳过。
    返回的 `degraded` 由调用方决定是否透传，本函数只负责数据。
    """
    limit = max(1, int(limit))
    max_files = max(1, int(max_files))
    root_resolved = root.resolve()
    needle = query.strip().lower()
    symbols: list[dict[str, Any]] = []
    scanned = 0
    truncated = False

    for path in iter_files(root_resolved, max_files=max_files):
        if not supports(path.suffix):
            continue
        try:
            if not path.is_file():
                continue
            with path.open("rb") as handle:
                data = handle.read(MAX_SCAN_BYTES + 1)
        except OSError:
            continue
        scanned += 1
        if looks_binary_bytes(data):
            continue
        try:
            rel = path.relative_to(root_resolved)
        except ValueError:
            continue
        rel_text = str(rel).replace("\\", "/")
        text = data.decode("utf-8", errors="replace")
        for symbol in scan_file(path, text).symbols:
            if needle and needle not in symbol.name.lower():
                continue
            symbols.append(
                {
                    "name": symbol.name,
                    "kind": symbol.kind,
                    "kindLabel": _KIND_LABELS.get(symbol.kind, "符号"),
                    "path": rel_text,
                    "line": max(0, int(symbol.line) - 1),
                    "column": max(0, int(symbol.indent)),
                }
            )
            if len(symbols) > limit:
                truncated = True
                break
        if truncated:
            break

    symbols.sort(key=lambda row: (row["path"], row["line"], row["name"]))
    return {
        "symbols": symbols[:limit],
        "scanned": scanned,
        "truncated": truncated or scanned >= max_files,
    }
