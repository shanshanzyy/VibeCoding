"""Git 集成（P0-C）：只读地读出仓库状态、diff、分支与冲突。

## 为什么是 subprocess 而不是 GitPython

核心链路零强制依赖（`pyproject.toml` 的 `dependencies` 保持 `[]`），而 git 本身
就是装在机器上的外部命令 —— 引一个 Python 包只为了调它，等于白加一个依赖。
这里用固定 argv 的 `subprocess` 直接调，零依赖且行为与用户在终端里看到的一致。

## 三条必须做对的细节

1. **固定 argv + `shell=False`。** ref / path 可能来自模型或前端，任何形式的
   字符串拼接都会变成注入面（`; rm -rf` 之类）。argv 数组从根上消除它。
2. **`scrub_env()` 脱敏。** 与 `tools/shell.py` 同一口径：剥离 TOKEN/SECRET 等
   变量，避免 git 的钩子或 `credential.helper` 把宿主机凭据带进输出。
3. **非仓库一律返回 `{"available": False, "reason": ...}`，绝不抛异常。**
   调用方（工具 / HTTP 端点 / 界面面板）拿到它就展示「不是 git 仓库」，
   而不是让整个界面因为一个预期内的状态炸掉。

## 为什么不用 `-z`

`-z`（NUL 分隔）对畸形路径更稳，但所有字段都变成机器形态，可读性差一大截；
这里的产出**就是要给人看**（面板、模型），所以用 `-c core.quotePath=false`
关掉路径转义，让中文路径原样输出。
"""

from __future__ import annotations

import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .tools.shell import scrub_env

# 单条 git 命令的超时。只读子命令在正常仓库里都在百毫秒级；
# 20 秒还没回来通常意味着索引损坏或网络远端（后续可能引入网络子命令）。
_TIMEOUT = 20

# diff 正文上限。超大 diff 塞进事件流会拖垮界面，也会把模型上下文冲掉。
_MAX_OUTPUT = 400_000

# 空树对象的固定 hash（git 的「什么都没有」状态）。
# 仓库还没有任何提交（unborn HEAD）时，`git diff HEAD` 直接报
# "ambiguous argument 'HEAD'"；用空树当基准，就能把「全部内容都是新的」表达出来。
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# porcelain v1 里的冲突码。这七种都表示「这个文件处在未解决的合并冲突中」，
# 与普通的 M/D 有本质区别 —— 界面上要单独标红。
_CONFLICT_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


