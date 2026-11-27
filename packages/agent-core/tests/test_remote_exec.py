"""远端 exec 协议与统一执行入口（M35-A1/A3/A5）的用例。

三组不变量：

1. `RemoteWorkspace.exec` 只收 argv、cwd 必须是工作区内的相对目录、
   输出上限与本地同口径、超时要求终止远端进程树（`kill_tree`）。
2. `run_capture` 在两种落点给出同一形状的结果；远端分支必须记
   `remote.exec` 元数据，且命令原文不出机。
3. 超时把两套异常收敛成 `ExecTimeout`，并留下一条可解释的审计。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.errors import SandboxViolation  # noqa: E402
from agent_core.execution import ExecTimeout, run_capture  # noqa: E402
from agent_core.remote.errors import RemoteConfigError, RemoteError  # noqa: E402
from agent_core.remote.store import RemoteStore, store_path_for  # noqa: E402
from agent_core.remote.transport import RemoteResult  # noqa: E402
from agent_core.remote.workspace import RemoteWorkspace  # noqa: E402
from tests.test_remote import FakeTransport, make_conn  # noqa: E402


class _Audit:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def record(self, name: str, **fields) -> None:
        self.events.append((name, fields))


class ExecProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.transport = FakeTransport({"/srv/app/src/app.py": b"x = 1\n"})
        self.calls: list[tuple[list[str], dict]] = []

        def fake_run(argv, **kwargs):
            self.calls.append((list(argv), kwargs))
            return RemoteResult(0, "a" * 10, "b" * 10, 0.02)

        self.transport.run = fake_run  # type: ignore[method-assign]
        self.ws = RemoteWorkspace(make_conn(), transport=self.transport)  # type: ignore[arg-type]

    def test_default_cwd_is_root_and_kill_tree_is_requested(self) -> None:
        self.ws.exec(["git", "status"])
        argv, kwargs = self.calls[0]
        self.assertEqual(argv, ["git", "status"])
        self.assertEqual(kwargs["cwd"], "/srv/app")
        self.assertTrue(kwargs["kill_tree"])

    def test_relative_cwd_is_resolved_inside_root(self) -> None:
        self.ws.exec(["ls"], cwd_rel="src")
        self.assertEqual(self.calls[0][1]["cwd"], "/srv/app/src")

    def test_cwd_escape_is_rejected(self) -> None:
        with self.assertRaises(SandboxViolation):
            self.ws.exec(["ls"], cwd_rel="../etc")
        self.assertEqual(self.calls, [])

    def test_empty_argv_is_rejected(self) -> None:
        with self.assertRaises(RemoteError):
            self.ws.exec([])

    def test_max_bytes_truncates_each_stream(self) -> None:
        result = self.ws.exec(["cat"], max_bytes=5)
        self.assertEqual(result.stdout, "aaaaa")
        self.assertEqual(result.stderr, "bbbbb")
        self.assertEqual(result.returncode, 0)

    def test_run_argv_shares_the_same_protocol(self) -> None:
        self.ws.run_argv(["pytest", "-q"])
        self.assertTrue(self.calls[0][1]["kill_tree"])


class RunCaptureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / ".vibe").mkdir()
        self.config = Config.load(
            self.ws,
            remote_enabled=True,
            remote_workspace="@remote/devbox",
            session_id="testsess",
            audit_enabled=False,
        )
        store = RemoteStore.load(store_path_for(self.config))
        store.upsert(make_conn(allow_write=True, allow_shell=True))
        self.audit = _Audit()
        self.analysis = SimpleNamespace(argv=["pytest", "-q"], executable="pytest")

    def _patched_transport(self, result=None, *, error=None):
        transport = FakeTransport({})

        def fake_run(argv, **kwargs):
            if error is not None:
                raise error
            return result or RemoteResult(0, "ok", "", 0.01)

        transport.run = fake_run  # type: ignore[method-assign]
        return mock.patch(
            "agent_core.remote.workspace.transport_for", lambda conn: transport
        )

    def test_remote_records_metadata_only(self) -> None:
        result = RemoteResult(2, "boom", "err", 0.05)
        with self._patched_transport(result):
            outcome = run_capture(
                self.config, self.analysis, "pytest -q", timeout=30,
                audit=self.audit,
            )
        self.assertTrue(outcome.remote)
        self.assertEqual(outcome.returncode, 2)
        self.assertEqual(len(self.audit.events), 1)
        name, fields = self.audit.events[0]
        self.assertEqual(name, "remote.exec")
        self.assertEqual(fields["executable"], "pytest")
        self.assertEqual(fields["exit_code"], 2)
        self.assertEqual(fields["output_chars"], len("boom") + len("err"))
        # 本地日志可以留命令原文（排查要用），但**上传载荷**只允许指纹与计数。
        from agent_core.governance.vocabulary import translate

        payload = translate(
            {"type": "remote.exec", **fields},
            session_id="testsess",
            sequence=1,
            fallback_ts=0,
        )
        assert payload is not None
        body = payload.event["payload"]
        self.assertNotIn("command", body)
        self.assertIn("argv_digest", body)
        self.assertEqual(body["exit"], 2)

    def test_remote_timeout_becomes_exec_timeout(self) -> None:
        error = RemoteError("超时", kind="transport", timed_out=True)
        with self._patched_transport(error=error):
            with self.assertRaises(ExecTimeout):
                run_capture(
                    self.config, self.analysis, "pytest -q", timeout=30,
                    audit=self.audit,
                )
        name, fields = self.audit.events[0]
        self.assertEqual(name, "remote.exec")
        self.assertEqual(fields["exit_code"], -1)
        self.assertEqual(fields["output_chars"], 0)

    def test_remote_other_errors_propagate(self) -> None:
        error = RemoteError("连不上", kind="transport")
        with self._patched_transport(error=error):
            with self.assertRaises(RemoteError):
                run_capture(self.config, self.analysis, "pytest -q", timeout=30)
        self.assertEqual(self.audit.events, [])

    def test_shell_disabled_is_refused(self) -> None:
        store = RemoteStore.load(store_path_for(self.config))
        store.upsert(make_conn(allow_write=True, allow_shell=False))
        with self.assertRaises(RemoteConfigError):
            run_capture(self.config, self.analysis, "pytest -q", timeout=30)

    def test_local_branch_keeps_subprocess_semantics(self) -> None:
        local = Config.load(self.ws, session_id="testsess", audit_enabled=False)
        completed = subprocess.CompletedProcess(
            args=["pytest", "-q"], returncode=0, stdout="ok", stderr=""
        )
        with mock.patch("agent_core.execution.subprocess.run", return_value=completed):
            outcome = run_capture(
                local, self.analysis, "pytest -q", timeout=30, audit=self.audit
            )
        self.assertFalse(outcome.remote)
        self.assertEqual(outcome.stdout, "ok")
        self.assertEqual(self.audit.events, [])  # 本地执行不记远端事件


if __name__ == "__main__":
    unittest.main()
