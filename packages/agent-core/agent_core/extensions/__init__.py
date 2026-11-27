"""扩展目录（M17 / ADR-045）—— 把 MCP server 变成「可发现、可安装、可核对」。

## 三条边界（不新造轮子）

1. **扩展 == 声明式 MCP server 条目**：没有插件运行时、没有 `plugin.json`、
   不在本机执行第三方代码。安装只是把清单条目写进 `.vibe/mcp.json`。
2. **写盘完全复用** `mcp/registry.py` 的原子写与写前校验；本包**不新造**
   配置文件格式、不新造写盘路径。
3. **纯本机**：清单随包分发，不联网检索 / 下载；来源与信任完全由本机配置决定，
   治理面不参与。外部工具仍走 `mcp__<server>__<tool>` 前缀与**恒 `Risk.REVIEW`**。
"""

from .catalog import ExtensionCatalog, ExtensionEntry, fingerprint_file
from .manager import ExtensionManager
from .state import ExtensionState, LedgerEntry

__all__ = [
    "ExtensionCatalog",
    "ExtensionEntry",
    "ExtensionManager",
    "ExtensionState",
    "LedgerEntry",
    "fingerprint_file",
]