def _git(
    root: Path, argv: Iterable[str], timeout: int = _TIMEOUT
) -> tuple[bool, str, str, str]:
    """跑一条 git 子命令。返回 `(ok, stdout, stderr, reason)`，永不抛异常。"""
    try:
        proc = subprocess.run(  # noqa: S603 — argv 数组 + shell=False，无注入面
            ["git", *argv],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=scrub_env(),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except FileNotFoundError:
        return False, "", "", "未找到 git 可执行文件（未安装或不在 PATH 中）"
    except subprocess.TimeoutExpired:
        return False, "", "", f"git 命令超过 {timeout} 秒未返回"
    except OSError as exc:
        return False, "", "", f"git 启动失败：{exc}"

    if proc.returncode != 0:
        lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
        return False, proc.stdout or "", proc.stderr or "", (lines[0] if lines else f"git 退出码 {proc.returncode}")
    return True, proc.stdout or "", proc.stderr or "", ""


def _repo_reason(root: Path) -> str:
    """空串 = 是 git 仓库；非空 = 不是，且这句话可以直接展示给用户。"""
    if not root.is_dir():
        return f"工作区路径不是目录：{root}"
    ok, out, _, reason = _git(root, ["rev-parse", "--is-inside-work-tree"])
    if ok and out.strip() == "true":
        return ""
    return reason or "当前工作区不是 git 仓库"


def is_repo(root: str | Path) -> bool:
    return _repo_reason(Path(root)) == ""


def _unavailable(reason: str, **extra: Any) -> dict[str, Any]:
    return {"available": False, "reason": reason, **extra}


def _int(text: str) -> int:
    try:
        return int(text.strip())
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------- 状态
def _parse_branch(line: str) -> dict[str, Any]:
    """解析 `## ` 那一行。

    会遇到的形态：
        ## main
        ## main...origin/main [ahead 1, behind 2]
        ## main...origin/main [gone]
        ## HEAD (no branch)            ← 分离头指针
        ## No commits yet on main      ← 仓库还没有任何提交
    """
    body = line[3:].strip() if line.startswith("## ") else line.strip()
    info: dict[str, Any] = {
        "branch": body,
        "upstream": "",
        "ahead": 0,
        "behind": 0,
        "detached": False,
        "unborn": False,
    }

    if body.startswith("No commits yet on "):
        info["unborn"] = True
        info["branch"] = body[len("No commits yet on ") :].strip()
        return info
    if body.startswith("HEAD (no branch)") or body == "HEAD":
        info["detached"] = True
        info["branch"] = "HEAD"
        return info
    if "..." not in body:
        return info

    local, rest = body.split("...", 1)
    info["branch"] = local.strip()
    # `[ahead 1, behind 2]` 挂在上游名后面
    if rest.endswith("]") and " [" in rest:
        rest, tail = rest.rsplit(" [", 1)
        for part in tail.rstrip("]").split(","):
            part = part.strip()
            if part.startswith("ahead "):
                info["ahead"] = _int(part[len("ahead ") :])
            elif part.startswith("behind "):
                info["behind"] = _int(part[len("behind ") :])
    info["upstream"] = rest.strip()
    return info


def status(root: str | Path) -> dict[str, Any]:
    """分支 + 改动清单（`git status --porcelain=v1 -b`）。

    条目形状 `{path, index, worktree, status, conflicted, orig}`：
    `orig` 只在重命名/复制时有值（porcelain 的 `R  old -> new` 形态）。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    ok, out, _, err = _git(root, ["-c", "core.quotePath=false", "status", "--porcelain=v1", "-b"])
    if not ok:
        return _unavailable(err)

    info: dict[str, Any] = {"branch": "", "upstream": "", "ahead": 0, "behind": 0,
                            "detached": False, "unborn": False}
    entries: list[dict[str, Any]] = []
    for line in out.splitlines():
        if line.startswith("## "):
            info = _parse_branch(line)
            continue
        if len(line) < 4:
            continue
        index_code, worktree_code, body = line[0], line[1], line[3:]
        orig = ""
        path = body
        if " -> " in body:  # 重命名/复制：porcelain 给「旧 -> 新」
            orig, path = body.split(" -> ", 1)
        conflicted = (index_code + worktree_code) in _CONFLICT_CODES
        if conflicted:
            # 冲突码（UU/AA/DD…）本身才是信息 —— 单取一位会退化成 "U"，
            # 界面按它着色、模型按它判断「这里还没解决」都会失准。
            code = index_code + worktree_code
        elif index_code == "?" and worktree_code == "?":
            code = "??"
        elif worktree_code not in (" ", "?"):
            # worktree 状态优先：它才是「现在磁盘上是什么样」
            code = worktree_code
        elif index_code != " ":
            code = index_code
        else:
            code = worktree_code
        entries.append(
            {
                "path": path,
                "index": index_code,
                "worktree": worktree_code,
                "status": code,
                "conflicted": conflicted,
                "orig": orig,
            }
        )

    conflicts = [item["path"] for item in entries if item["conflicted"]]
    return {
        "available": True,
        **info,
        "clean": not entries,
        "entries": entries,
        "conflicts": conflicts,
        "counts": {
            "changed": len(entries),
            "untracked": sum(1 for item in entries if item["status"] == "??"),
            "conflicts": len(conflicts),
        },
    }


def unmerged(root: str | Path) -> list[str]:
    """冲突文件清单（`git diff --diff-filter=U`）。非仓库返回空列表。"""
    root = Path(root)
    if _repo_reason(root):
        return []
    ok, out, _, _ = _git(root, ["-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U"])
    if not ok:
        return []
    return [line for line in out.splitlines() if line.strip()]


# --------------------------------------------------------------------------- 冲突（M21）
_CONFLICT_CHOICES = frozenset({"ours", "theirs", "both"})


def _marker_kind(line: str) -> str:
    """判断一行是不是冲突标记，返回 start/base/sep/end 或空串。

    与 git 自身口径一致：只认**行首**标记；`=======` 必须是整行七个等号
    （允许尾随空格），避免把 Markdown 的八等号分隔线误判成冲突。
    """
    body = line.rstrip("\r\n")
    if body.startswith("<<<<<<<"):
        return "start"
    if body.startswith("|||||||"):
        return "base"
    if body.startswith(">>>>>>>"):
        return "end"
    if body == "=======" or body.startswith("======= "):
        return "sep"
    return ""


def _marker_label(line: str, width: int = 7) -> str:
    return line.rstrip("\r\n")[width:].strip()


def _hard_markers(text: str) -> int:
    """统计不依赖成对结构的硬标记（start/base/end），用于解析失败时的保守计数。"""
    return sum(1 for line in text.splitlines() if _marker_kind(line) in ("start", "base", "end"))


def parse_conflict_markers(text: str) -> dict[str, Any]:
    """把冲突文件拆成块。支持普通合并标记与 diff3（额外 `|||||||` 基准段）。

    返回 `{ok, blocks, markers, reason}`。任何未闭合、嵌套、孤立标记都回
    `ok:false` —— 不猜、不自动修补，由界面引导用户手动解决。
    """
    lines = text.splitlines(keepends=True)
    blocks: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        kind = _marker_kind(lines[index])
        if kind != "start":
            if kind in ("base", "sep", "end"):
                return {
                    "ok": False,
                    "blocks": blocks,
                    "markers": _hard_markers(text),
                    "reason": f"第 {index + 1} 行出现孤立的冲突标记",
                }
            index += 1
            continue

        start_index = index
        start_line = index + 1
        ours_label = _marker_label(lines[index])
        ours: list[str] = []
        base: list[str] = []
        theirs: list[str] = []
        section = "ours"
        seen_base = False
        seen_sep = False
        base_label = ""
        theirs_label = ""
        index += 1
        end_index = -1
        while index < len(lines):
            kind = _marker_kind(lines[index])
            if kind == "start":
                return {
                    "ok": False,
                    "blocks": blocks,
                    "markers": _hard_markers(text),
                    "reason": f"第 {index + 1} 行出现嵌套冲突标记（上一块从第 {start_line} 行开始）",
                }
            if kind == "base" and section == "ours" and not seen_base:
                seen_base = True
                section = "base"
                base_label = _marker_label(lines[index])
                index += 1
                continue
            if kind == "sep" and section in ("ours", "base") and not seen_sep:
                seen_sep = True
                section = "theirs"
                index += 1
                continue
            if kind == "end":
                if not seen_sep:
                    return {
                        "ok": False,
                        "blocks": blocks,
                        "markers": _hard_markers(text),
                        "reason": f"第 {start_line} 行开始的冲突块缺少分隔线",
                    }
                end_index = index
                theirs_label = _marker_label(lines[index])
                break
            if section == "ours":
                ours.append(lines[index])
            elif section == "base":
                base.append(lines[index])
            else:
                theirs.append(lines[index])
            index += 1

        if end_index < 0:
            return {
                "ok": False,
                "blocks": blocks,
                "markers": _hard_markers(text),
                "reason": f"第 {start_line} 行开始的冲突块未闭合",
            }

        blocks.append(
            {
                "index": len(blocks),
                "startIndex": start_index,
                "endIndex": end_index,
                "startLine": start_line,
                "endLine": end_index + 1,
                "ours": "".join(ours),
                "theirs": "".join(theirs),
                "base": "".join(base),
                "oursLabel": ours_label,
                "theirsLabel": theirs_label,
                "baseLabel": base_label,
                "hasBase": seen_base,
                "oursLines": len(ours),
                "theirsLines": len(theirs),
                "baseLines": len(base),
                "markersComplete": True,
            }
        )
        index = end_index + 1

    markers = sum(3 + (1 if block["hasBase"] else 0) for block in blocks)
    return {"ok": True, "blocks": blocks, "markers": markers, "reason": ""}


def markers_left(text: str) -> int:
    """还有多少处冲突标记（供「标记已解决」前置校验）。

    解析成功时按完整块的标记行数计；解析失败时保守统计 start/base/end，
    宁可拦住一次「看起来干净但结构残缺」的文件，也不放行未解决的冲突。
    """
    parsed = parse_conflict_markers(text)
    if parsed.get("ok"):
        return int(parsed.get("markers") or 0)
    return _hard_markers(text)


def _join_sections(left: str, right: str) -> str:
    """拼接两段文本；任一侧不以换行结尾时补一个，避免把两行粘成一行。"""
    if not left:
        return right
    if not right:
        return left
    if not left.endswith(("\n", "\r")):
        left += "\n"
    return left + right


def resolve_conflict_text(text: str, choices: Iterable[str]) -> dict[str, Any]:
    """按每块的 ours/theirs/both 选择重组文本。**只算不写**。"""
    if not isinstance(choices, (list, tuple)):
        return {"ok": False, "reason": "choices 必须是数组"}
    picked = list(choices)
    parsed = parse_conflict_markers(text)
    if not parsed.get("ok"):
        return {"ok": False, "reason": parsed.get("reason") or "冲突标记无法解析"}
    blocks = parsed.get("blocks") or []
    if not blocks:
        return {"ok": False, "reason": "未找到可解决的冲突块"}
    if len(picked) != len(blocks):
        return {
            "ok": False,
            "reason": f"需要 {len(blocks)} 个选择，实际收到 {len(picked)} 个",
        }

    normalized: list[str] = []
    for offset, choice in enumerate(picked):
        value = str(choice or "").strip().lower()
        if value not in _CONFLICT_CHOICES:
            return {"ok": False, "reason": f"第 {offset + 1} 个选择非法：{choice!r}"}
        normalized.append(value)

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    cursor = 0
    counts = {"ours": 0, "theirs": 0, "both": 0}
    for block, choice in zip(blocks, normalized):
        out.extend(lines[cursor : block["startIndex"]])
        if choice == "ours":
            out.append(block["ours"])
        elif choice == "theirs":
            out.append(block["theirs"])
        else:
            out.append(_join_sections(block["ours"], block["theirs"]))
        counts[choice] += 1
        cursor = block["endIndex"] + 1
    out.extend(lines[cursor:])
    new_text = "".join(out)

    left = markers_left(new_text)
    if left:
        return {
            "ok": False,
            "reason": f"重组后仍有 {left} 处冲突标记，未写入",
            "markers": left,
        }
    return {"ok": True, "text": new_text, "counts": counts, "blocks": len(blocks)}


def _stages(root: Path, rel: str) -> dict[str, bool]:
    """冲突三方在索引里的存在性（base=1 / ours=2 / theirs=3）。"""
    ok, out, _, _ = _git(
        root, ["-c", "core.quotePath=false", "ls-files", "-u", "--", rel]
    )
    found: set[int] = set()
    if ok:
        for line in out.splitlines():
            meta = line.split("\t", 1)[0].split()
            if len(meta) >= 3:
                try:
                    found.add(int(meta[2]))
                except ValueError:
                    continue
    return {"base": 1 in found, "ours": 2 in found, "theirs": 3 in found}


def _operation(root: Path) -> str:
    """当前进行中的合并类操作：merge / rebase / cherry-pick / revert / 空。"""
    markers = (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    )
    for marker, label in markers:
        ok, out, _, _ = _git(root, ["rev-parse", "--git-path", marker])
        if not ok or not out.strip():
            continue
        path = Path(out.strip())
        if not path.is_absolute():
            path = root / path
        if path.exists():
            return label
    return ""


def conflict_detail(root: str | Path, rel: str, max_chars: int = 200_000) -> dict[str, Any]:
    """读一个冲突文件并解析成块；二进制 / 删除冲突 / 无标记都如实标不可自动解决。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    rel = str(rel or "").strip()
    if not rel:
        return {"available": True, "solvable": False, "reason": "未指定文件"}

    conflicts = unmerged(root)
    if rel not in conflicts:
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": "该文件当前不在冲突状态",
        }

    abs_path = root / rel
    if not abs_path.is_file():
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": "冲突文件不存在（可能是删除/修改冲突），请手动处理后标记已解决",
            "stages": _stages(root, rel),
            "operation": _operation(root),
        }

    limit = max(4_096, int(max_chars))
    try:
        with abs_path.open("rb") as handle:
            raw = handle.read(limit * 4 + 1)
    except OSError as exc:
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": f"读取冲突文件失败：{exc}",
        }

    if b"\x00" in raw:
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": "二进制冲突无法在界面内自动解决，请在终端处理后标记已解决",
            "binary": True,
            "stages": _stages(root, rel),
            "operation": _operation(root),
        }

    truncated_bytes = len(raw) > limit * 4
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": "冲突文件不是 UTF-8 文本，无法在界面内自动解决",
            "stages": _stages(root, rel),
            "operation": _operation(root),
        }

    truncated = truncated_bytes or len(text) > limit
    if len(text) > limit:
        text = text[:limit]

    parsed = parse_conflict_markers(text)
    stages = _stages(root, rel)
    operation = _operation(root)
    if not parsed.get("ok"):
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": parsed.get("reason") or "冲突标记无法解析，请手动解决",
            "markers": markers_left(text),
            "stages": stages,
            "operation": operation,
            "truncated": truncated,
        }

    blocks = parsed.get("blocks") or []
    if not blocks:
        return {
            "available": True,
            "solvable": False,
            "path": rel,
            "reason": "未找到冲突标记（可能已手动解决，或是删除/二进制冲突）",
            "markers": 0,
            "stages": stages,
            "operation": operation,
            "truncated": truncated,
        }

    return {
        "available": True,
        "solvable": True,
        "path": rel,
        "operation": operation,
        "stages": stages,
        "blocks": blocks,
        "markers": parsed.get("markers") or 0,
        "truncated": truncated,
        "chars": len(text),
    }


