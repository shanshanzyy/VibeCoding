"""扩展目录编排（M17 / D2–D4）—— 安装 / 移除 / 启停，全部走 MCP 既有通道。

## 不新造的三件事

- **配置文件格式**：扩展装进去就是 `.vibe/mcp.json` 里的一条 server 条目，
  由 `mcp/registry.save_servers()` 原子写。
- **写前校验**：读既有配置时若发现任何不合法条目，**整份拒绝写入**，
  绝不把用户手写的有效 server 悄悄抹掉。
- **重载**：装完直接调用宿主给的 `reload` 回调（`Session.mcp_reload`），
  `mcp__<server>__<tool>` 即刻出现在工具清单里。

## 启停语义

MCP 配置没有「enabled」字段（那是全局 `mcpEnabled`）。所以**停用单个扩展**
= 从 MCP 配置移除该条目、台账保留指纹并记 `enabled=False`；**启用** = 按
清单重新写回。这样不需要新造字段，也不会动全局开关（D4）。

## 审计

每次 install / remove / toggle 恒记 `extension.change`：只记
`id / action / source / fingerprint / enabled`（ADR-006）；
命令与参数只落本机 `mcp.json`，**不出机**。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..mcp.client import McpError
from ..mcp.registry import (
    McpServerConfig,
    load_servers,
    load_servers_strict,
    save_servers,
)
from .catalog import ExtensionCatalog, ExtensionEntry, Probe, fingerprint_file, probe_command
from .state import ExtensionState, LedgerEntry


class ExtensionManager:
    """目录 + 台账 + MCP 配置三者的编排。所有公开方法线程安全由宿主保证。"""

    def __init__(
        self,
        *,
        catalog: ExtensionCatalog,
        state: ExtensionState,
        audit: Any,
        mcp_config_path: str | Path,
        mcp_enabled: bool,
        reload: Callable[[], Any] | None = None,
    ) -> None:
        self.catalog = catalog
        self.state = state
        self.audit = audit
        self.mcp_config_path = Path(mcp_config_path)
        self.mcp_enabled = bool(mcp_enabled)
        self._reload = reload

    # ------------------------------------------------------------------ 列表
    def list(self) -> dict[str, Any]:
        """目录 + 已装 + 台账提示。**永不抛**（面板要能打开）。"""
        payload = self.catalog.list(
            installed=self.state.snapshot(), mcp_enabled=self.mcp_enabled
        )
        notices: list[str] = []
        if payload.get("notice"):
            notices.append(str(payload["notice"]))
        if self.state.notice:
            notices.append(self.state.notice)
        if self.state.skipped:
            notices.append(f"扩展台账有 {self.state.skipped} 条记录被跳过")

        try:
            names = {server.name for server in load_servers(self.mcp_config_path)}
            config_error = ""
        except McpError as exc:
            names = set()
            config_error = str(exc)
            notices.append(config_error)

        installed: list[dict[str, Any]] = []
        for entry_id, record in self.state.entries().items():
            entry = self.catalog.get(entry_id)
            probe = self._probe_entry(entry)
            current = fingerprint_file(probe.path) if probe.available else ""
            installed.append(
                {
                    "id": entry_id,
                    "name": entry.name if entry else entry_id,
                    "source": record.source,
                    "installedAt": record.installed_at,
                    "enabled": record.enabled,
                    "fingerprint": record.fingerprint,
                    "currentFingerprint": current,
                    "stale": bool(
                        record.fingerprint
                        and current
                        and record.fingerprint != current
                    ),
                    "available": probe.available,
                    "reason": probe.reason,
                    # 台账说启用但配置里没有（用户手删过）→ 界面标「配置缺失」。
                    "inConfig": entry_id in names,
                }
            )

        payload["installed"] = installed
        payload["notices"] = notices
        payload["configPath"] = str(self.mcp_config_path)
        payload["mcpEnabled"] = self.mcp_enabled
        return payload

    # ------------------------------------------------------------------ 安装
    def install(self, entry_id: str) -> dict[str, Any]:
        """把一个目录条目安装成 MCP server。失败一律 `ValueError`（→ 400）。"""
        self._require_mcp()
        entry = self._require_entry(entry_id)
        probe = self._require_available(entry)
        existing = self._load_existing()
        ledger = self.state.get(entry.id)
        if entry.id in existing and ledger is None:
            raise ValueError(
                f"同名 MCP server 已存在（{entry.id}），且不是从扩展目录安装的；"
                "已拒绝覆盖，请先在 MCP 面板处理"
            )
        existing[entry.id] = self._to_config(entry, probe)
        self._write(existing)
        fingerprint = fingerprint_file(probe.path)
        self.state.put(
            LedgerEntry(
                id=entry.id,
                source="catalog",
                installed_at=_now(),
                fingerprint=fingerprint,
                enabled=True,
            )
        )
        self.audit.record(
            "extension.change",
            id=entry.id,
            action="install",
            source="catalog",
            fingerprint=fingerprint,
            enabled=True,
        )
        self._reload_now()
        return self.list()

    # ------------------------------------------------------------------ 移除
    def remove(self, entry_id: str) -> dict[str, Any]:
        """移除扩展：清 MCP 配置 + 清台账（审计只记元数据）。"""
        key = str(entry_id or "").strip()
        ledger = self.state.get(key)
        entry = self.catalog.get(key)
        if ledger is None and entry is None:
            raise ValueError(f"扩展不存在：{key}")
        fingerprint = ledger.fingerprint if ledger else ""
        existing = self._load_existing()
        removed = existing.pop(key, None)
        if removed is not None:
            self._write(existing)
        self.state.remove(key)
        self.audit.record(
            "extension.change",
            id=key,
            action="remove",
            source=(ledger.source if ledger else "catalog"),
            fingerprint=fingerprint,
            enabled=False,
        )
        if removed is not None:
            self._reload_now()
        return self.list()

    # ------------------------------------------------------------------ 启停
    def toggle(self, entry_id: str, enabled: bool) -> dict[str, Any]:
        """逐 server 启停（**不动**全局 `mcpEnabled`）。

        停用 = 从 MCP 配置摘除但保留台账（指纹还在，便于核对）；启用 = 按清单
        重新写回。这样不需要给 MCP 配置新造 `enabled` 字段。
        """
        key = str(entry_id or "").strip()
        ledger = self.state.get(key)
        if ledger is None:
            raise ValueError(f"扩展未安装：{key}")
        existing = self._load_existing()

        if enabled:
            self._require_mcp()
            entry = self._require_entry(key)
            probe = self._require_available(entry)
            existing[key] = self._to_config(entry, probe)
            self._write(existing)
            fingerprint = fingerprint_file(probe.path)
            self.state.put(
                LedgerEntry(
                    id=key,
                    source=ledger.source,
                    installed_at=ledger.installed_at or _now(),
                    fingerprint=fingerprint,
                    enabled=True,
                )
            )
        else:
            if existing.pop(key, None) is not None:
                self._write(existing)
                self._reload_now()
            fingerprint = ledger.fingerprint
            self.state.put(
                LedgerEntry(
                    id=key,
                    source=ledger.source,
                    installed_at=ledger.installed_at,
                    fingerprint=ledger.fingerprint,
                    enabled=False,
                )
            )
        self.audit.record(
            "extension.change",
            id=key,
            action="toggle",
            source=ledger.source,
            fingerprint=fingerprint,
            enabled=bool(enabled),
        )
        return self.list()

    # ------------------------------------------------------------------ 内部
    def _require_mcp(self) -> None:
        """D5：目录可看、安装拒绝 —— fail-closed，不静默降级。"""
        if not self.mcp_enabled:
            raise ValueError(
                "MCP 未启用（VIBE_MCP），无法安装 / 启用扩展；"
                "请先在设置里开启 MCP"
            )

    def _require_entry(self, entry_id: str) -> ExtensionEntry:
        entry = self.catalog.get(str(entry_id or "").strip())
        if entry is None:
            raise ValueError(f"扩展不在目录中：{entry_id}")
        return entry

    @staticmethod
    def _probe_entry(entry: ExtensionEntry | None) -> Probe:
        if entry is None or entry.transport != "stdio":
            return Probe()
        return probe_command(entry.command)

    def _require_available(self, entry: ExtensionEntry) -> Probe:
        probe = self._probe_entry(entry)
        if not probe.available:
            raise ValueError(probe.reason or "扩展的启动命令不可用")
        return probe

    @staticmethod
    def _to_config(entry: ExtensionEntry, probe: Probe) -> McpServerConfig:
        """清单条目 → MCP server 配置。argv 只来自清单常量 + which 绝对路径。"""
        if entry.transport == "http":
            return McpServerConfig(name=entry.id, transport="http", url=entry.url)
        return McpServerConfig(
            name=entry.id,
            transport="stdio",
            command=probe.path,
            args=entry.args,
        )

    def _load_existing(self) -> dict[str, McpServerConfig]:
        """读既有 MCP 配置；**任何不合法条目 → 整份拒绝写入**（写前校验）。

        严格读取统一收敛到 `load_servers_strict()`：它比对「原始条目数 vs
        解析出的数」，避免把跳过坏条目后的结果写回去、**静默删除**用户手写
        的配置。
        """
        try:
            servers = load_servers_strict(self.mcp_config_path)
        except McpError as exc:
            raise ValueError(f"MCP 配置文件无法读取，已拒绝写入：{exc}") from None
        return {server.name: server for server in servers}

    def _write(self, servers: dict[str, McpServerConfig]) -> None:
        try:
            save_servers(servers.values(), self.mcp_config_path)
        except OSError as exc:
            raise ValueError(f"MCP 配置写入失败：{exc}") from None

    def _reload_now(self) -> None:
        if self._reload is None:
            return
        try:
            self._reload()
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 — 外部 server 起不来不该吞成 500
            raise ValueError(f"扩展已写入配置，但重载失败：{exc}") from None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = ["ExtensionManager"]
