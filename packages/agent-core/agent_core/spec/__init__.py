"""M35-D：Spec 驱动开发（规格 → 任务 → 验收 → 验证报告）。

默认关闭（`VIBE_SPEC=0`）：关闭时 CLI 无 `/spec`、工具面不注册 spec 工具、
宿主无端点、计划卡 payload 无 spec 字段。开启后所有落盘仍走既有审批
（`spec_write` 恒 `Risk.REVIEW`），验证报告由用户显式触发生成。
"""

from .prompts import SPEC_DRAFT_PROMPT, render_draft_prompt
from .service import (
    MAX_ACCEPTANCE,
    MAX_SPECS,
    REQUIRED_SECTIONS,
    SpecError,
    SpecService,
    normalize_acceptance,
)

__all__ = [
    "MAX_ACCEPTANCE",
    "MAX_SPECS",
    "REQUIRED_SECTIONS",
    "SPEC_DRAFT_PROMPT",
    "SpecError",
    "SpecService",
    "normalize_acceptance",
    "render_draft_prompt",
]