# --------------------------------------------------------------------------- diff
def _summarize(diff: str) -> tuple[int, int, int]:
    """数出 (文件数, 新增行, 删除行)。"""

    files = 0
    added = 0
    removed = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+++") or line.startswith("---"):
            continue
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return files, added, removed


def diff(
    root: str | Path,
    ref: str = "HEAD",
    path: str | None = None,
    staged: bool = False,
) -> dict[str, Any]:
    """相对某个基准的 unified diff。

    `staged=True` 时用 `--cached`（暂存区 vs 基准）；`path` 限定单个路径。
    仓库还没有提交时把基准换成**空树**，否则 `git diff HEAD` 会直接报错
    （见 `_EMPTY_TREE` 的说明）。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, ref=ref, staged=staged, path=path or "",
                            diff="", truncated=False, files=0, added=0, removed=0)

    ref = (ref or "HEAD").strip() or "HEAD"
    if ref == "HEAD":
        ok, head, _, _ = _git(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
        if not ok or not head.strip():
            ref = _EMPTY_TREE

    argv = ["-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff"]
    if staged:
        argv.append("--cached")
    argv.append(ref)
    if path:
        argv.extend(["--", path])

    ok, out, _, err = _git(root, argv)
    if not ok:
        return _unavailable(err, ref=ref, staged=staged, path=path or "",
                            diff="", truncated=False, files=0, added=0, removed=0)

    truncated = len(out) > _MAX_OUTPUT
    body = out[:_MAX_OUTPUT] if truncated else out
    files, added, removed = _summarize(body)
    return {
        "available": True,
        "ref": ref,
        "staged": staged,
        "path": path or "",
        "diff": body,
        "truncated": truncated,
        "files": files,
        "added": added,
        "removed": removed,
    }


# --------------------------------------------------------------------------- 分支与日志
def branches(root: str | Path) -> dict[str, Any]:
    """本地与远端分支清单。`current` 是当前分支名（分离头指针时为空）。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, branches=[], current="")
    fmt = "%(refname:short)%09%(objectname:short)%09%(upstream:short)%09%(HEAD)"
    ok, out, _, err = _git(root, ["for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes"])
    if not ok:
        return _unavailable(err, branches=[], current="")

    remotes = _remote_names(root)  # 只查一次，别在循环里逐条起进程
    items: list[dict[str, Any]] = []
    current = ""
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        name, commit, upstream, head = parts[0], parts[1], parts[2], parts[3]
        # refs/remotes 里的 origin/HEAD 是个符号引用，出现在清单里只会让人困惑
        if name.endswith("/HEAD"):
            continue
        is_current = head.strip() == "*"
        if is_current:
            current = name
        head_part = name.split("/", 1)[0]
        items.append(
            {
                "name": name,
                "commit": commit,
                "upstream": upstream,
                "current": is_current,
                "kind": "remote" if "/" in name and head_part in remotes else "local",
            }
        )
    return {"available": True, "branches": items, "current": current}


