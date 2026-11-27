"""本地分发（M35-C）的错误类型。

对外只暴露**短枚举 code + 可读原因 + 逐条问题**：包内文件名、本地绝对路径与
异常原文一律不进入审计（ADR-006），因此调用方拿到的 `problems` 只用于界面展示，
审计侧只记 `code`。
"""

from __future__ import annotations

# 失败类别（短枚举，可直接进审计 reason 字段）
CODES = frozenset(
    {"manifest", "path", "size", "hash", "signature", "conflict", "io", "policy"}
)


class DistributionError(ValueError):
    """分发动作被拒绝。`problems` 为逐条原因（界面展示用，不进审计）。"""

    def __init__(
        self,
        code: str,
        message: str,
        item: str = "",
        problems: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code if code in CODES else "io"
        self.message = message
        self.item = item
        self.problems = list(problems or [])

    def to_api(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "error": self.message,
            "code": self.code,
        }
        if self.item:
            payload["item"] = self.item
        if self.problems:
            payload["problems"] = list(self.problems)
        return payload


__all__ = ["CODES", "DistributionError"]
