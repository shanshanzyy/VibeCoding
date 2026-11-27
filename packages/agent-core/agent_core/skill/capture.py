"""把一次任务对话「固化成 Skill」（M36-A）。

底座（M9-A）只负责**加载** `.vibe/skills/**/SKILL.md` 并展开；本模块负责**生成**：
用户在一段多轮对话完成任务后点「固化为 Skill」，后端把整段会话交给模型蒸馏成一份
SKILL.md 草稿，用户在预览里改定后落盘。下次同类任务即可 `/` 调用或让模型 `run_skill`。

纪律（对齐 loader 与 ADR）：

- **纯本机、零外发**：除调用既有的模型客户端做一次蒸馏外，不碰网络；落盘只写
  `<skills_dir>` 下用户本人动作目录，与「模型不可写」的 `.vibe` 审计目录区分开
  （Skill 是受信用户资产，见 loader 注释）。
- **格式单一口径**：渲染 / 解析全部复用 `loader` 的 front-matter 约定，避免两套解析漂移。
- **坏输入显式拒绝**：重名默认报错（除非显式 overwrite），绝不静默覆盖用户已有技能。
- **管理独立于启用态**：`list_skill_files` 直接扫目录，`skills_enabled=False` 时面板
  仍能列出 / 删除，否则用户「先固化再启用」会看不到自己的技能。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..agents.store import write_text_atomic
from .loader import parse_skill_text

# 蒸馏时喂给模型的会话文本上限：超长对话从尾部保留（越新越能体现「这次怎么做成的」）。
MAX_TRANSCRIPT_CHARS = 24_000
# 技能名 → 目录名的安全长度上限。
MAX_SLUG_CHARS = 40

_DISTILL_SYSTEM = (
    "你在把一段「用户与助手协作完成任务」的对话，提炼成一份可复用的工作流文档（SKILL.md）。"
    "输出必须是一份合法的 SKILL.md，且**只输出这份文档本身**，不要任何解释、前后缀或代码围栏。"
)


def slugify(name: str) -> str:
    """把技能名转成安全的目录名。

    **保留 Unicode 词字符**（技能名多为中文，全 ASCII 化会让不同中文名塌成同一个
    `skill` 目录互相覆盖）；只把路径分隔符与控制字符等非 `\w-` 字符折叠为 `-`、
    合并连续 `-`、去首尾 `-`；全被过滤掉时兜底为 `skill`；截断到 `MAX_SLUG_CHARS`。
    """
    text = str(name or "").strip().lower()
    # \w（含 Unicode 字母/数字/下划线）与 `-` 之外一律折叠为 `-`，天然排除 / \ : .. 等。
    text = re.sub(r"[^\w-]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if not text:
        text = "skill"
    return text[:MAX_SLUG_CHARS].strip("-") or "skill"


def render_skill_md(name: str, description: str, body: str) -> str:
    """产出与 loader 同一口径的 SKILL.md 文本（front-matter + 正文）。"""
    name = str(name or "").strip() or "unnamed"
    description = str(description or "").strip()
    body = str(body or "").strip()
    lines = ["---", f"name: {name}", f"description: {description}", "---", "", body, ""]
    return "\n".join(lines)


def build_distill_prompt(transcript: str) -> str:
    """构造蒸馏提示词：要求模型只输出 SKILL.md，正文是「可复用步骤」而非本次结论复述。"""
    text = str(transcript or "").strip()
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = text[-MAX_TRANSCRIPT_CHARS:]
    return (
        f"{_DISTILL_SYSTEM}\n\n"
        "严格按下面格式输出（front-matter 用 --- 包裹，正文用 Markdown）：\n"
        "---\n"
        "name: <简短技能名，动词开头，如「为Python项目补全类型注解」>\n"
        "description: <一句话：什么场景该用这个技能>\n"
        "---\n\n"
        "正文必须写成**可复用步骤**，包含这几段：\n"
        "## 目标\n## 适用场景\n## 步骤（编号、可操作、点明用到的工具/命令/文件）\n"
        "## 注意事项与坑\n\n"
        "要求：把这次对话里**真正起作用的方法和顺序**提炼成通用步骤，去掉一次性细节"
        "（具体文件名/数值若属于通用流程则保留，否则抽象成占位符）。不要复述本次结论。\n\n"
        "===== 对话记录 =====\n"
        f"{text}\n"
        "===== 对话记录结束 =====\n"
    )


_FENCE_RE = re.compile(r"^\s*```(?:markdown|md|yaml|text)?\s*\n(.*)\n```\s*$", re.DOTALL)


def parse_skill_draft(text: str, fallback_name: str = "") -> dict[str, str]:
    """把模型输出解析成 `{name, description, body}`。

    先剥掉可能的 ``` 代码围栏，再复用 loader 的 `parse_skill_text`；
    解析不出 name 时用 `fallback_name` 兜底，保证预览对话框总有可编辑内容。
    """
    raw = str(text or "").strip()
    fence = _FENCE_RE.match(raw)
    if fence:
        raw = fence.group(1).strip()
    name, description, body = parse_skill_text(raw, fallback_name=fallback_name or "skill")
    if not name or name == "unnamed":
        name = fallback_name or "skill"
    return {"name": name.strip(), "description": description.strip(), "body": body.strip()}


def list_skill_files(root: Path) -> list[dict[str, Any]]:
    """直接扫 `<root>/**/SKILL.md`，返回 `[{name, description, source, bytes}]`。

    与 `load_skills` 不同：这里**不看 `skills_enabled`**，也不做总量截断 —— 管理面板
    要让用户在未启用态也能看到并删除自己已固化的技能。坏文件跳过即可（面板只展示能解析的）。
    """
    items: list[dict[str, Any]] = []
    try:
        if not root.is_dir():
            return []
        candidates = sorted(root.rglob("SKILL.md"))
    except OSError:
        return []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        name, description, body = parse_skill_text(text, fallback_name=path.parent.name)
        rel = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        items.append(
            {
                "name": name,
                "description": description,
                "source": rel,
                "bytes": len(text.encode("utf-8")),
                "dir": path.parent.name,
            }
        )
    items.sort(key=lambda it: it["name"])
    return items


def save_skill_file(
    root: Path,
    name: str,
    description: str,
    body: str,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """写 `<root>/<slug>/SKILL.md`。重名且未显式 overwrite 时抛 `ValueError`。"""
    name = str(name or "").strip()
    body = str(body or "").strip()
    if not name:
        raise ValueError("技能名不能为空")
    if not body:
        raise ValueError("技能正文不能为空")
    slug = slugify(name)
    skill_dir = root / slug
    target = skill_dir / "SKILL.md"
    if target.exists() and not overwrite:
        rel = target.relative_to(root).as_posix() if target.is_relative_to(root) else target.as_posix()
        raise ValueError(f"已存在同名技能（{rel}）。要覆盖请勾选「覆盖同名」。")
    text = render_skill_md(name, description, body)
    write_text_atomic(target, text)
    rel = target.relative_to(root).as_posix() if target.is_relative_to(root) else target.as_posix()
    return {
        "name": name,
        "slug": slug,
        "source": rel,
        "bytes": len(text.encode("utf-8")),
    }


def delete_skill_file(root: Path, name: str) -> bool:
    """按技能名定位其 `SKILL.md` 所在目录并删除。不存在返回 False。"""
    target_name = str(name or "").strip()
    if not target_name:
        return False
    try:
        candidates = sorted(root.rglob("SKILL.md")) if root.is_dir() else []
    except OSError:
        return False
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parsed_name, _, _ = parse_skill_text(text, fallback_name=path.parent.name)
        if parsed_name.strip() == target_name or path.parent.name == slugify(target_name):
            try:
                skill_dir = path.parent
                # 只删该技能目录下的 SKILL.md 与空目录，绝不递归删用户其它文件。
                path.unlink(missing_ok=True)
                try:
                    skill_dir.rmdir()
                except OSError:
                    pass
            except OSError:
                return False
            return True
    return False


__all__ = [
    "MAX_TRANSCRIPT_CHARS",
    "slugify",
    "render_skill_md",
    "build_distill_prompt",
    "parse_skill_draft",
    "list_skill_files",
    "save_skill_file",
    "delete_skill_file",
]