def _remote_names(root: Path) -> set[str]:
    ok, out, _, _ = _git(root, ["remote"])
    if not ok:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def log(root: str | Path, limit: int = 10) -> dict[str, Any]:
    """最近若干条提交（`%h` + 标题行）。供 commit message 生成时对齐仓库风格。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, commits=[])
    limit = max(1, min(int(limit or 10), 50))
    ok, out, _, err = _git(
        root,
        ["-c", "core.quotePath=false", "log", "--no-color", f"--pretty=format:%h%x09%s", "-n", str(limit)],
    )
    if not ok:
        # 没有提交（unborn HEAD）时 log 会失败 —— 那是空历史，不是错误。
        return {"available": True, "commits": [], "reason": err}
    commits = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        commits.append({"short": parts[0], "subject": parts[1] if len(parts) > 1 else ""})
    return {"available": True, "commits": commits}


# --------------------------------------------------------------------------- 历史与详情（M21）
_HISTORY_FMT = "%H%x1f%h%x1f%an%x1f%ae%x1f%ad%x1f%P%x1f%D%x1f%s"
_SHOW_FMT = "%H%x1f%h%x1f%an%x1f%ae%x1f%ad%x1f%P%x1f%D%x1f%s%x1f%b"


def _refs(value: str) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _parents(value: str) -> list[str]:
    return [item for item in (value or "").split() if item]


def _parse_history(out: str) -> list[dict[str, Any]]:
    """把 `_HISTORY_FMT` 的输出拆成提交列表（字段以 `\\x1f` 分隔）。"""
    commits: list[dict[str, Any]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 7)
        if len(parts) != 8:
            continue
        hash_, short, author, email, date, parents, refs, subject = parts
        commits.append(
            {
                "hash": hash_,
                "short": short,
                "author": author,
                "email": email,
                "date": date,
                "parents": _parents(parents),
                "refs": _refs(refs),
                "subject": subject,
            }
        )
    return commits


def history(
    root: str | Path,
    limit: int = 50,
    skip: int = 0,
    path: str | None = None,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """提交列表（只读）。额外取一条用于判断 `hasMore`，不静默截断分页。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, commits=[])
    if not valid_revision(ref):
        return {
            "available": True,
            "commits": [],
            "limit": limit,
            "skip": skip,
            "nextSkip": skip,
            "hasMore": False,
            "reason": "修订号非法",
        }
    limit = max(1, min(int(limit or 50), 500))
    skip = max(0, int(skip or 0))

    ok, head, _, _ = _git(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    if not ok or not head.strip():
        return {
            "available": True,
            "commits": [],
            "limit": limit,
            "skip": skip,
            "nextSkip": skip,
            "hasMore": False,
            "reason": "仓库还没有任何提交",
        }

    argv = [
        "-c",
        "core.quotePath=false",
        "log",
        "--no-color",
        "--date=iso-strict",
        f"--pretty=format:{_HISTORY_FMT}",
        "-n",
        str(limit + 1),
        "--skip",
        str(skip),
        ref,
    ]
    if path:
        argv.extend(["--", str(path)])
    ok, out, _, err = _git(root, argv)
    if not ok:
        return {
            "available": True,
            "commits": [],
            "limit": limit,
            "skip": skip,
            "nextSkip": skip,
            "hasMore": False,
            "reason": err,
        }

    commits = _parse_history(out)

    has_more = len(commits) > limit
    commits = commits[:limit]
    return {
        "available": True,
        "commits": commits,
        "limit": limit,
        "skip": skip,
        "nextSkip": skip + len(commits),
        "hasMore": has_more,
    }


def _split_rename(text: str) -> tuple[str, str]:
    """解析 numstat 里的重命名路径：`old => new` 或 `dir/{old => new}/file`。"""
    if " => " not in text:
        return "", text
    if "{" in text and "}" in text:
        prefix, rest = text.split("{", 1)
        middle, suffix = rest.split("}", 1)
        old, new = middle.split(" => ", 1)
        return prefix + old + suffix, prefix + new + suffix
    old, new = text.split(" => ", 1)
    return old, new


def show(root: str | Path, ref: str, max_chars: int = 400_000) -> dict[str, Any]:
    """单次提交详情（只读）：元数据 + 文件清单 + 补丁（按字符预算截断）。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    ref = str(ref or "").strip() or "HEAD"
    if not valid_revision(ref):
        return {"available": True, "ok": False, "reason": "修订号非法"}

    ok, head, _, _ = _git(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    if not ok or not head.strip():
        return {"available": True, "ok": False, "reason": "仓库还没有任何提交"}

    ok, out, _, err = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "show",
            "-s",
            "--no-color",
            "--date=iso-strict",
            f"--pretty=format:{_SHOW_FMT}",
            ref,
        ],
    )
    if not ok:
        return {"available": True, "ok": False, "reason": err}
    parts = out.split("\x1f", 8)
    if len(parts) < 8:
        return {"available": True, "ok": False, "reason": "提交信息解析失败"}
    hash_, short, author, email, date, parents, refs, subject = parts[:8]
    body = parts[8] if len(parts) > 8 else ""

    files: list[dict[str, Any]] = []
    ok_ns, name_status, _, _ = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "show",
            "--no-color",
            "--name-status",
            "--format=",
            ref,
        ],
    )
    if ok_ns:
        for line in name_status.splitlines():
            columns = line.split("\t")
            if len(columns) < 2:
                continue
            status = columns[0].strip()
            if status.startswith(("R", "C")) and len(columns) >= 3:
                old_path, path = columns[1], columns[2]
            else:
                old_path, path = "", columns[1]
            files.append(
                {
                    "path": path,
                    "oldPath": old_path,
                    "status": status[:1],
                    "added": 0,
                    "removed": 0,
                    "binary": False,
                }
            )

    counts: dict[str, tuple[str, str]] = {}
    ok_num, numstat, _, _ = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "show",
            "--no-color",
            "--numstat",
            "--format=",
            ref,
        ],
    )
    if ok_num:
        for line in numstat.splitlines():
            columns = line.split("\t")
            if len(columns) < 3:
                continue
            _old, new_path = _split_rename(columns[2])
            counts[new_path] = (columns[0], columns[1])

    total_added = 0
    total_removed = 0
    for item in files:
        pair = counts.get(item["path"]) or (
            counts.get(item["oldPath"]) if item["oldPath"] else None
        )
        if pair:
            added, removed = pair
            item["binary"] = added == "-" or removed == "-"
            item["added"] = 0 if item["binary"] else _int(added)
            item["removed"] = 0 if item["binary"] else _int(removed)
        total_added += item["added"]
        total_removed += item["removed"]

    ok_patch, patch, _, _ = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "show",
            "--no-color",
            "--no-ext-diff",
            "--format=",
            ref,
        ],
    )
    if not ok_patch:
        patch = ""
    limit = max(4_096, int(max_chars))
    truncated = len(patch) > limit
    if truncated:
        patch = patch[:limit]

    return {
        "available": True,
        "ok": True,
        "ref": ref,
        "commit": {
            "hash": hash_,
            "short": short,
            "author": author,
            "email": email,
            "date": date,
            "parents": _parents(parents),
            "refs": _refs(refs),
            "subject": subject,
            "body": body,
        },
        "files": files,
        "patch": patch,
        "truncated": truncated,
        "added": total_added,
        "removed": total_removed,
    }


# ---------------------------------------------------------------- 历史深挖（M22）
# 全部只读：逐行归属 / 文件历史（追改名）/ 修订对比 / 拓扑图。
# ref 一律过 valid_revision，路径由宿主先过 PathGuard；不接收任意 git 选项。
_BLAME_HEAD_RE = re.compile(r"^(\^?[0-9a-f]{40}) (\d+) (\d+)(?: (\d+))?$")


def _author_date(epoch: str, tz: str) -> str:
    """blame 的 `<epoch>` + `<±hhmm>` 转 ISO 8601；解析失败回空串。"""
    try:
        seconds = int(epoch)
    except (TypeError, ValueError):
        return ""
    offset = 0
    match = re.match(r"^([+-])(\d{2})(\d{2})$", (tz or "").strip())
    if match:
        sign = 1 if match.group(1) == "+" else -1
        offset = sign * (int(match.group(2)) * 60 + int(match.group(3)))
    try:
        stamp = datetime.fromtimestamp(seconds, timezone(timedelta(minutes=offset)))
    except (OverflowError, OSError, ValueError):
        return ""
    return stamp.isoformat()


def blame(
    root: str | Path,
    rel: str,
    ref: str = "HEAD",
    max_chars: int = 200_000,
) -> dict[str, Any]:
    """整文件逐行归属（只读）。按完整行累计字符截断，绝不切半行。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, ok=False, lines=[])
    path_text = str(rel or "").strip()
    revision = str(ref or "HEAD").strip() or "HEAD"
    if not path_text:
        return {"available": True, "ok": False, "reason": "path 不能为空", "lines": []}
    if not valid_revision(revision):
        return {"available": True, "ok": False, "reason": "修订号非法", "lines": []}
    limit = max(4_096, int(max_chars))
    ok, out, _stderr, why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "-c",
            "color.ui=false",
            "blame",
            "--line-porcelain",
            revision,
            "--",
            path_text,
        ],
    )
    if not ok:
        return {"available": True, "ok": False, "reason": why, "lines": []}
    # git blame 对二进制不会报错，按输出里的 NUL 判定并如实降级。
    if "\x00" in out:
        return {
            "available": True,
            "ok": False,
            "reason": "二进制文件无法逐行归属",
            "lines": [],
        }

    metas: dict[str, dict[str, str]] = {}
    current = ""
    final_line = 0
    rows: list[dict[str, Any]] = []
    chars = 0
    truncated = False
    for line in out.splitlines():
        head = _BLAME_HEAD_RE.match(line)
        if head:
            current = head.group(1).lstrip("^")
            final_line = int(head.group(3))
            continue
        if line.startswith("\t"):
            code = line[1:]
            if chars + len(code) + 1 > limit:
                truncated = True
                break
            meta = metas.get(current) or {}
            rows.append(
                {
                    "line": final_line,
                    "hash": current,
                    "short": current[:7],
                    "author": meta.get("author", ""),
                    "email": meta.get("email", ""),
                    "date": meta.get("date", ""),
                    "summary": meta.get("summary", ""),
                    "code": code,
                }
            )
            chars += len(code) + 1
            continue
        if line.startswith("author-mail "):
            metas.setdefault(current, {})["email"] = line[12:].strip().strip("<>")
        elif line.startswith("author-time "):
            metas.setdefault(current, {})["epoch"] = line[12:].strip()
        elif line.startswith("author-tz "):
            meta = metas.setdefault(current, {})
            meta["date"] = _author_date(meta.get("epoch", ""), line[10:].strip())
        elif line.startswith("author "):
            metas.setdefault(current, {})["author"] = line[7:].strip()
        elif line.startswith("summary "):
            metas.setdefault(current, {})["summary"] = line[8:].strip()

    return {
        "available": True,
        "ok": True,
        "path": path_text,
        "ref": revision,
        "lines": rows,
        "truncated": truncated,
        "chars": chars,
    }


