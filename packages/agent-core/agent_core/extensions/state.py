"""扩展指纹台账（M17 / D3）—— 「装的还是原来那个吗」。

台账是**宿主资产**（默认 `~/.vibe/extensions.json`，家目录不可写回退
`<workspace>/.vibe/extensions.json`），由宿主按绝对路径原子写；模型不可写。

每条只记：`id / source / installed_at / fingerprint / enabled`。
`fingerprint` 是对**命令解析后的绝对路径**所做 `sha256[:16]` —— 只回答
「二进制被换过没有」，不记录命令全文之外的任何内容（ADR-006）。

坏行纪律（同 `scheduler/store.py`）：读不到 / 坏 JSON → **空台账 + 计数**，
不影响已装 server 列表；单条不合法只跳过它自己。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class LedgerEntry:
    """台账里的一条已装记录。"""

    id: str
    source: str = "catalog"
    installed_at: str = ""
    fingerprint: str = ""
    # `enabled=False` 表示「装过但已停用」：MCP 配置里没有它，台账保留指纹，
    # 便于界面显示「可重新启用」以及核对「停用期间二进制有没有被换」。
    enabled: bool = True

    def to_api(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "installedAt": self.installed_at,
            "fingerprint": self.fingerprint,
            "enabled": self.enabled,
        }


class ExtensionState:
    """指纹台账的读写。构造时只加载一次（读失败按空台账）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._entries: dict[str, LedgerEntry] = {}
        self.skipped = 0
        self.notice = ""
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.notice = f"扩展台账无法读取（已按空台账处理）：{exc}"
            self.skipped += 1
            return
        items: Any = raw.get("extensions") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            self.notice = "扩展台账格式不合法（已按空台账处理）"
            self.skipped += 1
            return
        for item in items:
            entry = _to_entry(item)
            if entry is None or entry.id in self._entries:
                self.skipped += 1
                continue
            self._entries[entry.id] = entry
        if self.skipped:
            self.notice = f"扩展台账有 {self.skipped} 条不合法记录（已跳过）"

    # ------------------------------------------------------------------ 读
    def entries(self) -> dict[str, LedgerEntry]:
        return dict(self._entries)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """给清单 `list()` 用的轻量快照（id → 元数据）。"""
        return {key: entry.to_api() for key, entry in self._entries.items()}

    def get(self, entry_id: str) -> LedgerEntry | None:
        return self._entries.get(str(entry_id or "").strip())

    # ------------------------------------------------------------------ 写
    def put(self, entry: LedgerEntry) -> None:
        self._entries[entry.id] = entry
        self.save()

    def remove(self, entry_id: str) -> bool:
        key = str(entry_id or "").strip()
        removed = self._entries.pop(key, None)
        if removed is not None:
            self.save()
        return removed is not None

    def save(self) -> None:
        """原子写台账：同目录临时文件 + `os.replace`（绝不留下半截 JSON）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "extensions": [entry.to_api() for entry in self._entries.values()],
        }
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(self.path.parent),
            prefix=".extensions-",
            suffix=".tmp",
            delete=False,
        )
        temp_path = handle.name
        try:
            with handle:
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            os.replace(temp_path, self.path)
        except OSError:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise


def _to_entry(item: Any) -> LedgerEntry | None:
    if not isinstance(item, dict):
        return None
    entry_id = str(item.get("id") or "").strip()
    if not entry_id:
        return None
    fingerprint = str(item.get("fingerprint") or "").strip()
    # 指纹只接受 16 位十六进制（sha256[:16]）；畸形值视为无指纹，不阻断已装记录。
    if fingerprint and (len(fingerprint) != 16 or any(c not in "0123456789abcdef" for c in fingerprint)):
        fingerprint = ""
    return LedgerEntry(
        id=entry_id,
        source=str(item.get("source") or "catalog").strip() or "catalog",
        installed_at=str(item.get("installedAt") or "").strip(),
        fingerprint=fingerprint,
        enabled=bool(item.get("enabled", True)),
    )


__all__ = ["ExtensionState", "LedgerEntry"]
