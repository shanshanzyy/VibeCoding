#!/usr/bin/env python3
"""零第三方依赖守卫（M35-H4）。

扫描仓库里所有 Python import 与桌面端 `package.json`：

- Python 只允许标准库 + 本仓库第一方模块（按文件名/目录名动态推导）；
- `apps/desktop` 只允许 `electron` / `electron-builder` 两个 npm 包。

`OPTIONAL_IMPORTS` 是唯一的白名单：只登记「find_spec 命中后才在 try 内导入、
缺失时自动降级」的可选加速器；新增任何一项都要在评审中单独说明。

脚本本身只用标准库。发现违规即逐条打印并以退出码 1 结束，CI 直接变红。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

# Node 侧只保留 Electron 壳：构建与打包工具之外一律不允许。
NODE_ALLOWED = frozenset({"electron", "electron-builder"})
# 唯一的 Python 可选依赖白名单（见模块文档）。
OPTIONAL_IMPORTS = frozenset({"tiktoken"})
SKIP_DIRS = frozenset({"__pycache__", ".venv", "node_modules", ".git", ".mypy_cache"})
SCAN_BASES = ("packages", "apps/server", "scripts")


def _display(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _skipped(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _iter_python_files(root: Path):
    """遍历需要守卫的 Python 文件：packages/*、apps/server、scripts。"""
    for name in SCAN_BASES:
        base = root / name
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if not _skipped(path):
                yield path


def _first_party_names(root: Path) -> set[str]:
    """全仓第一方模块名：任何本地目录名或 .py 文件名都算（不是第三方）。"""
    names: set[str] = set()
    for name in SCAN_BASES:
        base = root / name
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if _skipped(path):
                continue
            if path.is_dir():
                names.add(path.name)
            elif path.suffix == ".py":
                names.add(path.stem)
    return names


def check_python_imports(root: Path) -> list[str]:
    """返回所有越界的 Python import（相对 import 不参与判定）。"""
    allowed = set(sys.stdlib_module_names) | {"__future__"} | OPTIONAL_IMPORTS
    local = _first_party_names(root)
    problems: list[str] = []
    for path in _iter_python_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            problems.append(f"{_display(path, root)}: 无法解析（{exc}）")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # 包内相对 import，天然是第一方
                    continue
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                top = module.split(".")[0]
                if not top or top in allowed or top in local:
                    continue
                problems.append(
                    f"{_display(path, root)}:{node.lineno} 新增第三方依赖 '{module}'"
                )
    return problems


def check_node_dependencies(root: Path) -> list[str]:
    """检查桌面端 package.json：只允许 Electron 壳所需依赖。"""
    package = root / "apps" / "desktop" / "package.json"
    if not package.is_file():
        return []
    try:
        data = json.loads(package.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{_display(package, root)}: 无法解析（{exc}）"]
    problems: list[str] = []
    for section in (
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ):
        for name in data.get(section) or {}:
            if name not in NODE_ALLOWED:
                problems.append(
                    f"{_display(package, root)}: {section} 新增第三方依赖 '{name}'"
                )
    return problems


def check_repository(root: Path) -> list[str]:
    """汇总整仓违规项；空列表表示通过。"""
    return check_python_imports(root) + check_node_dependencies(root)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]).resolve() if argv else Path(__file__).resolve().parents[1]
    problems = check_repository(root)
    if problems:
        print('零依赖守卫未通过：')
        for item in problems:
            print(f'  - {item}')
        print(
            '本项目只允许 Python 标准库 + 本仓库第一方模块；'
            'apps/desktop 只允许 electron / electron-builder。'
        )
        return 1
    count = len(list(_iter_python_files(root)))
    print(
        f'零依赖守卫通过：{count} 个 Python 文件只引用标准库/第一方模块，'
        '桌面端依赖仅 electron / electron-builder。'
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