def file_history(
    root: str | Path,
    rel: str,
    limit: int = 50,
    skip: int = 0,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """单文件提交历史（`--follow` 追改名，只读）。只支持单路径。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, commits=[], follow=True)
    path_text = str(rel or "").strip()
    revision = str(ref or "HEAD").strip() or "HEAD"
    limit = max(1, min(int(limit or 50), 500))
    skip = max(0, int(skip or 0))
    base = {
        "available": True,
        "commits": [],
        "limit": limit,
        "skip": skip,
        "nextSkip": skip,
        "hasMore": False,
        "follow": True,
    }
    if not path_text:
        return {**base, "reason": "path 不能为空"}
    if not valid_revision(revision):
        return {**base, "reason": "修订号非法"}
    if not _has_head(root):
        return {**base, "reason": "仓库还没有任何提交"}

    ok, out, _stderr, why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "log",
            "--follow",
            "--no-color",
            "--date=iso-strict",
            f"--pretty=format:{_HISTORY_FMT}",
            # `--follow` 与 `--skip` 组合会丢失分页，改为多取 skip 条后在本地切片。
            "-n",
            str(limit + 1 + skip),
            revision,
            "--",
            path_text,
        ],
    )
    if not ok:
        return {**base, "reason": why}
    commits = _parse_history(out)[skip:]
    has_more = len(commits) > limit
    commits = commits[:limit]
    return {
        **base,
        "commits": commits,
        "nextSkip": skip + len(commits),
        "hasMore": has_more,
    }


def _commit_hash(root: Path, ref: str) -> str:
    """把一个已过白名单的修订号解析成提交 hash；不存在回空串。"""
    ok, out, _stderr, _why = _git(
        root, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]
    )
    return out.strip() if ok else ""


def compare(
    root: str | Path,
    base: str,
    head: str,
    max_chars: int = 400_000,
) -> dict[str, Any]:
    """任意两个修订之间的差异（只读）：文件清单 + 计数 + 补丁。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, ok=False, files=[])
    base_ref = str(base or "").strip()
    head_ref = str(head or "").strip()
    if not base_ref or not head_ref:
        return {
            "available": True,
            "ok": False,
            "reason": "base 与 head 都不能为空",
            "files": [],
        }
    for label, ref in (("base", base_ref), ("head", head_ref)):
        if not valid_revision(ref):
            return {
                "available": True,
                "ok": False,
                "reason": f"{label} 修订号非法",
                "files": [],
            }
    base_sha = _commit_hash(root, base_ref)
    head_sha = _commit_hash(root, head_ref)
    if not base_sha or not head_sha:
        missing = base_ref if not base_sha else head_ref
        return {
            "available": True,
            "ok": False,
            "reason": f"未知修订：{missing}",
            "files": [],
        }

    same = base_sha == head_sha
    result: dict[str, Any] = {
        "available": True,
        "ok": True,
        "same": same,
        "base": {"ref": base_ref, "short": base_sha[:7]},
        "head": {"ref": head_ref, "short": head_sha[:7]},
        "files": [],
        "patch": "",
        "truncated": False,
        "added": 0,
        "removed": 0,
    }
    if same:
        return result

    files: list[dict[str, Any]] = []
    ok_ns, name_status, _stderr, _why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--name-status",
            "--find-renames",
            base_sha,
            head_sha,
        ],
    )
    if ok_ns:
        for line in name_status.splitlines():
            columns = line.split("\t")
            if len(columns) < 2:
                continue
            status = columns[0].strip()
            if status.startswith(("R", "C")) and len(columns) >= 3:
                old_path, path = columns[1], columns[2]
            else:
                old_path, path = "", columns[1]
            files.append(
                {
                    "path": path,
                    "oldPath": old_path,
                    "status": status[:1],
                    "added": 0,
                    "removed": 0,
                    "binary": False,
                }
            )

    counts: dict[str, tuple[str, str]] = {}
    ok_num, numstat, _stderr, _why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--numstat",
            "--find-renames",
            base_sha,
            head_sha,
        ],
    )
    if ok_num:
        for line in numstat.splitlines():
            columns = line.split("\t")
            if len(columns) < 3:
                continue
            _old, new_path = _split_rename(columns[2])
            counts[new_path] = (columns[0], columns[1])

    total_added = 0
    total_removed = 0
    for item in files:
        pair = counts.get(item["path"]) or (
            counts.get(item["oldPath"]) if item["oldPath"] else None
        )
        if pair:
            added, removed = pair
            item["binary"] = added == "-" or removed == "-"
            item["added"] = 0 if item["binary"] else _int(added)
            item["removed"] = 0 if item["binary"] else _int(removed)
        total_added += item["added"]
        total_removed += item["removed"]

    ok_patch, patch, _stderr, _why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--find-renames",
            base_sha,
            head_sha,
        ],
    )
    if not ok_patch:
        patch = ""
    limit = max(4_096, int(max_chars))
    truncated = len(patch) > limit
    if truncated:
        patch = patch[:limit]

    result.update(
        {
            "files": files,
            "patch": patch,
            "truncated": truncated,
            "added": total_added,
            "removed": total_removed,
        }
    )
    return result


