"""本地分发（M35-C）的 host 端点测试。

三条契约：

1. **默认关 = 与未实现前一致**：`GET/POST /api/distribution` 一律 400，
   `describe().config.distributionEnabled` 为 False；
2. **开启后是用户本人动作**：导出 → 预览 → 导入全链路可用，冲突给 409/400
   且带 `code`，密钥与签名策略随手保存立即生效；
3. **设置页不回显明文**：`distributionKey` 只回「已设置 / 掩码」，
   短于 16 字符直接 400。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.agents.profile import AgentProfile  # noqa: E402
from agent_core.agents.store import AgentStore, default_store_path  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.host.settings import load_settings  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402


class _DistributionHostFixture(unittest.TestCase):
    enabled = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ws = (root / "ws").resolve()
        self.ws.mkdir()
        self.settings_file = root / "settings.json"
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        os.environ["VIBE_SETTINGS"] = str(self.settings_file)

        store = AgentStore.load(default_store_path(self.ws))
        store.upsert(AgentProfile(id="alpha", name="Alpha"))
        store.save()

        config = replace(Config.load(self.ws), distribution_enabled=self.enabled)
        self.host = HostServer(
            config, port=0, client=FakeClient([[("list_dir", {})], "好的。"])
        )
        self.host.start_background()
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.host.shutdown()
        if self._saved_settings is None:
            os.environ.pop("VIBE_SETTINGS", None)
        else:
            os.environ["VIBE_SETTINGS"] = self._saved_settings
        self._tmp.cleanup()

    def _request(self, path: str, *, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-Vibe-Token", self.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        return self._opener.open(request, timeout=10)

    def _error(self, path: str, *, method: str = "GET", body: dict | None = None) -> dict:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request(path, method=method, body=body)
        return json.loads(ctx.exception.read().decode("utf-8"))


class DistributionClosedTests(_DistributionHostFixture):
    enabled = False

    def test_status_is_400_when_disabled(self) -> None:
        payload = self._error("/api/distribution")
        self.assertIn("未启用", payload["error"])

    def test_every_action_is_400_when_disabled(self) -> None:
        for action in ("export", "inspect", "import", "index", "install"):
            with self.subTest(action=action):
                payload = self._error(
                    f"/api/distribution/{action}", method="POST", body={"kind": "agents"}
                )
                self.assertIn("未启用", payload["error"])

    def test_describe_reports_disabled(self) -> None:
        with self._request("/api/state") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertFalse(data["config"]["distributionEnabled"])


class DistributionOpenTests(_DistributionHostFixture):
    enabled = True

    def test_status_reports_capabilities(self) -> None:
        with self._request("/api/distribution") as response:
            data = json.loads(response.read().decode("utf-8"))
        self.assertTrue(data["enabled"])
        self.assertEqual(data["kinds"], ["agents", "skills", "extensions"])
        self.assertEqual(data["workspace"], str(self.ws))
        self.assertFalse(data["keySet"])
        self.assertFalse(data["requireSigned"])

    def test_export_inspect_import_roundtrip(self) -> None:
        out = self._tmp.name + "/agents.vibepkg"
        with self._request(
            "/api/distribution/export",
            method="POST",
            body={"kind": "agents", "path": out},
        ) as response:
            exported = json.loads(response.read().decode("utf-8"))
        self.assertEqual(exported["count"], 1)
        self.assertFalse(exported["signed"])

        with self._request(
            "/api/distribution/inspect", method="POST", body={"path": out}
        ) as response:
            inspected = json.loads(response.read().decode("utf-8"))
        self.assertEqual(inspected["kind"], "agents")
        self.assertEqual(inspected["items"][0]["id"], "alpha")
        self.assertFalse(inspected["needsKey"])

        conflict = self._error(
            "/api/distribution/import", method="POST", body={"path": out}
        )
        self.assertEqual(conflict["code"], "conflict")

        with self._request(
            "/api/distribution/import",
            method="POST",
            body={"path": out, "overwrite": True},
        ) as response:
            imported = json.loads(response.read().decode("utf-8"))
        self.assertEqual(imported["installed"], ["alpha"])
        self.assertEqual(imported["replaced"], ["alpha"])

    def test_tampered_package_is_rejected_with_code(self) -> None:
        out = self._tmp.name + "/agents.vibepkg"
        self._request(
            "/api/distribution/export", method="POST", body={"kind": "agents", "path": out}
        ).close()
        raw = Path(out).read_bytes()
        Path(out).write_bytes(raw[:-8] + b"tampered")
        payload = self._error(
            "/api/distribution/import", method="POST", body={"path": out}
        )
        self.assertIn("code", payload)

    def test_settings_key_is_masked_and_enables_signing(self) -> None:
        secret = "0123456789abcdef"
        with self._request(
            "/api/settings", method="POST", body={"distributionKey": secret}
        ) as response:
            raw = response.read().decode("utf-8")
        self.assertNotIn(secret, raw)
        self.assertEqual(load_settings(self.settings_file)["distribution_key"], secret)

        with self._request("/api/settings") as response:
            settings = json.loads(response.read().decode("utf-8"))
        self.assertTrue(settings["distributionKeySet"])
        self.assertNotEqual(settings["distributionKeyMasked"], secret)
        self.assertNotIn("distributionKey", settings)

        out = self._tmp.name + "/signed.vibepkg"
        with self._request(
            "/api/distribution/export",
            method="POST",
            body={"kind": "agents", "path": out, "sign": True},
        ) as response:
            exported = json.loads(response.read().decode("utf-8"))
        self.assertTrue(exported["signed"])
        with self._request(
            "/api/distribution/inspect", method="POST", body={"path": out}
        ) as response:
            inspected = json.loads(response.read().decode("utf-8"))
        self.assertEqual(inspected["signature"], "valid")

    def test_short_key_and_require_signed_and_clear(self) -> None:
        payload = self._error(
            "/api/settings", method="POST", body={"distributionKey": "short"}
        )
        self.assertIn("16", payload["error"])

        self._request(
            "/api/settings", method="POST", body={"distributionRequireSigned": True}
        ).close()
        with self._request("/api/settings") as response:
            settings = json.loads(response.read().decode("utf-8"))
        self.assertTrue(settings["distributionRequireSigned"])

        self._request(
            "/api/settings", method="POST", body={"distributionKeyClear": True}
        ).close()
        with self._request("/api/settings") as response:
            settings = json.loads(response.read().decode("utf-8"))
        self.assertFalse(settings["distributionKeySet"])


if __name__ == "__main__":
    unittest.main()
