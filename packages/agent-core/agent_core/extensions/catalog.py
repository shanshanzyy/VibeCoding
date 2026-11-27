"""内置扩展清单（M17 / D1）—— 纯声明、随包分发、零外发。

清单是 `catalog.json`（与本文件同目录）。每条描述「起哪个 MCP server、
什么 argv、什么语言」；**不是可执行代码**。命令只来自清单常量，安装时经
`shutil.which` 解析成绝对路径 —— 与 `lsp/servers.py` 的探测纪律一致。

## 坏条目纪律（同 `scheduler/store.py`）

一条坏条目（缺 id / transport 不认识 / 缺命令）**跳过并计数**，不因它让
整个面板打不开；跳过的条数通过 `skipped` 告知界面与日志。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 内置清单落点：随包分发（`agent_core/extensions/catalog.json`）。
BUILTIN_CATALOG = Path(__file__).with_name("catalog.json")

_ALLOWED_TRANSPORTS = frozenset({"stdio", "http"})


@dataclass(frozen=True)
class ExtensionEntry:
    """清单里的一条扩展声明。"""

    id: str
    name: str
    description: str = ""
    publisher: str = ""
    homepage: str = ""
    license: str = ""
    transport: str = "stdio"
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    languages: tuple[str, ...] = ()
    risk_note: str = ""

    def to_api(
        self,
        *,
        installed: bool = False,
        enabled: bool = False,
        fingerprint: str = "",
        current_fingerprint: str = "",
        available: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "publisher": self.publisher,
            "homepage": self.homepage,
            "license": self.license,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "url": self.url,
            "languages": list(self.languages),
            "riskNote": self.risk_note,
            "installed": installed,
            "enabled": enabled,
            "fingerprint": fingerprint,
            "currentFingerprint": current_fingerprint,
            "stale": bool(fingerprint and current_fingerprint and fingerprint != current_fingerprint),
            "available": available,
            "reason": reason,
        }


@dataclass
class Probe:
    """一条命令的探测结论（命中与否 + 解析到的绝对路径）。"""

    available: bool = False
    path: str = ""
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def fingerprint_file(path: str | Path) -> str:
    """对文件内容取 `sha256[:16]`；读不到返回空串。

    只回答「这个二进制还是原来那个吗」——**不记录命令全文之外的任何内容**。
    """
    target = Path(str(path or ""))
    if not target.is_file():
        return ""
    digest = hashlib.sha256()
    try:
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()[:16]


def probe_command(command: str) -> Probe:
    """把清单里的命令解析成绝对路径并核对存在性。"""
    text = str(command or "").strip()
    if not text:
        return Probe(reason="清单条目没有 command")
    path = text
    if not Path(text).is_absolute():
        found = shutil.which(text)
        if not found:
            return Probe(reason=f"未找到命令 {text}（未安装或不在 PATH 中）")
        path = found
    if not Path(path).is_file():
        return Probe(reason=f"命令不可执行：{path}")
    return Probe(available=True, path=path)


class ExtensionCatalog:
    """内置清单的加载、校验与探测。**只读**，不碰 MCP 配置。"""

    def __init__(self, *, path: str | Path = "", max_entries: int = 64) -> None:
        self.path = Path(path).expanduser() if path else BUILTIN_CATALOG
        self.max_entries = max(1, int(max_entries))
        self._entries: list[ExtensionEntry] = []
        self.skipped = 0
        self.notice = ""
        self._loaded = False

    def load(self) -> None:
        """读清单。文件缺失 / 坏 JSON → 空清单 + notice（面板仍可打开）。"""
        self._loaded = True
        self._entries = []
        self.skipped = 0
        self.notice = ""
        if not self.path.is_file():
            self.notice = f"扩展清单不存在：{self.path}"
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.notice = f"扩展清单无法读取（已按空清单处理）：{exc}"
            return
        items: Any = raw.get("extensions") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            self.notice = "扩展清单格式不合法（已按空清单处理）"
            return

        seen: set[str] = set()
        dropped = 0
        for item in items:
            entry = _to_entry(item)
            if entry is None or entry.id in seen:
                self.skipped += 1
                continue
            if len(self._entries) >= self.max_entries:
                dropped += 1
                continue
            seen.add(entry.id)
            self._entries.append(entry)
        if dropped:
            self.skipped += dropped
            self.notice = (
                f"扩展清单超过上限 {self.max_entries} 条，已忽略 {dropped} 条"
            )

    def entries(self) -> list[ExtensionEntry]:
        if not self._loaded:
            self.load()
        return list(self._entries)

    def get(self, entry_id: str) -> ExtensionEntry | None:
        if not self._loaded:
            self.load()
        key = str(entry_id or "").strip()
        for entry in self._entries:
            if entry.id == key:
                return entry
        return None

    def list(
        self,
        *,
        installed: dict[str, dict[str, Any]] | None = None,
        mcp_enabled: bool = False,
    ) -> dict[str, Any]:
        """目录 + 已装/启用/探测结论。

        `installed` 是台账快照（id → {enabled, fingerprint, ...}）；
        `mcp_enabled` 为假时 `available` 一律为假并给出人话原因（fail-closed）。
        """
        if not self._loaded:
            self.load()
        ledger = installed or {}
        rows: list[dict[str, Any]] = []
        for entry in self._entries:
            record = ledger.get(entry.id) or {}
            probe = probe_command(entry.command) if entry.transport == "stdio" else Probe(available=True)
            available = probe.available and mcp_enabled
            reason = probe.reason
            if probe.available and not mcp_enabled:
                reason = "MCP 未启用（VIBE_MCP），扩展可浏览但不能安装"
            current = fingerprint_file(probe.path) if probe.available else ""
            rows.append(
                entry.to_api(
                    installed=bool(record),
                    enabled=bool(record.get("enabled", False)),
                    fingerprint=str(record.get("fingerprint") or ""),
                    current_fingerprint=current,
                    available=available,
                    reason=reason,
                )
            )
        return {
            "catalog": rows,
            "skipped": self.skipped,
            "notice": self.notice,
            "path": str(self.path),
            "mcpEnabled": bool(mcp_enabled),
        }


def _to_entry(item: Any) -> ExtensionEntry | None:
    if not isinstance(item, dict):
        return None
    entry_id = str(item.get("id") or "").strip()
    name = str(item.get("name") or "").strip()
    if not entry_id or not name:
        return None
    transport = str(item.get("transport") or "stdio").strip().lower()
    if transport not in _ALLOWED_TRANSPORTS:
        return None
    command = str(item.get("command") or "").strip()
    url = str(item.get("url") or "").strip()
    if transport == "stdio" and not command:
        return None
    if transport == "http" and not url:
        return None
    args = item.get("args") or []
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return None
    languages = item.get("languages") or []
    if not isinstance(languages, list):
        languages = []
    return ExtensionEntry(
        id=entry_id,
        name=name,
        description=str(item.get("description") or "").strip(),
        publisher=str(item.get("publisher") or "").strip(),
        homepage=str(item.get("homepage") or "").strip(),
        license=str(item.get("license") or "").strip(),
        transport=transport,
        command=command,
        args=tuple(str(arg) for arg in args),
        url=url,
        languages=tuple(str(lang) for lang in languages),
        risk_note=str(item.get("risk_note") or "").strip(),
    )


__all__ = [
    "BUILTIN_CATALOG",
    "ExtensionCatalog",
    "ExtensionEntry",
    "Probe",
    "fingerprint_file",
    "probe_command",
]