def graph(root: str | Path, limit: int = 50, ref: str = "HEAD") -> dict[str, Any]:
    """分支拓扑的等宽文本图（只读）。服务端不解析图形语义。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason, lines=[])
    revision = str(ref or "HEAD").strip() or "HEAD"
    limit = max(1, min(int(limit or 50), 500))
    base = {"available": True, "lines": [], "limit": limit, "ref": revision}
    if not valid_revision(revision):
        return {**base, "reason": "修订号非法"}
    if not _has_head(root):
        return {**base, "reason": "仓库还没有任何提交"}

    ok, out, _stderr, why = _git(
        root,
        [
            "-c",
            "core.quotePath=false",
            "log",
            "--graph",
            "--no-color",
            "--date=short",
            "--pretty=format:%h %ad %d %s",
            "-n",
            str(limit),
            revision,
        ],
    )
    if not ok:
        return {**base, "reason": why}
    lines = [line for line in out.splitlines() if line.strip()]
    return {**base, "lines": lines}


def snapshot(root: str | Path) -> dict[str, Any]:
    """一次取齐面板需要的全部信息（status + branches + log）。

    界面刷新时调一次而不是三次：三次请求之间仓库可能被改，
    拼出来的面板会出现「分支是新的、改动是旧的」这种自相矛盾。
    """
    return {
        "status": status(root),
        "branches": branches(root),
        "log": log(root, 10),
    }


# --------------------------------------------------------------------------- 写操作（B2）
# 全部是「用户本人在面板上点」的动作（ADR-011/016），与 Agent 通道彻底隔离：
# 这些函数只被 host 的用户动作端点调用，**不进任何 Agent 工具面** ——
# 给 Agent 加 git_commit 等于给「改动落盘唯一入口是补丁引擎」开新口子。
#
# 统一返回形状（与只读函数同构，调用方无需分支）：
#   非仓库        → {"available": False, "reason": ...}
#   git 自身失败  → {"available": True, "ok": False, "reason": <stderr 首行>}
#   成功          → {"available": True, "ok": True, "reason": "", "output": ...}
_REFNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_MAX_MESSAGE_CHARS = 500
_WRITE_TIMEOUT = 20
# push/pull 走网络远端，20 秒不够；但也不能无限等 —— 卡住的远端要能被放弃。
_NET_TIMEOUT = 120


def _run_op(
    root: Path, argv: Iterable[str], timeout: int = _WRITE_TIMEOUT, **extra: Any
) -> dict[str, Any]:
    """跑一条**写** git 子命令，把退出码翻成 ok/reason（永不抛异常）。"""
    ok, out, _err, why = _git(root, argv, timeout=timeout)
    if not ok:
        return {"available": True, "ok": False, "reason": why, "output": out}
    return {"available": True, "ok": True, "reason": "", "output": out, **extra}


def _has_head(root: Path) -> bool:
    """仓库是否已有提交（unborn HEAD）—— 决定 unstage 走 reset 还是 rm --cached。"""
    ok, out, _, _ = _git(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    return ok and bool(out.strip())


def valid_refname(name: str) -> bool:
    """分支名合法性：白名单正则 + 几条 git refname 硬规则，拒绝怪名注入。

    正则已挡住前导 `-`/`.`/空格；这里再补上 `..`、`@{`、`\\`、`//`、
    结尾 `/`、结尾 `.`、结尾 `.lock` 这些 git 明确禁止的形态。
    """
    text = (name or "").strip()
    if not text or len(text) > 200:
        return False
    if not _REFNAME_RE.match(text):
        return False
    if (
        ".." in text
        or "@{" in text
        or "\\" in text
        or "//" in text
        or text.endswith("/")
        or text.endswith(".")
        or text.endswith(".lock")
    ):
        return False
    return True


_HEX_REV_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_HEAD_REV_RE = re.compile(r"^HEAD(?:[~^]\d*)?$")


def valid_revision(ref: str) -> bool:
    """修订号白名单：HEAD/HEAD~N/HEAD^N、合法分支名、4..40 位十六进制。

    历史与提交详情都只读，但仍要挡住前导 `-` 这类「看起来像选项」的输入，
    以及与 `git log -- path` 混淆的 `..` 区间。
    """
    text = (ref or "").strip()
    if not text or len(text) > 200:
        return False
    if _HEAD_REV_RE.match(text) or _HEX_REV_RE.match(text):
        return True
    return valid_refname(text)


def stage(root: str | Path, paths: Iterable[str] | None = None, all: bool = False) -> dict[str, Any]:
    """暂存：`git add -- <paths...>`（all=True 时 `git add -A`）。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    if all:
        return _run_op(root, ["add", "-A"])
    items = [str(p) for p in (paths or []) if str(p).strip()]
    if not items:
        return {"available": True, "ok": False, "reason": "未指定要暂存的路径", "output": ""}
    return _run_op(root, ["add", "--", *items])


