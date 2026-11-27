"""调试会话的元数据模型（M17 / A3）。

## 为什么单独一层

端点响应、事件推送、审计记录三条通道能拿到的东西**不一样**：

| 通道 | 能不能带变量值 / 源码 |
|---|---|
| 端点响应（只回本机界面） | 可以 —— 用户自己点的调试 |
| `debug.*` 事件（推到界面） | **不** —— 只带位置与计数 |
| 审计（`debug.session`） | **不** —— 只有元数据（ADR-006） |

所以这里给每个模型两套出口：`describe()` 只回元数据（事件 / 审计用），
`to_api()` 才带上会话内数据（端点响应用）。混用一次，变量值就会顺着
事件流或审计日志出机 —— 这是本模块存在的唯一理由。

所有类都是 frozen：会话状态由 `DebugManager` 通过 `replace()` 推进，
避免读线程与写线程同时改同一个对象。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DebugSessionSpec:
    """一次调试会话的启动规格。"""

    session_id: str
    adapter: str
    argv: tuple[str, ...] = ()
    cwd: str = ""
    program: str = ""
    mode: str = "launch"  # launch | attach
    created_at: float = 0.0

    def describe(self) -> dict:
        """只回元数据：会话归属、适配器与模式。

        回 `adapter` 而不是完整 `argv`：argv 里可能有解释器绝对路径，
        对「会话在跑什么」没有增量信息；需要排查时看本机日志。
        """
        return {
            "sessionId": self.session_id,
            "adapter": self.adapter,
            "mode": self.mode,
            "program": self.program,
        }


@dataclass(frozen=True)
class Breakpoint:
    """一个断点。

    `condition` / `hit_condition` / `log_message` 都是**用户输入**（本机数据）：
    它们会随 `describe()` 进端点响应，但都不是会话内运行时数据（不含变量值），
    也不进审计（审计只记 `debug.session` 的元数据）。
    `hit_condition` 是命中次数表达式（如 `>5`、`%3`）；`log_message` 是日志断点
    模板（命中时不暂停、只打印），两者都由适配器解释，本层只做长度校验与透传。
    """

    file: str
    line: int
    condition: str = ""
    hit_condition: str = ""
    log_message: str = ""
    verified: bool = False

    def describe(self) -> dict:
        return {
            "file": self.file,
            "line": self.line,
            "condition": self.condition,
            "hitCondition": self.hit_condition,
            "logMessage": self.log_message,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class StackFrame:
    """调用栈的一帧。只含位置与名字，不含局部变量值。"""

    id: int
    name: str
    file: str = ""
    line: int = 0
    column: int = 0

    def describe(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "file": self.file,
            "line": self.line,
            "column": self.column,
        }


@dataclass(frozen=True)
class Scope:
    """一个作用域（Locals / Globals / Registers …）。

    `variables_reference` 是 DAP 的句柄，必须原样回传才能展开变量；
    它不是内容，可以进事件（但事件里只出现在端点响应，不进审计）。
    `is_register` 标记寄存器作用域（M18）：它允许界面把「寄存器」置顶，
    并让内存视图有机会从寄存器值里取 `memoryReference`。
    """

    name: str
    variables_reference: int = 0
    expensive: bool = False
    is_register: bool = False

    def describe(self) -> dict:
        return {
            "name": self.name,
            "variablesReference": self.variables_reference,
            "expensive": self.expensive,
            "isRegister": self.is_register,
        }


@dataclass(frozen=True)
class Variable:
    """一个变量。

    **`value` / `memory_reference` 属会话内数据**：只走 `to_api()`
    （端点响应），`describe()` 一律不带 —— 事件与审计拿到的是 `describe()`。
    `memory_reference` 只是读取内存的句柄（M18），但它与变量值同源，
    保守起见按同一纪律处理：不出端点响应。
    """

    name: str
    value: str = ""
    type: str = ""
    variables_reference: int = 0
    memory_reference: str = ""

    def describe(self) -> dict:
        return {
            "name": self.name,
            "type": self.type,
            "variablesReference": self.variables_reference,
        }

    def to_api(self) -> dict:
        payload = self.describe()
        payload["value"] = self.value
        payload["memoryReference"] = self.memory_reference
        return payload


@dataclass(frozen=True)
class WatchExpression:
    """一条监视表达式及其最近一次求值结果（M18 / C1）。

    求值结果属于会话内数据：`describe()` **只回表达式**（表达式是用户输入，
    不是运行时数据），`to_api()` 才带 `result/type/error`。
    与 `Variable` 同一纪律 —— 结果不落盘、不进事件、不进审计。
    """

    expression: str
    result: str = ""
    type: str = ""
    error: str = ""

    def describe(self) -> dict:
        return {"expression": self.expression}

    def to_api(self) -> dict:
        payload = self.describe()
        payload["result"] = self.result
        payload["type"] = self.type
        payload["error"] = self.error
        return payload


__all__ = [
    "Breakpoint",
    "DebugSessionSpec",
    "Scope",
    "StackFrame",
    "Variable",
    "WatchExpression",
]
