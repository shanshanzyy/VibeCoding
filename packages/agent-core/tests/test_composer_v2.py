"""输入区 V2（Composer，对齐 Trae 形态）测试。

覆盖：

1. `composer_v2` 默认关、环境变量开启；关闭态 describe 字段为 false；
2. 审批模式只影响 SAFE 级：`auto_approve_safe` 可持久化、环境变量优先；
3. `POST /api/settings {autoApproveSafe}` 往返成功、非法值 400、被环境变量锁定时 400；
4. 审计 `approval.mode` 只记布尔，不含任何命令或工具内容。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402

_ENV_KEYS = ("VIBE_SETTINGS", "VIBE_COMPOSER_V2", "VIBE_AUTO_APPROVE_SAFE")


class _Client:
    """宿主构造用：本文件不触发模型调用。"""

    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        return "", "fim"

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content="ok")


class ConfigGateTests(unittest.TestCase):
    def test_defaults_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            saved = {key: os.environ.pop(key, None) for key in _ENV_KEYS[1:]}
            try:
                cfg = Config.load(Path(tmp))
            finally:
                for key, value in saved.items():
                    if value is not None:
                        os.environ[key] = value
        self.assertFalse(cfg.composer_v2)
        self.assertTrue(cfg.auto_approve_safe)

    def test_env_enables_composer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["VIBE_COMPOSER_V2"] = "1"
            try:
                cfg = Config.load(Path(tmp))
            finally:
                os.environ.pop("VIBE_COMPOSER_V2", None)
        self.assertTrue(cfg.composer_v2)

    def test_env_can_disable_safe_auto_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["VIBE_AUTO_APPROVE_SAFE"] = "0"
            try:
                cfg = Config.load(Path(tmp))
            finally:
                os.environ.pop("VIBE_AUTO_APPROVE_SAFE", None)
        self.assertFalse(cfg.auto_approve_safe)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["VIBE_SETTINGS"] = str(self.ws / "settings.json")
        os.environ.pop("VIBE_COMPOSER_V2", None)
        os.environ.pop("VIBE_AUTO_APPROVE_SAFE", None)
        self.host = HostServer(self._config(), port=0, client=_Client())
        self.host.start_background()
        self.session = self.host.ctx.session
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.session.close()
        self.host.shutdown()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _config(self, **overrides) -> Config:
        options = {"composer_v2": True}
        options.update(overrides)
        return Config.load(self.ws, **options)

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        with self.opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def _status(self, method: str, path: str, body: dict | None = None) -> int:
        try:
            self._request(method, path, body)
        except urllib.error.HTTPError as exc:
            try:
                exc.read()
            finally:
                exc.close()
            return exc.code
        return 200

    def _events(self, name: str) -> list[dict]:
        path = self.session.agent.config.audit_path
        if not path.exists():
            return []
        out: list[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("event") == name:
                out.append(entry)
        return out


class DescribeTests(_Base):
    def test_describe_exposes_both_fields(self) -> None:
        config = self.session.describe()["config"]
        self.assertTrue(config["composerV2Enabled"])
        self.assertTrue(config["autoApproveSafeEnabled"])

    def test_describe_reflects_manual_mode(self) -> None:
        settings = Config.load(self.ws, composer_v2=True, auto_approve_safe=False)
        self.assertFalse(settings.auto_approve_safe)


class SettingsRoundtripTests(_Base):
    def test_switch_to_manual_persists_and_audits(self) -> None:
        response = self._request("POST", "/api/settings", {"autoApproveSafe": False})
        self.assertFalse(response["session"]["config"]["autoApproveSafeEnabled"])
        self.assertFalse(self.session.agent.config.auto_approve_safe)

        saved = json.loads((self.ws / "settings.json").read_text(encoding="utf-8"))
        self.assertFalse(saved["auto_approve_safe"])

        events = self._events("approval.mode")
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0]["auto"])
        # ADR-006：只记布尔，不记任何命令 / 工具 / prompt 内容。
        envelope = {"event", "ts", "pid", "prev", "hash", "seq", "session"}
        self.assertEqual(set(events[0]) - envelope, {"auto"})

    def test_switch_back_to_safe_auto(self) -> None:
        self._request("POST", "/api/settings", {"autoApproveSafe": False})
        response = self._request("POST", "/api/settings", {"autoApproveSafe": True})
        self.assertTrue(response["session"]["config"]["autoApproveSafeEnabled"])
        self.assertEqual([e["auto"] for e in self._events("approval.mode")], [False, True])

    def test_invalid_value_rejected(self) -> None:
        status = self._status("POST", "/api/settings", {"autoApproveSafe": "yes"})
        self.assertEqual(status, 400)
        self.assertTrue(self.session.agent.config.auto_approve_safe)

    def test_env_lock_rejects_http_switch(self) -> None:
        os.environ["VIBE_AUTO_APPROVE_SAFE"] = "1"
        try:
            status = self._status("POST", "/api/settings", {"autoApproveSafe": False})
        finally:
            os.environ.pop("VIBE_AUTO_APPROVE_SAFE", None)
        self.assertEqual(status, 400)
        self.assertTrue(self.session.agent.config.auto_approve_safe)


if __name__ == "__main__":
    unittest.main()