def unstage(root: str | Path, paths: Iterable[str] | None = None, all: bool = False) -> dict[str, Any]:
    """取消暂存。

    已提交仓库用 `git reset -q HEAD -- <paths>`；**unborn**（一次提交都还没有）
    时 HEAD 解析不了，改用 `git rm --cached` —— 否则用户在新仓库里第一次
    「取消暂存」必然报错，而这恰恰是最常见的场景。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    has_head = _has_head(root)
    if all:
        argv = (
            ["reset", "-q", "HEAD"]
            if has_head
            else ["rm", "--cached", "-r", "--quiet", "--", "."]
        )
        return _run_op(root, argv)
    items = [str(p) for p in (paths or []) if str(p).strip()]
    if not items:
        return {"available": True, "ok": False, "reason": "未指定要取消暂存的路径", "output": ""}
    argv = (
        ["reset", "-q", "HEAD", "--", *items]
        if has_head
        else ["rm", "--cached", "--quiet", "--", *items]
    )
    return _run_op(root, argv)


def discard(root: str | Path, paths: Iterable[str] | None = None) -> dict[str, Any]:
    """放弃改动（破坏性）：已跟踪文件 `git checkout --`，未跟踪文件 `git clean -f --`。

    **只做 git，不做检查点** —— 前置检查点由 host 层负责（B5）：检查点属于
    「落盘兜底」机制，依赖工作区与审计，不该塞进这个纯 git 模块。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    items = [str(p) for p in (paths or []) if str(p).strip()]
    if not items:
        return {"available": True, "ok": False, "reason": "未指定要放弃的路径", "output": ""}
    state = status(root)
    untracked = {
        e.get("path") for e in (state.get("entries") or []) if e.get("status") == "??"
    }
    tracked = [p for p in items if p not in untracked]
    loose = [p for p in items if p in untracked]
    outputs: list[str] = []
    if tracked:
        result = _run_op(root, ["checkout", "--", *tracked])
        if not result["ok"]:
            return result
        outputs.append(str(result.get("output") or ""))
    if loose:
        result = _run_op(root, ["clean", "-f", "--", *loose])
        if not result["ok"]:
            return result
        outputs.append(str(result.get("output") or ""))
    return {
        "available": True,
        "ok": True,
        "reason": "",
        "output": "\n".join(o for o in outputs if o),
    }


