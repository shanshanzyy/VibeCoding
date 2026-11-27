"""M35-D：Spec 驱动开发的提示模板。

`/spec <目标>` 只把模板交给模型、在对话里产出草稿 —— 不写盘、不调工具。
模板刻意把「确认后才落盘」写在最前面，避免模型自作主张调用 `spec_write`。

模板里**不出现花括号占位符以外的 `{}`**，因此可以安全地 `.format(goal=...)`；
示例结构用列表描述而不是 JSON 片段，正是为了不触发格式化转义。
"""

from __future__ import annotations

SPEC_DRAFT_PROMPT = """你正在把一句话需求整理成可追溯的 SPEC 草稿。目标：{goal}

本轮只产出草稿：不要写任何文件，也不要调用 spec_write。等用户在对话里明确确认后再落盘。

草稿必须包含下列章节，标题一字不差：

## 目标
## 非目标
## 验收条件
## 风险
## 影响面

验收条件的要求：

- 用 A1、A2… 编号，每条一句话、可判定；
- 能确定性核验的条目，在行尾用括号标注：check: <类型> <工作区相对路径> [参数]；
  类型只允许 file_exists / file_min_bytes / file_contains / file_not_contains / regex；
- 无法确定性核验的条目保持纯文本 —— 后续报告会如实记为「未执行（待人工确认）」，
  不要为了凑数编造 check。

草稿末尾另起一段，给出「确认块」，包含三项：slug（小写短横线标识，≤48 字符）、
title（标题）、acceptance（数组；每项含 text，可按上面的标注附带 check）。
用户确认后，用同一份内容调用 spec_write 落盘即可。"""


def render_draft_prompt(goal: str) -> str:
    """把目标填进模板。目标为空时给一句可执行的默认提示，而不是空草稿。"""
    text = str(goal or "").strip()
    if not text:
        text = "（用户未给出目标，请先用一句话询问要做什么，再产出 SPEC 草稿）"
    return SPEC_DRAFT_PROMPT.format(goal=text)


__all__ = ["SPEC_DRAFT_PROMPT", "render_draft_prompt"]
