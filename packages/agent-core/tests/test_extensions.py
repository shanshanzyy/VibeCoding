"""扩展目录（M17 / D1–D5）—— 目录、指纹、复用 MCP 写入与启停。

关键纪律（每条都对应一个「静默破坏用户配置」的坑）：

- **写前校验**：既有 `mcp.json` 只要有一个不合法条目，就整份拒绝写入 ——
  否则「跳过坏条目再写回」等于把用户手写的配置静默删掉。
- **同名不覆盖**：不是从目录装的同名 server，安装必须拒绝。
- **停用 ≠ 卸载**：停用从 MCP 配置摘除，但台账保留指纹，便于核对二进制
  是否被换过；启用时按清单重新写回。
- **MCP 关闭 fail-closed**：目录可看，安装/启用返回人话错误，不静默降级。
- **审计只记元数据**：id / action / source / fingerprint / enabled，
  命令与参数正文不出机。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.extensions import (  # noqa: E402
    ExtensionCatalog,
    ExtensionManager,
    ExtensionState,
    fingerprint_file,
)
from agent_core.mcp.registry import load_servers  # noqa: E402


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, event: str, **fields) -> None:
        self.records.append({"event": event, **fields})


class ExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.bin_dir = self.ws / "bin"
        self.bin_dir.mkdir()
        self.tool = self.bin_dir / "demo-tool.exe"
        self.tool.write_text("v1", encoding="utf-8")
        self.tool2 = self.bin_dir / "other-tool.exe"
        self.tool2.write_text("v1", encoding="utf-8")

        self.catalog_path = self.ws / "catalog.json"
        self.catalog_path.write_text(
            json.dumps(
                {
                    "extensions": [
                        {
                            "id": "demo",
                            "name": "演示扩展",
                            "description": "测试用",
                            "transport": "stdio",
                            "command": str(self.tool),
                            "args": ["--stdio", "x"],
                        },
                        {
                            "id": "other",
                            "name": "另一个",
                            "transport": "stdio",
                            "command": str(self.tool2),
                        },
                        {"id": "broken", "name": "缺命令"},  # stdio 却没 command
                        {
                            "id": "demo",
                            "name": "重复 id",
                            "transport": "stdio",
                            "command": str(self.tool),
                        },
                        {
                            "id": "remote",
                            "name": "远端",
                            "transport": "http",
                            "url": "http://127.0.0.1:9/mcp",
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.state_path = self.ws / "extensions.json"
        self.mcp_path = self.ws / "mcp.json"
        self.audit = _Audit()
        self.reloads = 0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- 夹具 -------------------------------------------------------------
    def manager(self, *, mcp_enabled: bool = True) -> ExtensionManager:
        catalog = ExtensionCatalog(path=self.catalog_path, max_entries=16)
        state = ExtensionState(self.state_path)

        def reload() -> None:
            self.reloads += 1
            load_servers(self.mcp_path)  # 重载失败要让测试炸出来

        return ExtensionManager(
            catalog=catalog,
            state=state,
            audit=self.audit,
            mcp_config_path=self.mcp_path,
            mcp_enabled=mcp_enabled,
            reload=reload,
        )

    def config_names(self) -> set[str]:
        return {server.name for server in load_servers(self.mcp_path)}

    def raw_servers(self) -> dict:
        return json.loads(self.mcp_path.read_text(encoding="utf-8"))["mcpServers"]

    # ---- 清单 -------------------------------------------------------------
    def test_catalog_skips_bad_and_duplicate_entries(self) -> None:
        catalog = ExtensionCatalog(path=self.catalog_path, max_entries=16)
        ids = [entry.id for entry in catalog.entries()]
        self.assertEqual(ids, ["demo", "other", "remote"])
        self.assertEqual(catalog.skipped, 2)  # 缺命令 + 重复 id

    def test_catalog_honours_max_entries(self) -> None:
        catalog = ExtensionCatalog(path=self.catalog_path, max_entries=1)
        self.assertEqual([entry.id for entry in catalog.entries()], ["demo"])
        self.assertEqual(catalog.skipped, 4)
        self.assertIn("上限", catalog.notice)

    def test_catalog_bad_json_degrades(self) -> None:
        self.catalog_path.write_text("{oops", encoding="utf-8")
        catalog = ExtensionCatalog(path=self.catalog_path)
        self.assertEqual(catalog.entries(), [])
        self.assertTrue(catalog.notice)

    # ---- 安装 -------------------------------------------------------------
    def test_install_writes_mcp_config_and_reloads(self) -> None:
        manager = self.manager()
        manager.install("demo")
        self.assertEqual(self.config_names(), {"demo"})
        raw = self.raw_servers()["demo"]
        self.assertEqual(raw["command"], str(self.tool.resolve()))
        self.assertEqual(raw["args"], ["--stdio", "x"])
        self.assertEqual(self.reloads, 1)

        ledger = json.loads(self.state_path.read_text(encoding="utf-8"))
        record = ledger["extensions"][0]
        self.assertEqual(record["id"], "demo")
        self.assertEqual(record["fingerprint"], fingerprint_file(self.tool))
        self.assertTrue(record["enabled"])

        change = self.audit.records[-1]
        self.assertEqual(change["event"], "extension.change")
        self.assertEqual(change["action"], "install")
        self.assertEqual(change["source"], "catalog")
        # 命令与参数正文不进审计
        blob = json.dumps(self.audit.records, ensure_ascii=False)
        self.assertNotIn(str(self.tool), blob)
        self.assertNotIn("--stdio", blob)

    def test_install_rejects_same_name_not_from_catalog(self) -> None:
        self.mcp_path.write_text(
            json.dumps(
                {"mcpServers": {"demo": {"command": sys.executable, "args": []}}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        manager = self.manager()
        with self.assertRaises(ValueError) as ctx:
            manager.install("demo")
        self.assertIn("同名", str(ctx.exception))
        self.assertEqual(self.raw_servers()["demo"]["command"], sys.executable)

    def test_install_refuses_when_config_has_bad_entry(self) -> None:
        original = {
            "mcpServers": {
                "good": {"command": sys.executable, "args": []},
                "bad": {"args": []},  # 缺 command → 非法
            }
        }
        self.mcp_path.write_text(json.dumps(original), encoding="utf-8")
        manager = self.manager()
        with self.assertRaises(ValueError) as ctx:
            manager.install("demo")
        self.assertIn("拒绝写入", str(ctx.exception))
        self.assertEqual(json.loads(self.mcp_path.read_text(encoding="utf-8")), original)
        self.assertFalse(self.state_path.exists())

    def test_install_unknown_or_unavailable(self) -> None:
        manager = self.manager()
        with self.assertRaises(ValueError):
            manager.install("nope")
        self.tool.unlink()
        with self.assertRaises(ValueError) as ctx:
            manager.install("demo")
        self.assertIn("demo-tool", str(ctx.exception))
        self.assertFalse(self.mcp_path.exists())

    # ---- 启停 -------------------------------------------------------------
    def test_toggle_disables_without_losing_fingerprint(self) -> None:
        manager = self.manager()
        manager.install("demo")
        manager.install("other")
        fingerprint = fingerprint_file(self.tool)

        manager.toggle("demo", False)
        self.assertEqual(self.config_names(), {"other"})
        ledger = {item["id"]: item for item in json.loads(
            self.state_path.read_text(encoding="utf-8"))["extensions"]}
        self.assertFalse(ledger["demo"]["enabled"])
        self.assertEqual(ledger["demo"]["fingerprint"], fingerprint)
        # 停用不应触发「重新加载」两次之外的副作用：这里只关心配置确实摘掉了
        self.assertTrue(self.reloads >= 2)

        manager.toggle("demo", True)
        self.assertEqual(self.config_names(), {"demo", "other"})
        self.assertTrue(
            {item["id"]: item for item in json.loads(
                self.state_path.read_text(encoding="utf-8"))["extensions"]}["demo"]["enabled"]
        )

    def test_remove_clears_config_and_ledger(self) -> None:
        manager = self.manager()
        manager.install("demo")
        manager.remove("demo")
        self.assertEqual(self.config_names(), set())
        ledger = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(ledger["extensions"], [])
        self.assertEqual(self.audit.records[-1]["action"], "remove")

    def test_toggle_unknown_is_rejected(self) -> None:
        manager = self.manager()
        with self.assertRaises(ValueError):
            manager.toggle("ghost", False)

    # ---- 指纹与列表 -------------------------------------------------------
    def test_fingerprint_change_is_reported_stale(self) -> None:
        manager = self.manager()
        manager.install("demo")
        payload = manager.list()
        row = next(item for item in payload["installed"] if item["id"] == "demo")
        self.assertFalse(row["stale"])
        self.assertTrue(row["inConfig"])

        self.tool.write_text("v2", encoding="utf-8")
        payload = manager.list()
        row = next(item for item in payload["installed"] if item["id"] == "demo")
        self.assertTrue(row["stale"])
        self.assertNotEqual(row["fingerprint"], row["currentFingerprint"])
        catalog_row = next(item for item in payload["catalog"] if item["id"] == "demo")
        self.assertTrue(catalog_row["stale"])

    def test_list_marks_config_missing(self) -> None:
        manager = self.manager()
        manager.install("demo")
        self.mcp_path.unlink()  # 用户手删了配置
        payload = manager.list()
        row = next(item for item in payload["installed"] if item["id"] == "demo")
        self.assertFalse(row["inConfig"])

    def test_bad_ledger_degrades(self) -> None:
        self.state_path.write_text('{"extensions": [{"id": ""}]}', encoding="utf-8")
        manager = self.manager()
        payload = manager.list()
        self.assertEqual(payload["installed"], [])
        self.assertTrue(any("跳过" in note or "台账" in note for note in payload["notices"]))

    # ---- MCP 关闭 fail-closed --------------------------------------------
    def test_mcp_disabled_browses_but_refuses_install(self) -> None:
        manager = self.manager(mcp_enabled=False)
        payload = manager.list()
        self.assertFalse(payload["mcpEnabled"])
        demo = next(item for item in payload["catalog"] if item["id"] == "demo")
        self.assertFalse(demo["available"])
        self.assertIn("MCP 未启用", demo["reason"])

        with self.assertRaises(ValueError) as ctx:
            manager.install("demo")
        self.assertIn("MCP 未启用", str(ctx.exception))
        self.assertFalse(self.mcp_path.exists())


if __name__ == "__main__":
    unittest.main()
