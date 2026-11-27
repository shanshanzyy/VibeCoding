"""客户端版本发布与更新检查（M9）的接口测试。

覆盖四类风险，都是「不报错但很危险」的那种：

1. **信任链泄露**。发布私钥一旦出现在任何响应里，任何人都能伪造更新清单。
   这里对 publish / list / check 三处响应做「无 `d`」断言。
2. **权限边界**。`release:write` 只有组织所有者有；开发者和匿名必须被挡在
   publish / revoke 之外。反过来 `check` 是公开端点 —— 未接入治理面的客户端
   也要能查更新，所以它必须匿名可访问。
3. **灰度语义**。0% 不能放行任何人、100% 不需要设备标识、`minVersion`
   要能把版本钉死在强制升级上。这三条搞反都会静默地「多发/少发」更新。
4. **字段校验**。缺 sha256 / size<=0 / 非法 channel 必须是 400，
   否则会把一条坏清单签进库里，客户端拿到后验签失败或根本装不上。

密钥在这里预生成一次并写进每个用例自己的 data_dir，避免每个用例都付一次
2048 位 keygen 的代价（`ReleaseService` 的密钥本来就在磁盘上按需加载）。
"""

from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from tests.support import (
    TempDirTestCase,
    actor_of,
    bootstrap_and_login,
    http_get,
    serve_app,
)

from vibe_server import rbac
from vibe_server.api.routes import API
from vibe_server.release_keys import ReleaseKey, default_key_path, generate

#: 合法 sha256（64 位小写十六进制）。内容不重要，形态才重要。
SHA256 = "a" * 64

_KEY: ReleaseKey | None = None


def _shared_key() -> ReleaseKey:
    """整个模块共用一对预生成密钥（懒加载，只在跑这组用例时才付 keygen）。"""
    global _KEY
    if _KEY is None:
        _KEY = generate()
    return _KEY


# --------------------------------------------------------------------------- HTTP 工具
def http_post(base: str, path: str, payload: dict, *, token: str = "") -> tuple[int, Any]:
    """POST 一个 JSON 体，4xx/5xx 也当正常结果返回（权限拒绝正是被测对象）。"""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


