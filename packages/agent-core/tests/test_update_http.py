"""宿主更新端点（`/api/update/*`）的 HTTP 层测试。

**不发真实网络请求**：更新源只配来路明确的本地镜像目录（裸路径，由
`update/download.py` 直接读文件），治理面通道不接线（`VIBE_SERVER_URL` 为空
→ `session.governance is None`），因此 check 的取源只落在本地文件上。

签名夹具复用同目录 `test_update.py` 的测试密钥与 `make_document()` —— 那把
RSA-2048 只用于测试，与任何真实发布通道无关（见该文件模块头）。这里不重复
实现签名，是因为本文件要验的是 **HTTP 层**（状态码 / 降级 / 字段一致性），
验签数学已由 `test_update.py` 单独覆盖。
"""

import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from agent_core.config import Config
from agent_core.host.server import HostServer
from agent_core.llm import ChatResponse
from tests.test_update import _public_document, make_document


class Client:
    """最小客户端桩：本文件不跑对话，只为满足 Session 的依赖。"""

    supports_native_tools = True

    def chat(self, *args, **kwargs):
        return ChatResponse(content="{}")


def _write_mirror(root: Path, document: dict, channel: str = "stable") -> Path:
    path = root / channel / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class UpdateHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.updates = root / "updates"
        self.mirror = root / "mirror"

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------ 夹具
    def _start(self, **env_overrides):
        """启动宿主。

        显式给出全部 `VIBE_UPDATE_*` 变量，测试结果不随开发机/CI 的既有环境漂移；
        落盘目录指到临时目录，绝不写 `~/.vibe/updates`。
        """
        env = {
            "VIBE_UPDATE_CHANNEL": "stable",
            "VIBE_UPDATE_URL": "",
            "VIBE_UPDATE_DISABLE": "0",
            "VIBE_UPDATE_CHECK_ON_START": "1",
            "VIBE_UPDATE_MAX_BYTES": str(1024 * 1024),
            "VIBE_UPDATE_DIR": str(self.updates),
            "VIBE_UPDATE_PUBKEY": "",
        }
        env.update(env_overrides)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

        host = HostServer(
            Config.load(self.workspace, index_watch=False, memory_enabled=False),
            port=0,
            client=Client(),
        )
        host.start_background()
        self.addCleanup(host.shutdown)
        self.host = host
        return host

    def _request(self, method: str, path: str, body=None, raw: bytes | None = None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.host.port}{path}",
            data=data,
            method=method,
            headers={
                "X-Vibe-Token": self.host.guard.token,
                "Content-Type": "application/json",
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def _signed_manifest(self, **overrides) -> dict:
        """一份已签名的清单。平台/架构留空 = 不限，换台机器跑也不会误判「不适配」。"""
        params = {"version": "999.0.0", "platform": "", "arch": ""}
        params.update(overrides)
        return make_document(**params)

    # ------------------------------------------------------------ check
    def test_check_reports_available_and_status_agrees(self):
        _write_mirror(self.mirror, self._signed_manifest())
        self._start(
            VIBE_UPDATE_URL=str(self.mirror),
            VIBE_UPDATE_PUBKEY=json.dumps(_public_document()),
        )

        code, view = self._request("GET", "/api/update/check?auto=0")
        self.assertEqual(code, 200)
        self.assertEqual(view["status"], "available")
        self.assertTrue(view["update"])
        self.assertFalse(view["disabled"])
        self.assertEqual(view["version"], "999.0.0")
        self.assertEqual(view["source"], "local")
        self.assertTrue(str(view["reason"] or "").strip())

        # 状态端点读的是同一份落盘的 UpdateState，结论必须与 check 一致。
        code, status = self._request("GET", "/api/update/status")
        self.assertEqual(code, 200)
        self.assertEqual(status["status"], "available")
        self.assertEqual(status["availableVersion"], "999.0.0")
        self.assertTrue(status["ok"])

    def test_check_idle_respects_startup_switch_and_passes_auto(self):
        # 没有治理面、没有镜像：手动检查只能是「无可用来源」，不是 failed。
        self._start(VIBE_UPDATE_CHECK_ON_START="0")

        code, auto_view = self._request("GET", "/api/update/check")
        self.assertEqual(code, 200)
        self.assertEqual(auto_view["status"], "idle")
        self.assertFalse(auto_view["update"])
        self.assertFalse(auto_view["disabled"])
        self.assertIn("启动自动检查已关闭", auto_view["reason"])

        # auto=0 绕开「启动静默检查」开关，真正走一次取源（仍不发网络请求）。
        code, manual_view = self._request("GET", "/api/update/check?auto=0")
        self.assertEqual(code, 200)
        self.assertEqual(manual_view["status"], "idle")
        self.assertFalse(manual_view["update"])
        self.assertTrue(str(manual_view["reason"] or "").strip())

        code, status = self._request("GET", "/api/update/status")
        self.assertEqual(code, 200)
        self.assertEqual(status["status"], "idle")

    def test_disabled_check_degrades_instead_of_500(self):
        _write_mirror(self.mirror, self._signed_manifest())
        self._start(
            VIBE_UPDATE_DISABLE="1",
            VIBE_UPDATE_URL=str(self.mirror),
            VIBE_UPDATE_PUBKEY=json.dumps(_public_document()),
        )

        code, view = self._request("GET", "/api/update/check")
        self.assertEqual(code, 200)  # 关闭更新是正常状态，不是服务端故障
        self.assertEqual(view["status"], "idle")
        self.assertTrue(view["disabled"])
        self.assertFalse(view["update"])
        self.assertIn("自动更新已禁用", view["reason"])

        code, status = self._request("GET", "/api/update/status")
        self.assertEqual(code, 200)
        self.assertTrue(status["disabled"])
        self.assertEqual(status["status"], "idle")

    def test_missing_pubkey_is_failed_with_readable_reason(self):
        _write_mirror(self.mirror, self._signed_manifest())
        self._start(VIBE_UPDATE_URL=str(self.mirror), VIBE_UPDATE_PUBKEY="")

        # 源码树里构建期内置公钥为空；显式锁住它，避免发行版构建里跑测试时误判。
        with mock.patch("agent_core.update._builtin.PUBKEY", None), mock.patch(
            "agent_core.update.keys.BUILTIN_PUBKEY", None
        ):
            code, view = self._request("GET", "/api/update/check?auto=0")
        self.assertEqual(code, 200)
        self.assertEqual(view["status"], "failed")
        self.assertFalse(view["ok"])
        self.assertFalse(view["update"])
        self.assertIn("验签", view["reason"])  # 原因可读，而不是一句内部错误

        code, status = self._request("GET", "/api/update/status")
        self.assertEqual(code, 200)
        self.assertEqual(status["status"], "failed")
        self.assertTrue(str(status["lastError"] or "").strip())

    # ------------------------------------------------------------ download
    def test_download_rejected_when_no_release(self):
        self._start()  # 无镜像、无治理面

        code, body = self._request("POST", "/api/update/download", {"version": "999.0.0"})
        self.assertEqual(code, 400)
        self.assertEqual(body["kind"], "no_release")
        self.assertTrue(str(body["error"] or "").strip())

    def test_download_rejects_malformed_body(self):
        self._start()

        # 非法 JSON：请求体解析错误按客户端错误回 400，不能是 500。
        code, body = self._request("POST", "/api/update/download", raw=b"{not-json")
        self.assertEqual(code, 400)
        self.assertIn("JSON", body["error"])

        # 合法 JSON 但不是对象：按「没有版本号」处理，同样 400。
        code, body = self._request("POST", "/api/update/download", raw=b"[]")
        self.assertEqual(code, 400)
        self.assertEqual(body["kind"], "no_release")


if __name__ == "__main__":
    unittest.main()
