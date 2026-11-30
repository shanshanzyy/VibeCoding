"""办公子项目（AI办公）的路径解析。

`agent_core` 只依赖标准库，这里同样只用 pathlib/os。默认值相对仓库根计算；
离线包等特殊布局由 start.bat 注入环境变量覆盖（VIBE_AI_ROOT / VIBE_SIDECAR_DIR /
VIBE_WFP_DIR / PPT_MASTER_SKILL_DIR）。
"""

from __future__ import annotations

import os
from pathlib import Path

# 仓库根：agent_core/office/paths.py -> office -> agent_core -> agent-core -> packages -> <repo>
_REPO_ROOT = Path(__file__).resolve().parents[4]

# 合并后的办公子项目目录（与 packages/ 同级）
_DEFAULT_AI_ROOT = _REPO_ROOT / "AI办公"


def ai_root() -> Path:
    """AI办公 子项目根目录；VIBE_AI_ROOT 可覆盖（特殊布局/离线包）。"""
    return Path(os.environ.get("VIBE_AI_ROOT", str(_DEFAULT_AI_ROOT)))
