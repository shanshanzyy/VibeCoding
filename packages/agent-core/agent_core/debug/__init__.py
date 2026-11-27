"""调试器（M17 / ADR-044）—— 自写零依赖 DAP 客户端。

## 边界

- **不引入任何 DAP / 调试库**：协议层只做 `Content-Length` 分帧与 id 配对，
  与 `lsp/client.py` 同一范式；适配器是**装在机器上的外部程序**（debugpy /
  lldb-dap / dlv），不是 Python 依赖。
- **只连本机标准输入输出**（ADR-014 沿用）：`shell=False` + argv 数组直连。
- **调试是用户本人动作**（ADR-011）：不进 Agent 审批漏斗，也**不向 Agent
  注册任何调试工具** —— `build_default_registry` / `build_readonly_registry`
  都不新增调试条目。
- **审计只记元数据**（ADR-006）：`debug.session` 只记 sessionId / adapter /
  action / reason / ms；变量值、源码正文、调试输出正文一个字符都不出机。

本包只在 `VIBE_DEBUG=1` 时被宿主接线；关着时模块不会被导入、子进程不会启动。
"""

from .adapters import AdapterInfo, detect_all, language_for, probe_adapter
from .client import DapClient, DapRequest, DebugError, normalize_event
from .manager import DebugManager
from .model import Breakpoint, DebugSessionSpec, Scope, StackFrame, Variable

__all__ = [
    "AdapterInfo",
    "Breakpoint",
    "DapClient",
    "DapRequest",
    "DebugError",
    "DebugManager",
    "DebugSessionSpec",
    "Scope",
    "StackFrame",
    "Variable",
    "detect_all",
    "language_for",
    "normalize_event",
    "probe_adapter",
]
