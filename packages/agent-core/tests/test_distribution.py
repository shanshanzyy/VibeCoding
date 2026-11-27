"""本地分发（M35-C）—— `.vibepkg` 的读写、签名、导入落盘与内网源。

这里钉死的是**拒绝路径**，而不是「能不能导出」：

- 路径穿越 / 绝对路径 / 盘符 / 反斜杠 / Windows 保留名：一律拒；
- 指纹不符、包内多出未登记文件、manifest 重复键：整包拒收、零落盘；
- 签名：有密钥时验签通过；无密钥时不是「放行」而是标记 `unverified`，
  `require_signed` 下未签名包直接拒；
- 导出扩展：`env` 剥离、URL 去掉 userinfo/query、argv 里的令牌打码；
- 导入 Skill：只落文本附件，并明确告知「重启/切换工作区后生效」。

坏包一律在 `read_package` 阶段被挡住 —— 这一层没有「部分导入」的语义。
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.agents.profile import AgentProfile  # noqa: E402
from agent_core.agents.store import AgentStore, default_store_path  # noqa: E402
from agent_core.distribution import (  # noqa: E402
    DistributionError,
    DistributionService,
    build_package,
    read_package,
)
from agent_core.distribution.bundle import check_member  # noqa: E402
from agent_core.distribution.source import (  # noqa: E402
    fetch_package,
    read_index,
    read_source_bytes,
)


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, event: str, **fields) -> None:
        self.records.append({"event": event, **fields})


def _agents_files(profile: AgentProfile) -> tuple[list[dict], dict[str, bytes]]:
    path = f"files/agents/{profile.id}.json"
    body = json.dumps(profile.to_dict(), ensure_ascii=False).encode("utf-8")
    return (
        [{"kind": "agent", "id": profile.id, "name": profile.name, "path": path}],
        {path: body},
    )


def _manifest(items=None, files=None, kind: str = "agents") -> dict:
    return {
        "format": "vibepkg",
        "version": 1,
        "kind": kind,
        "createdAt": "2026-01-01T00:00:00+00:00",
        "items": items or [],
        "files": files or {},
    }


class BundleSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_check_member_rejects_unsafe_paths(self) -> None:
        for name in (
            "",
            "../evil.txt",
            "files/../../evil.txt",
            "/etc/passwd",
            "C:/windows/system32",
            "files\\agents\\a.json",
            "files/agents/a.json:stream",
            "files/agents/CON.json",
            "files/agents/trailing.",
            "files/agents/trailing ",
            "files//double.json",
            "files/./dot.json",
        ):
            with self.subTest(name=name):
                with self.assertRaises(DistributionError):
                    check_member(name)

    def test_check_member_accepts_normal_posix_paths(self) -> None:
        for name in ("manifest.json", "files/agents/a.json", "files/skills/s/备注.md"):
            with self.subTest(name=name):
                self.assertEqual(check_member(name), name)

    def test_roundtrip_reads_back_items_and_fingerprint(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        out = self.root / "agents.vibepkg"
        built = build_package("agents", items, files, out)
        pkg = read_package(out)
        self.assertEqual(pkg["kind"], "agents")
        self.assertEqual(pkg["items"][0]["id"], "alpha")
        self.assertEqual(
            pkg["fingerprint"], hashlib.sha256(out.read_bytes()).hexdigest()
        )
        self.assertEqual(pkg["signed"], False)
        self.assertEqual(pkg["signature"], "unsigned")
        self.assertEqual(pkg["files"][items[0]["path"]], files[items[0]["path"]])
        self.assertEqual(built["fingerprint"], pkg["fingerprint"])

    def test_read_rejects_hash_mismatch(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        good = self.root / "good.vibepkg"
        build_package("agents", items, files, good)
        bad = self.root / "bad.vibepkg"
        manifest = _manifest(
            items=[
                {
                    "kind": "agent",
                    "id": "alpha",
                    "name": "Alpha",
                    "path": items[0]["path"],
                    "sha256": hashlib.sha256(files[items[0]["path"]]).hexdigest(),
                    "size": len(files[items[0]["path"]]),
                }
            ],
            files={items[0]["path"]: hashlib.sha256(files[items[0]["path"]]).hexdigest()},
        )
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            # 等长篡改：先过 size 检查，必须由 sha256 兜住
            zf.writestr(items[0]["path"], b"x" * len(files[items[0]["path"]]))
        with self.assertRaises(DistributionError) as ctx:
            read_package(bad)
        self.assertEqual(ctx.exception.code, "hash")

    def test_read_rejects_unregistered_extra_file(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        good = self.root / "good.vibepkg"
        build_package("agents", items, files, good)
        with zipfile.ZipFile(good) as zf:
            members = {name: zf.read(name) for name in zf.namelist()}
        members["files/agents/extra.txt"] = b"surprise"
        bad = self.root / "extra.vibepkg"
        with zipfile.ZipFile(bad, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        with self.assertRaises(DistributionError) as ctx:
            read_package(bad)
        self.assertEqual(ctx.exception.code, "manifest")

    def test_read_rejects_traversal_member(self) -> None:
        bad = self.root / "escape.vibepkg"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("manifest.json", json.dumps(_manifest()))
            zf.writestr("../evil.txt", b"x")
        with self.assertRaises(DistributionError) as ctx:
            read_package(bad)
        self.assertEqual(ctx.exception.code, "path")

    def test_build_rejects_oversize_file(self) -> None:
        items = [{"kind": "agent", "id": "big", "name": "Big", "path": "files/agents/big.json"}]
        files = {"files/agents/big.json": b"x" * (2 * 1024 * 1024 + 1)}
        with self.assertRaises(DistributionError) as ctx:
            build_package("agents", items, files, self.root / "big.vibepkg")
        self.assertEqual(ctx.exception.code, "size")

    def test_signature_valid_and_unverified(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        out = self.root / "signed.vibepkg"
        build_package("agents", items, files, out, key="0123456789abcdef")

        ok = read_package(out, key="0123456789abcdef")
        self.assertEqual(ok["signature"], "valid")
        self.assertTrue(ok["signed"])

        # 没密钥：不是放行，也不是「签名无效」，而是「无法验证」
        blind = read_package(out)
        self.assertEqual(blind["signature"], "unverified")

        # 错密钥：必须报签名失败
        with self.assertRaises(DistributionError) as ctx:
            read_package(out, key="ffffffffffffffff")
        self.assertEqual(ctx.exception.code, "signature")

    def test_require_signed_rejects_unsigned(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        out = self.root / "plain.vibepkg"
        build_package("agents", items, files, out)
        with self.assertRaises(DistributionError) as ctx:
            read_package(out, require_signed=True)
        self.assertEqual(ctx.exception.code, "signature")


class ServiceImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "ws"
        self.ws.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_agents(self, workspace: Path, *profiles: AgentProfile) -> None:
        store = AgentStore.load(default_store_path(workspace))
        for profile in profiles:
            store.upsert(profile)
        store.save()

    def test_agents_export_then_import_into_empty_workspace(self) -> None:
        self._seed_agents(self.ws, AgentProfile(id="alpha", name="Alpha"))
        source = DistributionService(self.ws)
        out = self.root / "agents.vibepkg"
        exported = source.export("agents", ids=[], path=out, sign=False, overwrite=False)
        self.assertEqual(exported["count"], 1)

        target_ws = self.root / "target"
        target_ws.mkdir()
        target = DistributionService(target_ws)
        result = target.import_package(out, origin="file")
        self.assertEqual(result["installed"], ["alpha"])
        self.assertEqual(result["needsReload"], False)
        names = [profile.id for profile in AgentStore.load(default_store_path(target_ws)).list()]
        self.assertEqual(names, ["alpha"])

    def test_agents_import_conflict_requires_overwrite(self) -> None:
        self._seed_agents(self.ws, AgentProfile(id="alpha", name="Alpha"))
        out = self.root / "agents.vibepkg"
        DistributionService(self.ws).export("agents", ids=[], path=out, sign=False, overwrite=False)
        service = DistributionService(self.ws)
        with self.assertRaises(DistributionError) as ctx:
            service.import_package(out)
        self.assertEqual(ctx.exception.code, "conflict")
        result = service.import_package(out, overwrite=True)
        self.assertEqual(result["replaced"], ["alpha"])

    def test_bad_skill_package_writes_nothing(self) -> None:
        """整包拒收：坏附件在提交前就该失败，目标目录不能出现。"""
        skill_md = "---\nname: writer\ndescription: 写作\n---\n\n# 写作\n正文\n"
        items = [
            {"kind": "skill", "id": "writer", "name": "writer", "path": "files/skills/writer/SKILL.md"},
            {"kind": "skill", "id": "writer", "name": "writer", "path": "files/skills/writer/bad.exe"},
        ]
        files = {
            "files/skills/writer/SKILL.md": skill_md.encode("utf-8"),
            "files/skills/writer/bad.exe": b"MZ",
        }
        out = self.root / "skills.vibepkg"
        build_package("skills", items, files, out)
        service = DistributionService(self.ws)
        with self.assertRaises(DistributionError):
            service.import_package(out)
        self.assertFalse((self.ws / ".vibe" / "skills" / "writer").exists())

    def test_skills_export_import_writes_text_attachments(self) -> None:
        skill_dir = self.ws / ".vibe" / "skills" / "writer"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: writer\ndescription: 写作\n---\n\n# 写作\n正文\n", encoding="utf-8"
        )
        (skill_dir / "note.txt").write_text("备注", encoding="utf-8")
        (skill_dir / "image.png").write_bytes(b"\x89PNG")
        service = DistributionService(self.ws)
        out = self.root / "skills.vibepkg"
        exported = service.export("skills", ids=[], path=out, sign=False, overwrite=False)
        self.assertTrue(any("已跳过非文本附件" in note for note in exported["notices"]))

        target_ws = self.root / "target"
        target_ws.mkdir()
        result = DistributionService(target_ws).import_package(out)
        self.assertIn("重启", result["notice"])
        installed = target_ws / ".vibe" / "skills" / "writer"
        self.assertTrue((installed / "SKILL.md").is_file())
        self.assertTrue((installed / "note.txt").is_file())
        self.assertFalse((installed / "image.png").exists())

    def test_extensions_export_strips_secrets(self) -> None:
        mcp_path = self.ws / ".vibe" / "mcp.json"
        mcp_path.parent.mkdir(parents=True)
        mcp_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "demo": {
                            "command": "demo.exe",
                            "args": ["--token=secret-value", "--name", "x"],
                            "env": {"API_KEY": "sk-very-secret"},
                        },
                        "remote": {
                            "url": "http://user:pass@127.0.0.1:9000/mcp?token=abc",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        service = DistributionService(self.ws)
        out = self.root / "extensions.vibepkg"
        exported = service.export("extensions", ids=[], path=out, sign=False, overwrite=False)
        self.assertEqual(exported["count"], 2)
        self.assertTrue(exported["notices"])

        pkg = read_package(out)
        text = b"".join(pkg["files"].values()).decode("utf-8")
        for secret in ("secret-value", "sk-very-secret", "user:pass", "token=abc"):
            self.assertNotIn(secret, text)
        self.assertIn("***", text)

    def test_extensions_import_is_gated(self) -> None:
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        # 构造一个「扩展包」，但服务未开 extensions/mcp
        payload = {"name": "demo", "transport": "stdio", "command": "demo.exe"}
        ext_items = [{"kind": "extension", "id": "demo", "name": "demo", "path": "files/extensions/000.json"}]
        ext_files = {"files/extensions/000.json": json.dumps(payload).encode("utf-8")}
        out = self.root / "extensions.vibepkg"
        build_package("extensions", ext_items, ext_files, out)
        service = DistributionService(self.ws)
        with self.assertRaises(DistributionError) as ctx:
            service.import_package(out)
        self.assertEqual(ctx.exception.code, "policy")
        self.assertFalse((self.ws / ".vibe" / "mcp.json").exists())

    def test_import_records_audit_metadata_only(self) -> None:
        self._seed_agents(self.ws, AgentProfile(id="alpha", name="Alpha"))
        out = self.root / "agents.vibepkg"
        DistributionService(self.ws).export("agents", ids=[], path=out, sign=False, overwrite=False)
        audit = _Audit()
        target_ws = self.root / "target"
        target_ws.mkdir()
        DistributionService(target_ws, audit=audit).import_package(out, origin="http")
        events = [record["event"] for record in audit.records]
        self.assertEqual(events, ["distribution.import"])
        record = audit.records[0]
        self.assertEqual(record["kind"], "agents")
        self.assertEqual(record["count"], 1)
        self.assertEqual(record["origin"], "http")
        # 不含正文类字段
        for key in ("path", "content", "files", "manifest"):
            self.assertNotIn(key, record)


class SourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _static_source(self) -> Path:
        source = self.root / "static"
        source.mkdir()
        profile = AgentProfile(id="alpha", name="Alpha")
        items, files = _agents_files(profile)
        pkg = source / "agents.vibepkg"
        build_package("agents", items, files, pkg)
        digest = hashlib.sha256(pkg.read_bytes()).hexdigest()
        index = {
            "version": 1,
            "packages": [
                {
                    "id": "team-agents",
                    "name": "团队档案",
                    "kind": "agents",
                    "file": "agents.vibepkg",
                    "sha256": digest,
                    "size": pkg.stat().st_size,
                    "description": "内网测试源",
                }
            ],
        }
        (source / "index.json").write_text(json.dumps(index), encoding="utf-8")
        return source / "index.json"

    def test_file_index_and_fetch(self) -> None:
        index_path = self._static_source()
        index = read_index(str(index_path))
        self.assertEqual(len(index["packages"]), 1)
        entry = index["packages"][0]
        raw, _resolved = fetch_package(str(index_path), entry)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), entry["sha256"])

    def test_install_from_index_roundtrip(self) -> None:
        index_path = self._static_source()
        ws = self.root / "ws"
        ws.mkdir()
        result = DistributionService(ws).install_from_index(str(index_path), "team-agents")
        self.assertEqual(result["installed"], ["alpha"])
        self.assertEqual(result["source"], str(index_path))
        self.assertIn("indexFingerprint", result)

    def test_public_host_is_rejected_before_connect(self) -> None:
        with self.assertRaises(DistributionError) as ctx:
            read_source_bytes("http://8.8.8.8/index.json", 1024)
        self.assertEqual(ctx.exception.code, "policy")

    def test_unsupported_schemes_and_unc_rejected(self) -> None:
        for source in ("ftp://127.0.0.1/x", "file://server/share/x", "https:///nohost"):
            with self.subTest(source=source):
                with self.assertRaises(DistributionError):
                    read_source_bytes(source, 1024)


if __name__ == "__main__":
    unittest.main()
