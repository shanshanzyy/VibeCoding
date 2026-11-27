"""M35-A4：协作落盘在远端工作区（apply / rollback 往返）。

这里用内存版传输模拟远端文件系统，验证四件事：
1. 交付物写进**远端**，记录与留底仍在本机锚点；
2. 覆盖已有文件前留底，回滚能还原成原内容；
3. 应用后远端文件被改过就拒绝回滚（不覆盖用户后续修改）；
4. 目录逃逸、写入 `.vibe` 一律拒绝。
"""

import json
import tempfile
import time
import unittest
from pathlib import Path

from agent_core.collaboration.service import CollaborationError, CollaborationService
from agent_core.collaboration.targets import LocalTarget, RemoteTarget, target_for
from agent_core.remote.connection import RemoteConnection
from agent_core.remote.errors import RemoteError
from agent_core.remote.workspace import RemoteWorkspace

ROOT = "/srv/app"


def make_conn() -> RemoteConnection:
    return RemoteConnection(name="devbox", host="10.0.0.12", user="dev", root=ROOT)


class FakeTransport:
    """与 SSHTransport 同接口的内存实现，只覆盖协作落盘用到的那几个方法。"""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.dirs: set[str] = {ROOT}
        self.symlinks: set[str] = set()
        self.writes: list[tuple[str, bytes]] = []

    def exists(self, path: str) -> bool:
        return path in self.files or path in self.symlinks or path.rstrip("/") in self.dirs

    def is_dir(self, path: str) -> bool:
        return path.rstrip("/") in self.dirs

    def is_symlink(self, path: str) -> bool:
        return path in self.symlinks

    def makedirs(self, path: str, *, timeout: int | None = None) -> None:
        self.dirs.add(path.rstrip("/"))

    def read_bytes(self, path: str, *, max_bytes: int, timeout: int | None = None) -> bytes:
        if path not in self.files:
            raise RemoteError(f"读取远端文件失败：{path}", kind="notfound")
        return self.files[path]

    def write_bytes(self, path: str, data: bytes, *, mode: str | None = None,
                    timeout: int | None = None) -> dict[str, object]:
        created = path not in self.files
        self.files[path] = data
        self.writes.append((path, data))
        return {"bytes": len(data), "created": created, "mode": mode or "644"}

    def delete_file(self, path: str, *, timeout: int | None = None) -> dict[str, object]:
        existed = path in self.files
        self.files.pop(path, None)
        self.symlinks.discard(path)
        return {"deleted": existed, "path": path}


def task(key: str) -> dict:
    return {
        "id": key,
        "goal": key,
        "dependsOn": [],
        "resources": [],
        "outputs": [key + ".txt"],
        "acceptance": ["文件存在"],
        "timeout": 60,
    }


class RemoteCollaborationApplyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.files: dict[str, bytes] = {}
        self.transport = FakeTransport(self.files)
        self.target = RemoteTarget(
            RemoteWorkspace(make_conn(), transport=self.transport)  # type: ignore[arg-type]
        )
        self.services = []

    def tearDown(self) -> None:
        for service in self.services:
            service.close()
        self.tmp.cleanup()

    def service(self, content: str = "hello") -> tuple[CollaborationService, dict]:
        def runner(project, current, directory, deps, stop):
            (directory / "a.txt").write_text(content, encoding="utf-8")
            return {"accepted": True, "summary": "done"}

        service = CollaborationService(self.root, runner, target=self.target)
        self.services.append(service)
        project = service.create("project", [task("a")], "r1")
        service.start(project["id"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = service.get(project["id"])
            if current["state"] != "running" and project["id"] not in service.active:
                self.assertEqual(current["state"], "succeeded")
                return service, project
            time.sleep(0.01)
        self.fail("scheduler did not finish")

    def record(self, service: CollaborationService, record_id: str) -> dict:
        path = self.root / ".vibe" / "collaborations" / "applied" / f"{record_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_apply_writes_remote_and_rollback_deletes(self) -> None:
        service, project = self.service()
        preview = service.preview_apply(project["id"])
        self.assertEqual(preview["files"][0]["status"], "new")
        self.assertEqual(preview["files"][0]["path"], "@remote/devbox/a.txt")
        self.assertNotIn(ROOT + "/a.txt", self.transport.files)   # 预览不落盘

        result = service.apply(project["id"], "", "fail", lambda *args: True, None)
        self.assertTrue(result["ok"])
        self.assertEqual(self.transport.files[ROOT + "/a.txt"], b"hello")

        # 记录与留底都在本机，且记录里带远端展示路径
        record = self.record(service, result["record"])
        self.assertEqual(record["files"][0]["path"], "@remote/devbox/a.txt")
        self.assertEqual(record["target"], "")

        service.rollback(project["id"], result["record"], lambda *args: True, None)
        self.assertNotIn(ROOT + "/a.txt", self.transport.files)
        self.assertTrue(service.get(project["id"])["applied"].get("rolledBackAt"))

    def test_overwrite_backs_up_locally_and_rollback_restores(self) -> None:
        self.transport.files[ROOT + "/a.txt"] = b"old"
        service, project = self.service()
        preview = service.preview_apply(project["id"])
        self.assertEqual(preview["files"][0]["status"], "changed")
        self.assertTrue(preview["blocked"])
        with self.assertRaises(CollaborationError):
            service.apply(project["id"], "", "fail", lambda *args: True, None)

        result = service.apply(project["id"], "", "overwrite", lambda *args: True, None)
        self.assertEqual(self.transport.files[ROOT + "/a.txt"], b"hello")
        record = self.record(service, result["record"])
        backup = self.root / ".vibe" / "collaborations" / record["files"][0]["backup"]
        self.assertEqual(backup.read_bytes(), b"old")

        service.rollback(project["id"], result["record"], lambda *args: True, None)
        self.assertEqual(self.transport.files[ROOT + "/a.txt"], b"old")

    def test_rollback_refuses_after_remote_file_changed(self) -> None:
        service, project = self.service()
        result = service.apply(project["id"], "", "fail", lambda *args: True, None)
        self.transport.files[ROOT + "/a.txt"] = b"user edit"

        with self.assertRaises(CollaborationError):
            service.rollback(project["id"], result["record"], lambda *args: True, None)
        self.assertEqual(self.transport.files[ROOT + "/a.txt"], b"user edit")

    def test_apply_into_subdirectory_creates_remote_dirs(self) -> None:
        service, project = self.service()
        preview = service.preview_apply(project["id"], "docs")
        self.assertEqual(preview["target"], "docs")
        self.assertEqual(preview["files"][0]["path"], "@remote/devbox/docs/a.txt")

        service.apply(project["id"], "docs", "fail", lambda *args: True, None)
        self.assertEqual(self.transport.files[ROOT + "/docs/a.txt"], b"hello")
        self.assertIn(ROOT + "/docs", self.transport.dirs)

    def test_target_rejects_escape_and_internal_dirs(self) -> None:
        service, project = self.service()
        with self.assertRaises(CollaborationError):
            service.preview_apply(project["id"], "../outside")
        with self.assertRaises(CollaborationError):
            self.target.key_for("", ".vibe/secret.txt")
        with self.assertRaises(CollaborationError):
            self.target.key_for("", "../escape.txt")


class TargetSelectionTest(unittest.TestCase):
    def test_local_config_gets_local_target(self) -> None:
        class Config:
            remote_enabled = False
            remote_workspace = ""

        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsInstance(target_for(Config(), Path(tmp)), LocalTarget)

    def test_remote_config_gets_remote_target_with_sub(self) -> None:
        from agent_core.config import Config
        from agent_core.remote.store import RemoteStore, store_path_for
        from agent_core.remote.workspace import close_all_transports

        self.addCleanup(close_all_transports)
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / ".vibe").mkdir()
            config = Config.load(
                ws,
                remote_enabled=True,
                remote_workspace="@remote/devbox/projects/demo",
                session_id="testsess",
                audit_enabled=False,
            )
            RemoteStore.load(store_path_for(config)).upsert(make_conn())

            target = target_for(config, ws)
            self.assertIsInstance(target, RemoteTarget)
            _display, rel = target.resolve_dir("")
            key = target.key_for(rel, "a.txt")
            self.assertEqual(key, "projects/demo/a.txt")
            self.assertEqual(target.record_path(key),
                             "@remote/devbox/projects/demo/a.txt")