# --------------------------------------------------------------------------- 用例
class ReleasesApiTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        key_path = default_key_path(self.config.data_dir)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(_shared_key().to_json(), encoding="utf-8")
        self.app = self.make_app()
        self.base = serve_app(self, self.app)
        self.session = bootstrap_and_login(self.app)
        self.owner_token = self.session["accessToken"]
        self.owner = actor_of(self.app, self.owner_token)

    # ---------------------------------------------------------------- 夹具
    def _developer_token(self) -> str:
        """造一个已落在默认团队里的开发者（有 release:read，没有 release:write）。"""
        team_id = str(self.app.store.find_team_by_slug("default")["id"])
        enrollment = self.app.auth_service.create_enrollment(
            actor=self.owner, team_id=team_id, role=rbac.ROLE_DEVELOPER
        )
        dev = self.app.auth_service.register_with_enrollment(
            enrollment_token=enrollment["enrollmentToken"],
            email="dev@corp.example",
            password="Str0ng!Passw0rd",
            device_name="dev-device",
            platform="test",
            fingerprint="fp-dev-release",
        )
        return dev["accessToken"]

    def _payload(self, **overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "version": "1.2.0",
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "url": "/api/v1/client/packages/vibe-1.2.0.exe",
            "sha256": SHA256,
            "size": 1024,
            "notes": "test release",
            "rolloutPercent": 100,
        }
        body.update(overrides)
        return body

    def _publish(self, **overrides: Any) -> dict[str, Any]:
        status, body = http_post(
            self.base, API + "/client/releases", self._payload(**overrides), token=self.owner_token
        )
        self.assertEqual(status, 201, body)
        return body

    def _check(self, **params: Any) -> tuple[int, dict[str, Any]]:
        query = {
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "current": "1.0.0",
        }
        query.update(params)
        status, body, _headers = http_get(
            self.base, API + "/client/updates/check?" + urllib.parse.urlencode(query)
        )
        return status, json.loads(body)

    def _get_json(self, path: str, *, token: str = "") -> tuple[int, dict[str, Any]]:
        status, body, _headers = http_get(self.base, path, token=token)
        return status, json.loads(body)

    def _assert_no_private_key(self, payload: Any) -> None:
        """递归确认响应里没有私钥指数 `d`（JWK 私钥的关键字段）。"""
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn('"d":', text)
        self.assertNotIn("'d':", text)

    # ---------------------------------------------------- 1. 发布 → 检查命中
    def test_publish_then_check_returns_signed_manifest(self) -> None:
        created = self._publish()

        self.assertTrue(created["signature"])
        self.assertTrue(created["pubkeyKid"])
        self.assertEqual(created["rolloutPercent"], 100)
        self._assert_no_private_key(created)

        status, body = self._check()
        self.assertEqual(status, 200, body)
        self.assertTrue(body["update"])
        self.assertTrue(body["eligible"])
        self.assertEqual(body["reason"], "available")
        self.assertEqual(body["pubkeyKid"], created["pubkeyKid"])
        self.assertEqual(body["rollout"], {"percent": 100, "matched": True})
        self.assertEqual(body["release"]["signature"], created["signature"])
        self.assertEqual(body["release"]["version"], "1.2.0")
        self._assert_no_private_key(body)

    def test_release_list_exposes_only_public_key(self) -> None:
        self._publish()

        status, body = self._get_json(API + "/client/releases", token=self.owner_token)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["pubkey"]["n"])
        self.assertEqual(body["pubkey"]["e"], "AQAB")
        self.assertNotIn("d", body["pubkey"])
        self.assertEqual(len(body["releases"]), 1)
        self._assert_no_private_key(body)

    # ---------------------------------------------------------------- 2. 权限
    def test_publish_requires_token(self) -> None:
        status, body = http_post(self.base, API + "/client/releases", self._payload())
        self.assertEqual(status, 401, body)

    def test_publish_rejected_for_developer(self) -> None:
        status, body = http_post(
            self.base,
            API + "/client/releases",
            self._payload(),
            token=self._developer_token(),
        )
        self.assertEqual(status, 403, body)

    def test_revoke_requires_write_permission(self) -> None:
        created = self._publish()
        path = API + "/client/releases/revoke"

        status, body = http_post(self.base, path, {"id": created["id"]})
        self.assertEqual(status, 401, body)

        status, body = http_post(
            self.base, path, {"id": created["id"]}, token=self._developer_token()
        )
        self.assertEqual(status, 403, body)

        # 被拒后不能有副作用：版本仍然可命中。
        _status, checked = self._check()
        self.assertTrue(checked["update"])

    def test_check_is_public(self) -> None:
        status, body = self._check()
        self.assertEqual(status, 200, body)
        self.assertFalse(body["update"])
        self.assertEqual(body["reason"], "no_release")

    # ------------------------------------------------------------ 3. 版本比对
    def test_same_version_is_up_to_date(self) -> None:
        self._publish(version="1.2.0")

        status, body = self._check(current="1.2.0")
        self.assertEqual(status, 200, body)
        self.assertFalse(body["update"])
        self.assertFalse(body["eligible"])
        self.assertEqual(body["reason"], "up_to_date")

    def test_newer_version_offers_update(self) -> None:
        self._publish(version="1.2.0")

        status, body = self._check(current="1.1.9")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["update"])
        self.assertEqual(body["release"]["version"], "1.2.0")

    # ---------------------------------------------------------------- 4. 灰度
    def test_zero_rollout_excludes_every_device(self) -> None:
        self._publish(rolloutPercent=0)

        for device in ("", "device-alpha", "device-beta"):
            with self.subTest(device=device):
                status, body = self._check(device=device)
                self.assertEqual(status, 200, body)
                self.assertFalse(body["update"])
                self.assertFalse(body["eligible"])
                self.assertEqual(body["reason"], "not_in_rollout")
                self.assertEqual(body["rollout"], {"percent": 0, "matched": False})

    def test_full_rollout_matches_without_device(self) -> None:
        self._publish(rolloutPercent=100)

        status, body = self._check()
        self.assertEqual(status, 200, body)
        self.assertTrue(body["update"])
        self.assertTrue(body["rollout"]["matched"])

    def test_min_version_forces_mandatory(self) -> None:
        self._publish(version="1.2.0", minVersion="1.2.0", rolloutPercent=100)

        status, body = self._check(current="1.0.0")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["update"])
        self.assertTrue(body["mandatory"])

    # ---------------------------------------------------------------- 5. 撤销
    def test_revoke_hides_release_from_check(self) -> None:
        created = self._publish()

        status, body = http_post(
            self.base,
            API + "/client/releases/revoke",
            {"id": created["id"]},
            token=self.owner_token,
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["revoked"])

        status, checked = self._check()
        self.assertEqual(status, 200, checked)
        self.assertFalse(checked["update"])
        self.assertEqual(checked["reason"], "no_release")
        self.assertIsNone(checked["release"])

    # ------------------------------------------------------------ 6. 字段校验
    def test_missing_sha256_is_rejected(self) -> None:
        payload = self._payload()
        payload.pop("sha256")
        status, body = http_post(
            self.base, API + "/client/releases", payload, token=self.owner_token
        )
        self.assertEqual(status, 400, body)

    def test_non_positive_size_is_rejected(self) -> None:
        for size in (0, -1):
            with self.subTest(size=size):
                status, body = http_post(
                    self.base,
                    API + "/client/releases",
                    self._payload(size=size),
                    token=self.owner_token,
                )
                self.assertEqual(status, 400, body)

    def test_illegal_channel_is_rejected(self) -> None:
        status, body = http_post(
            self.base,
            API + "/client/releases",
            self._payload(channel="nightly"),
            token=self.owner_token,
        )
        self.assertEqual(status, 400, body)


if __name__ == "__main__":
    unittest.main()