def commit(root: str | Path, message: str) -> dict[str, Any]:
    """提交："git commit -m <message>"。

    message 作为**单个 argv 元素**传递：数组天然没有注入面，也不需引号转义。
    空消息 / 超 500 字符拒绝；**刻意不加 `--no-verify`** —— 用户装的钩子
    必须照跑（那正是用户把它装上的目的）。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    text = (message or "").strip()
    if not text:
        return {"available": True, "ok": False, "reason": "提交信息不能为空", "output": ""}
    if len(text) > _MAX_MESSAGE_CHARS:
        return {
            "available": True,
            "ok": False,
            "reason": f"提交信息过长（上限 {_MAX_MESSAGE_CHARS} 字符）",
            "output": "",
        }
    result = _run_op(root, ["commit", "-m", text])
    if not result["ok"]:
        return result
    oid = ""
    ok, out, _, _ = _git(root, ["rev-parse", "--short", "HEAD"])
    if ok:
        oid = out.strip()
    result["oid"] = oid
    return result


def push(root: str | Path) -> dict[str, Any]:
    """推送当前分支到已设上游（无参 `git push`）。

    不带 `--force`；没有上游时 git 自己报错，原样透出引导用户先在终端设上游
    —— 代设上游 = 替用户决定推哪去，超出「用户本人动作」的边界。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    return _run_op(root, ["push"], timeout=_NET_TIMEOUT)


def pull_ff(root: str | Path) -> dict[str, Any]:
    """快进拉取（`git pull --ff-only`）。

    非快进 git 自己报错、**不产生任何改动**（绝不自动产生合并）；有未解决的
    冲突文件时前置拒绝 —— 带着冲突去 pull 只会把状态搅得更乱。
    """
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    conflicts = unmerged(root)
    if conflicts:
        return {
            "available": True,
            "ok": False,
            "reason": "存在未解决的冲突文件，请先在终端解决后再拉取",
            "conflicts": conflicts,
            "output": "",
        }
    return _run_op(root, ["pull", "--ff-only"], timeout=_NET_TIMEOUT)


def branch_create(root: str | Path, name: str) -> dict[str, Any]:
    """新建并切换到分支：`git switch -c <name>`。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    if not valid_refname(name):
        return {"available": True, "ok": False, "reason": f"分支名非法：{name!r}", "output": ""}
    return _run_op(root, ["switch", "-c", name])


def branch_switch(root: str | Path, name: str) -> dict[str, Any]:
    """切换分支：`git switch <name>`。"""
    root = Path(root)
    reason = _repo_reason(root)
    if reason:
        return _unavailable(reason)
    if not valid_refname(name):
        return {"available": True, "ok": False, "reason": f"分支名非法：{name!r}", "output": ""}
    return _run_op(root, ["switch", name])


__all__ = [
    "branch_create",
    "branch_switch",
    "branches",
    "commit",
    "conflict_detail",
    "diff",
    "discard",
    "history",
    "is_repo",
    "log",
    "markers_left",
    "parse_conflict_markers",
    "pull_ff",
    "push",
    "resolve_conflict_text",
    "show",
    "snapshot",
    "stage",
    "status",
    "unmerged",
    "unstage",
    "valid_refname",
    "valid_revision",
]