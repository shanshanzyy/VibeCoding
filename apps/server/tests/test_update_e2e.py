"""客户端自动更新端到端验收。

## 为什么单独立一组

现有测试各自锁一段：`agent_core/tests/test_update.py` 测内核纯逻辑，
`test_update_http.py` 测本地镜像与失败路径，`apps/desktop/tests` 测壳的
路径校验与 pending 记账，`apps/server/tests/test_releases.py` 测发布台账。

**没有一处**把「治理面真实发布 → 客户端真实 HTTP 拉清单 → 本地公钥验签
→ 下载安装包 → sha256/size 校验 → 落盘 staging」串起来跑一遍。各段单测
全绿、整条链路却可能接不上（字段名漂移、签名负载口径不同、url 解析分支
走错），这类缝只有真跑才看得见。

## 边界

- **不覆盖 enroll 状态机**：更新检查端点本就是公开的（`AUTH_OPTIONAL`），
  enroll 属于「治理面接入」，不是更新链路本身；这里用 owner 令牌直接调，
  走的仍是真实 HTTP 与真实签名。
- **不覆盖桌面壳 spawn 安装器**：不是自动化该干的事，
  `apps/desktop/tests/update-path.test.js` 与 `update-pending.test.js`
  已锁住路径形态与 pending 记账。
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.support import bootstrap_and_login, make_config

from agent_core.update.service import UpdateOptions, UpdateService
from vibe_server.app import build_app
from vibe_server.httpd import VibeHandler

# 假安装包：只要字节稳定，能校验 sha256/size 即可，不需要真的是 PE 文件。
PACKAGE = b"MZ" + bytes(range(256)) * 64
TAMPERED = b"tampered payload, not the signed artifact"


class _PackageHandler(BaseHTTPRequestHandler):
    """按路径发字节：/good 发真包，/bad 发被替换的包。"""

    def do_GET(self) -> None:  # noqa: N802 —— BaseHTTPRequestHandler 约定
        body = TAMPERED if self.path.startswith("/bad") else PACKAGE
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _HttpUpdater:
    """把 GovernanceClient 的取数方法换成一个真 HTTP 调用。

    `UpdateService` 只要求 `check_client_update(**query)` 返回 mapping，
    所以这里不需要造完整客户端；请求本身仍打真实治理面。
    """

    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def check_client_update(self, **query: str) -> dict:
        url = self.base + "/api/v1/client/updates/check?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + self.token}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))


def _json_request(url: str, token: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


class UpdateEndToEndTests(unittest.TestCase):
    """两个用例按顺序跑：先验成功链路，再验篡改必须拒绝。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = Path(tempfile.mkdtemp(prefix="vibe-update-e2e-"))
        cls.app = build_app(make_config(cls.root))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), VibeHandler)
        cls.server.app = cls.app
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

        cls.packages = ThreadingHTTPServer(("127.0.0.1", 0), _PackageHandler)
        threading.Thread(target=cls.packages.serve_forever, daemon=True).start()
        cls.package_base = f"http://127.0.0.1:{cls.packages.server_address[1]}"

        session = bootstrap_and_login(cls.app)
        cls.token = session["accessToken"]
        cls.pubkey = _json_request(cls.base + "/api/v1/client/releases", cls.token)["pubkey"]

    @classmethod
    def tearDownClass(cls) -> None:
        for server in (cls.server, cls.packages):
            server.shutdown()
            server.server_close()

    # ------------------------------------------------------------------ 工具
    def _publish(self, payload: dict) -> dict:
        return _json_request(self.base + "/api/v1/client/releases", self.token, payload)

    def _service(self, name: str) -> UpdateService:
        options = UpdateOptions(
            updates_dir=self.root / name,
            channel="stable",
            current_version="0.0.1",
            pubkey_override=json.dumps(self.pubkey),
            platform="windows",
            arch="x64",
        )
        return UpdateService(options, client=_HttpUpdater(self.base, self.token))

    # ------------------------------------------------------------------ 用例
    def test_1_publish_check_download_roundtrip(self) -> None:
        """治理面发布 → 客户端检查 → 下载 → 验签与校验和全链路。"""
        digest = hashlib.sha256(PACKAGE).hexdigest()
        created = self._publish({
            "version": "9.9.9",
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "sha256": digest,
            "size": len(PACKAGE),
            "url": self.package_base + "/good.exe",
            "notes": "E2E good",
        })
        self.assertEqual(created["version"], "9.9.9")
        # 服务端签名必须落在发布记录里，客户端才有东西可验。
        self.assertTrue(str(created.get("signature") or ""))
        self.assertTrue(str(created.get("pubkeyKid") or ""))

        service = self._service("good")
        checked = service.check(auto=False)
        self.assertEqual(checked["status"], "available", checked)
        self.assertEqual(checked["version"], "9.9.9")
        self.assertEqual(checked["source"], "governance")

        downloaded = service.download()
        staged = Path(downloaded["stagingPath"])
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_bytes(), PACKAGE)
        self.assertEqual(downloaded["size"], len(PACKAGE))
        self.assertEqual(downloaded["source"], "governance")
        # staging 文件按版本命名，壳据此做形态校验。
        self.assertIn("9.9.9", staged.name)

    def test_2_tampered_artifact_is_rejected(self) -> None:
        """清单签名合法但包被换掉：必须按 sha256 拒绝，且不留下 staging 文件。"""
        # 发布时说好的是另一个包的哈希，下载到的却是 TAMPERED。
        self._publish({
            "version": "9.9.10",
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "sha256": hashlib.sha256(PACKAGE).hexdigest(),
            "size": len(PACKAGE),
            "url": self.package_base + "/bad.exe",
            "notes": "E2E tampered",
        })

        service = self._service("bad")
        checked = service.check(auto=False)
        self.assertEqual(checked["version"], "9.9.10", checked)

        with self.assertRaises(Exception) as ctx:
            service.download()
        message = str(ctx.exception)
        # 先 size 后 sha256 都是正确拦截；这里只要求「说清是校验问题」。
        self.assertTrue(
            any(word in message.lower() for word in ("sha256", "校验", "不符", "size")),
            f"拒绝原因没说清是校验问题：{message}",
        )
        leftovers = list((self.root / "bad").glob("*.exe"))
        self.assertEqual(leftovers, [], f"校验失败的包不该留在 staging：{leftovers}")

    def test_3_missing_pubkey_fails_closed(self) -> None:
        """没有可信公钥时，即使治理面给了合法签名，也必须判「不可更新」。"""
        self._publish({
            "version": "9.9.12",
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "sha256": hashlib.sha256(PACKAGE).hexdigest(),
            "size": len(PACKAGE),
            "url": self.package_base + "/good.exe",
            "notes": "E2E no pubkey",
        })
        # 传 "{}" 而不是空串：load_pubkey("") 会回落到构建期内置公钥或环境变量，
        # 这台机器上是否恰好有那把钥匙不该影响本用例结论。
        options = UpdateOptions(
            updates_dir=self.root / "nokey",
            channel="stable",
            current_version="0.0.1",
            pubkey_override="{}",
            platform="windows",
            arch="x64",
        )
        service = UpdateService(options, client=_HttpUpdater(self.base, self.token))
        checked = service.check(auto=False)
        self.assertNotEqual(checked["status"], "available", checked)
        self.assertFalse(checked["update"], checked)
        with self.assertRaises(Exception):
            service.download()


if __name__ == "__main__":
    unittest.main()
