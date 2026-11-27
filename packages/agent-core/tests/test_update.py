"""客户端自动更新内核（M9）的单元测试。

**只测内核，不碰真实网络、不落家目录、不执行安装器。**

签名输入怎么造：产品实现是 `manifest.py` L44-67 的 `core_of()` + L65-67
`signing_input()`，序列化直接复用 `governance/protocol.py` L37-41 的 `canonical()`
（`json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)`）。
本文件里的 `_signing_input()` 按服务端 `vibe_server/releases.py` L104-125
（`manifest_core` / `signing_input`）**独立重写**一遍，而不是调用产品函数 ——
否则「测试用产品代码算摘要、产品再用同一份代码验签」就成了循环论证。
`test_signing_input_matches_server_construction` 把这两份实现锁在一起。

关于密钥：下面这把 RSA-2048 密钥**只用于测试**（生成方式与服务端
`vibe_server/release_keys.py::generate()` 相同），它没有任何生产用途，
也不对应任何真实发布通道。仓库里不存在生产私钥。
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_core.errors import UpdateError
from agent_core.governance.client import NotEnrolled
from agent_core.update import download, keys, manifest, service, source

# --------------------------------------------------------------------------- 测试密钥
# TEST-ONLY：2048 位 RSA，仅用于本文件的签名/验签用例。**不是生产密钥。**
_TEST_N = (
    "jaBWMq-V33QxpII25SqIBb5Jew6QTZWEJAfoYc2PxWh7qszc21mViGyL2qNKVmLOxj0wrWfJCKeuiZWP1V-"
    "g3ujvp-ltUzGLjCBY2PVFu2lxNp8RNogtF1GaPPjby_kdjMr1iVxv_kv-npusPTy-maXcdA_KIKjP9ZL0GIhT"
    "okGuPDa-bmjQ9DesovX0PSj6SWgXeMgn2Agqcra0FId3GTk20gatg1Y3ZolxhQwllKQzHe_qXKXfAWwub_-u-"
    "Oxeoc1Atb9uBEcjDrN9IodcmRwpy6ZoBhZEyuqC9QuiIbzPHMGVrK6ILvy-LgJ9lxdqpCLkHYl4hE8TRpBQA9"
    "_FJQ"
)
_TEST_E = "AQAB"
_TEST_D = (
    "D16WltKPm7Ey5Uz3oyAIpJhAG4QllzMsz3IyPvw9aCl3aOjpkOkPEr_g34h3--77d0T9tYZ9U8dKvYXxwYYA"
    "DHYlR_N2Q0stqeElczS5mBCQfOJ_TjaHWi_8t-Az44C0kGptggt6NekjsoJnYI_pM_3Cx6-iT7AHks7GAaw4"
    "aJ5kYVz8e7Y3LknB7rozYF7EdBKL2CWfAnKYf_YQkDyBShWAVDGY8ELN40x4iyAXgjAWczQ80SuYz0na0Oqs"
    "M4yFynmTgG3kq3X64IBVjCQk7E8ZeuXYPLVMnPM9J1Nk3UP2582IugXN_w5KwRrJd7ep9iMo7oiPYRw9L9bX"
    "uYSVgw"
)
_TEST_KID = "5b67aa204eb12326"

# PKCS#1 v1.5 的 DigestInfo 前缀（SHA-256），RFC 8017 §9.2。
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")

_PAYLOAD = b"vibe-agent-installer-payload"
_PAYLOAD_SHA = hashlib.sha256(_PAYLOAD).hexdigest()


def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64url(text: str) -> bytes:
    import base64

    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _key_int(text: str) -> int:
    return int.from_bytes(_unb64url(text), "big")


def _sign(data: bytes) -> bytes:
    """RS256 签名（与服务端 `ReleaseKey.sign` 同一算法，仅测试用）。"""
    n, d = _key_int(_TEST_N), _key_int(_TEST_D)
    size = (n.bit_length() + 7) // 8
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(data).digest()
    padding = size - len(digest_info) - 3
    encoded = b"\x00\x01" + b"\xff" * padding + b"\x00" + digest_info
    return pow(int.from_bytes(encoded, "big"), d, n).to_bytes(size, "big")


def _public_document() -> dict:
    return {"kty": "RSA", "n": _TEST_N, "e": _TEST_E, "kid": _TEST_KID, "alg": "RS256"}


def _another_public_document() -> dict:
    """另一把「形状合法」的公钥（仅用于区分优先级，不能验本文件的签名）。"""
    n = _key_int(_TEST_N) ^ 1  # 保持 2048 位，只改最低位
    raw = n.to_bytes(256, "big")
    return {
        "kty": "RSA",
        "n": _b64url(raw),
        "e": _TEST_E,
        "kid": keys.pubkey_kid(n, 65537),
        "alg": "RS256",
    }


def _signing_input(core: dict) -> bytes:
    """被签名字节的独立实现：字段与默认值对齐 manifest.py L44-67。"""
    row = {
        "version": str(core.get("version") or ""),
        "channel": str(core.get("channel") or ""),
        "platform": str(core.get("platform") or ""),
        "arch": str(core.get("arch") or ""),
        "sha256": str(core.get("sha256") or ""),
        "size": int(core.get("size") or 0),
        "notes": str(core.get("notes") or ""),
        "mandatory": bool(core.get("mandatory")),
        "minVersion": str(core.get("minVersion") or ""),
        "seq": int(core.get("seq") or 0),
    }
    return json.dumps(
        row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def make_document(
    *,
    version: str = "2.0.0",
    channel: str = "stable",
    platform: str = "windows",
    arch: str = "x64",
    sha256: str = _PAYLOAD_SHA,
    size: int = len(_PAYLOAD),
    notes: str = "",
    mandatory: bool = False,
    min_version: str = "",
    seq: int = 7,
    url: str = "",
    rollout_percent: int = 100,
    revoked_at: int | None = None,
    pubkey_kid: str = _TEST_KID,
    signature: str | None = None,
) -> dict:
    """构造一份清单文档；默认用测试密钥签好。"""
    core = {
        "version": version,
        "channel": channel,
        "platform": platform,
        "arch": arch,
        "sha256": sha256,
        "size": size,
        "notes": notes,
        "mandatory": mandatory,
        "minVersion": min_version,
        "seq": seq,
    }
    document = {**core, "url": url, "rolloutPercent": rollout_percent}
    if revoked_at is not None:
        document["revokedAt"] = revoked_at
    if pubkey_kid:
        document["pubkeyKid"] = pubkey_kid
    document["signature"] = (
        _b64url(_sign(_signing_input(core))) if signature is None else signature
    )
    return document


def _write_mirror(root: Path, document: dict, channel: str = "stable") -> Path:
    path = root / channel / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- 清单验签
class ManifestVerifyTests(unittest.TestCase):
    def setUp(self):
        self.pubkey = keys.parse_pubkey(_public_document())

    def test_valid_signature_verifies(self):
        document = make_document()
        verified = manifest.Manifest.from_document(document)
        verified.verify(self.pubkey)
        self.assertEqual(verified.version, "2.0.0")

    def test_signing_input_matches_server_construction(self):
        """测试侧独立构造的字节必须与产品完全一致（含默认值补齐）。"""
        document = make_document(notes="", min_version="", mandatory=False)
        verified = manifest.Manifest.from_document(document)
        expected = _signing_input(document)
        self.assertEqual(verified.signing_input(), expected)
        self.assertEqual(manifest.signing_input(document), expected)

    def test_tampered_signature_rejected(self):
        document = make_document()
        raw = bytearray(_unb64url(document["signature"]))
        raw[-1] ^= 0x01
        document["signature"] = _b64url(bytes(raw))
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(self.pubkey)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_tampered_manifest_rejected(self):
        document = make_document()
        document["version"] = "9.9.9"
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(self.pubkey)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_unknown_kid_rejected(self):
        document = make_document(pubkey_kid="deadbeefdeadbeef")
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(self.pubkey)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_missing_signature_rejected(self):
        document = make_document(signature="")
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(self.pubkey)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_missing_pubkey_fails_closed(self):
        document = make_document()
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(None)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_other_key_does_not_verify(self):
        document = make_document(pubkey_kid="")  # 不声明 kid，直接考数学
        other = keys.parse_pubkey(_another_public_document())
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document).verify(other)
        self.assertEqual(ctx.exception.kind, "signature")

    def test_sha256_wrong_length_rejected_as_shape(self):
        document = make_document(sha256="abc")
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document)
        self.assertEqual(ctx.exception.kind, "shape")

    def test_channel_not_in_whitelist_rejected(self):
        document = make_document(channel="nightly")
        with self.assertRaises(UpdateError) as ctx:
            manifest.Manifest.from_document(document)
        self.assertEqual(ctx.exception.kind, "shape")

    def test_platform_and_arch_matching(self):
        document = make_document(platform="windows", arch="x64")
        verified = manifest.Manifest.from_document(document)
        self.assertTrue(verified.matches(platform="windows", arch="x64"))
        self.assertFalse(verified.matches(platform="darwin", arch="x64"))
        self.assertFalse(verified.matches(platform="windows", arch="arm64"))

    def test_empty_platform_and_arch_mean_any(self):
        verified = manifest.Manifest.from_document(make_document(platform="", arch=""))
        self.assertTrue(verified.matches(platform="linux", arch="arm64"))

    def test_rollout_hundred_parsed(self):
        verified = manifest.Manifest.from_document(make_document(rollout_percent=100))
        self.assertEqual(verified.rollout_percent, 100)

    def test_rollout_zero_is_not_treated_as_full(self):
        """rolloutPercent=0 是合法灰度（谁都不发），不能被 `or 100` 读成全量。"""
        verified = manifest.Manifest.from_document(make_document(rollout_percent=0))
        self.assertEqual(verified.rollout_percent, 0)


# --------------------------------------------------------------------------- 文件名白名单
class PackageFilenameTests(unittest.TestCase):
    def test_valid_version(self):
        self.assertEqual(
            download.package_filename("1.2.3"), "VibeAgent-Setup-1.2.3.exe"
        )
        self.assertEqual(
            download.package_filename("v1.2.3"), "VibeAgent-Setup-1.2.3.exe"
        )
        self.assertEqual(
            download.package_filename("1.2.3-beta.1"),
            "VibeAgent-Setup-1.2.3-beta.1.exe",
        )

    def test_path_traversal_rejected(self):
        for version in (
            "..\\..\\evil",
            "../../evil",
            "1.2.3/../../evil",
            "C:\\Windows\\System32\\evil",
            "a b",
            "",
            "v",
        ):
            with self.subTest(version=version):
                with self.assertRaises(UpdateError) as ctx:
                    download.package_filename(version)
                self.assertEqual(ctx.exception.kind, "shape")

    def test_overlong_version_rejected(self):
        with self.assertRaises(UpdateError):
            download.package_filename("1" * 33)

    def test_suffix_in_version_stays_inside_filename(self):
        """版本串里的点不构成新的扩展名：结果仍是 `<name>.exe`。"""
        name = download.package_filename("1.2.3.msi")
        self.assertTrue(name.endswith(".exe"))
        self.assertTrue(download.is_package_filename(name))

    def test_is_package_filename_whitelist(self):
        self.assertTrue(download.is_package_filename("VibeAgent-Setup-2.0.0.exe"))
        self.assertFalse(download.is_package_filename("VibeAgent-Setup-2.0.0.msi"))
        self.assertFalse(download.is_package_filename("..\\VibeAgent-Setup-2.0.0.exe"))
        self.assertFalse(download.is_package_filename("VibeAgent-Setup-2.0.0.exe "))
        self.assertFalse(download.is_package_filename("VibeAgent-Setup-.exe"))

    def test_generated_name_satisfies_package_regex(self):
        for version in ("1.0.0", "2.3.4.5", "3.0.0-rc.1"):
            with self.subTest(version=version):
                self.assertTrue(
                    download.is_package_filename(download.package_filename(version))
                )


# --------------------------------------------------------------------------- 下载落盘
class DownloadToStagingTests(unittest.TestCase):
    FILENAME = "VibeAgent-Setup-2.0.0.exe"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "payload.bin"
        self.source.write_bytes(_PAYLOAD)
        self.dest = self.root / "staging"

    def tearDown(self):
        self.tmp.cleanup()

    def _download(self, **overrides):
        params = {
            "url": str(self.source),
            "dest_dir": self.dest,
            "filename": self.FILENAME,
            "expected_sha256": _PAYLOAD_SHA,
            "expected_size": len(_PAYLOAD),
        }
        params.update(overrides)
        return download.download_to_staging(**params)

    def test_success_writes_verified_file(self):
        path = self._download()
        self.assertEqual(path, self.dest / self.FILENAME)
        self.assertEqual(path.read_bytes(), _PAYLOAD)
        self.assertEqual(download.sha256_file(path), _PAYLOAD_SHA)
        self.assertEqual(list(self.dest.glob("part-*.tmp")), [])

    def test_file_url_source_supported(self):
        path = self._download(url=self.source.as_uri())
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), _PAYLOAD)

    def test_sha256_mismatch_leaves_no_final_file(self):
        with self.assertRaises(UpdateError) as ctx:
            self._download(expected_sha256="0" * 64)
        self.assertEqual(ctx.exception.kind, "sha256")
        self.assertFalse((self.dest / self.FILENAME).exists())
        self.assertEqual(list(self.dest.glob("part-*.tmp")), [])

    def test_size_mismatch_leaves_no_final_file(self):
        with self.assertRaises(UpdateError) as ctx:
            self._download(expected_size=len(_PAYLOAD) + 1)
        self.assertEqual(ctx.exception.kind, "size")
        self.assertFalse((self.dest / self.FILENAME).exists())
        self.assertEqual(list(self.dest.glob("part-*.tmp")), [])

    def test_max_bytes_cap_rejects_and_cleans_tmp(self):
        with self.assertRaises(UpdateError) as ctx:
            self._download(expected_size=1 << 20, max_bytes=4)
        self.assertEqual(ctx.exception.kind, "size")
        self.assertFalse((self.dest / self.FILENAME).exists())
        self.assertEqual(list(self.dest.glob("part-*.tmp")), [])

    def test_expected_size_is_a_cap_too(self):
        with self.assertRaises(UpdateError) as ctx:
            self._download(expected_size=4)
        self.assertEqual(ctx.exception.kind, "size")
        self.assertEqual(list(self.dest.glob("part-*.tmp")), [])

    def test_missing_local_source_is_network_error(self):
        with self.assertRaises(UpdateError) as ctx:
            self._download(url=str(self.root / "nope.bin"))
        self.assertEqual(ctx.exception.kind, "network")
        self.assertFalse((self.dest / self.FILENAME).exists())

    def test_unknown_scheme_rejected(self):
        with self.assertRaises(UpdateError) as ctx:
            download.open_stream("ftp://example.invalid/x")
        self.assertEqual(ctx.exception.kind, "network")


# --------------------------------------------------------------------------- 双通道取源
class SourceCollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mirror = self.root / "mirror"
        self.pubkey = keys.parse_pubkey(_public_document())

    def tearDown(self):
        self.tmp.cleanup()

    def _collect(self, **overrides):
        params = {
            "channel": "stable",
            "platform": "windows",
            "arch": "x64",
            "current": "1.0.0",
            "pubkey": self.pubkey,
            "base_url": str(self.mirror),
        }
        params.update(overrides)
        return source.collect(**params)

    def test_local_mirror_manifest_is_read_and_verified(self):
        _write_mirror(self.mirror, make_document())
        decision = self._collect()
        self.assertEqual(decision.source, source.LOCAL)
        self.assertEqual(decision.manifest.version, "2.0.0")
        self.assertTrue(
            decision.url.endswith("/stable/VibeAgent-Setup-2.0.0.exe"), decision.url
        )
        self.assertFalse(decision.hard_failure)

    def test_bad_signature_source_is_skipped_others_continue(self):
        bad = make_document(version="3.0.0", signature=_b64url(b"\x00" * 256))
        _write_mirror(self.mirror, make_document())
        decision = self._collect(
            governance_fetcher=lambda **_: {
                "update": True,
                "eligible": True,
                "release": bad,
                "reason": "available",
            }
        )
        self.assertEqual(decision.verify_failures, [source.GOVERNANCE])
        self.assertEqual(decision.source, source.LOCAL)
        self.assertEqual(decision.manifest.version, "2.0.0")
        self.assertTrue(any("验签失败" in note for note in decision.notes))
        self.assertFalse(decision.hard_failure)

    def test_all_sources_with_bad_signature_is_hard_failure(self):
        bad = make_document(version="2.0.0", signature=_b64url(b"\x00" * 256))
        _write_mirror(self.mirror, bad)
        decision = self._collect(
            governance_fetcher=lambda **_: {
                "update": True,
                "eligible": True,
                "release": bad,
                "reason": "available",
            }
        )
        self.assertIsNone(decision.manifest)
        self.assertTrue(decision.hard_failure)
        self.assertEqual(
            sorted(decision.verify_failures), [source.GOVERNANCE, source.LOCAL]
        )

    def test_no_source_returns_empty_decision(self):
        decision = self._collect(base_url="")
        self.assertIsNone(decision.manifest)
        self.assertEqual(decision.reason, "无可用的更新来源")
        self.assertEqual(decision.notes, [])
        self.assertFalse(decision.hard_failure)

    def test_not_enrolled_falls_back_to_mirror(self):
        def fetcher(**_):
            raise NotEnrolled("本机还没有凭证")

        _write_mirror(self.mirror, make_document())
        decision = self._collect(governance_fetcher=fetcher)
        self.assertEqual(decision.source, source.LOCAL)
        self.assertTrue(any("未接入治理面" in note for note in decision.notes))

    def test_verified_ineligible_governance_stops_before_mirror(self):
        _write_mirror(self.mirror, make_document(version="9.9.9", seq=99))
        decision = self._collect(
            governance_fetcher=lambda **_: {
                "update": True,
                "eligible": False,
                "release": make_document(version="2.0.0"),
                "reason": "not_in_rollout",
            }
        )
        self.assertIsNone(decision.manifest)
        self.assertFalse(decision.eligible)
        self.assertEqual(decision.source, source.GOVERNANCE)

    def test_rollout_miss_does_not_fall_back_to_mirror(self):
        """灰度未命中（update=False + eligible=False + release）是权威判定，
        不能因为 update=False 就丢掉清单、继续读本地镜像绕过灰度。"""
        _write_mirror(self.mirror, make_document())
        decision = self._collect(
            governance_fetcher=lambda **_: {
                "update": False,
                "eligible": False,
                "release": make_document(rollout_percent=0),
                "reason": "not_in_rollout",
            }
        )
        self.assertIsNone(decision.manifest)

    def test_revoked_local_manifest_is_ignored(self):
        document = make_document(revoked_at=1700000000)
        _write_mirror(self.mirror, document)
        result = source.local_result(
            str(self.mirror), channel="stable", platform="windows", arch="x64"
        )
        self.assertIsNone(result.manifest)
        self.assertIn("撤销", result.reason)
        self.assertIsNone(self._collect().manifest)

    def test_local_manifest_for_other_platform_is_ignored(self):
        document = make_document(platform="darwin")
        _write_mirror(self.mirror, document)
        result = source.local_result(
            str(self.mirror), channel="stable", platform="windows", arch="x64"
        )
        self.assertIsNone(result.manifest)
        self.assertIn("不适配", result.reason)
        self.assertIsNone(self._collect().manifest)


# --------------------------------------------------------------------------- 公钥优先级
class LoadPubkeyTests(unittest.TestCase):
    def test_override_beats_builtin(self):
        other = _another_public_document()
        with mock.patch("agent_core.update._builtin.PUBKEY", _public_document()):
            chosen = keys.load_pubkey(json.dumps(other))
        self.assertEqual(chosen["kid"], other["kid"])

    def test_builtin_module_beats_source_constant(self):
        other = _another_public_document()
        with mock.patch(
            "agent_core.update._builtin.PUBKEY", _public_document()
        ), mock.patch("agent_core.update.keys.BUILTIN_PUBKEY", other):
            chosen = keys.load_pubkey()
        self.assertEqual(chosen["kid"], _TEST_KID)

    def test_source_constant_is_the_fallback(self):
        with mock.patch(
            "agent_core.update._builtin.PUBKEY", None
        ), mock.patch("agent_core.update.keys.BUILTIN_PUBKEY", _public_document()):
            chosen = keys.load_pubkey()
        self.assertEqual(chosen["kid"], _TEST_KID)

    def test_none_when_nothing_configured(self):
        with mock.patch(
            "agent_core.update._builtin.PUBKEY", None
        ), mock.patch("agent_core.update.keys.BUILTIN_PUBKEY", None):
            self.assertIsNone(keys.load_pubkey())

    def test_override_accepts_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pubkey.json"
            path.write_text(json.dumps(_public_document()), encoding="utf-8")
            with mock.patch("agent_core.update._builtin.PUBKEY", None), mock.patch(
                "agent_core.update.keys.BUILTIN_PUBKEY", None
            ):
                chosen = keys.load_pubkey(str(path))
        self.assertEqual(chosen["kid"], _TEST_KID)

    def test_missing_override_file_raises_shape(self):
        with self.assertRaises(UpdateError) as ctx:
            keys.load_pubkey("C:\\definitely\\not\\here\\pubkey.json")
        self.assertEqual(ctx.exception.kind, "shape")


# --------------------------------------------------------------------------- 服务编排
class _FakeClient:
    """假的治理面客户端：只暴露 `check_client_update`。"""

    def __init__(self, body):
        self.body = body

    def check_client_update(self, **_):
        return self.body


class UpdateServiceCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mirror = self.root / "mirror"
        self.updates = self.root / "updates"
        self.pubkey_document = _public_document()

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, *, current="1.0.0", channel="stable", platform="windows",
                 arch="x64", base_url=None, body=None):
        options = service.UpdateOptions(
            updates_dir=self.updates,
            channel=channel,
            base_url=str(self.mirror) if base_url is None else base_url,
            pubkey_override=json.dumps(self.pubkey_document),
            current_version=current,
            platform=platform,
            arch=arch,
        )
        client = _FakeClient(body) if body is not None else None
        return service.UpdateService(options, client=client)

    def _check(self, document, **kwargs):
        _write_mirror(self.mirror, document)
        return self._service(**kwargs).check(auto=False)

    def test_newer_version_is_available(self):
        verdict = self._check(make_document(version="2.0.0"))
        self.assertEqual(verdict["status"], "available")
        self.assertEqual(verdict["version"], "2.0.0")
        self.assertFalse(verdict["mandatory"])
        self.assertEqual(verdict["release"]["signature"], make_document()["signature"])

    def test_same_version_is_not_an_update(self):
        verdict = self._check(make_document(version="1.0.0"), current="1.0.0")
        self.assertEqual(verdict["status"], "idle")
        self.assertFalse(verdict["update"])
        self.assertIn("已是最新", verdict["reason"])

    def test_older_version_is_not_an_update(self):
        verdict = self._check(make_document(version="0.9.0"), current="1.0.0")
        self.assertEqual(verdict["status"], "idle")
        self.assertIn("已是最新", verdict["reason"])

    def test_min_version_below_current_forces_mandatory(self):
        verdict = self._check(
            make_document(version="2.0.0", min_version="1.5.0"), current="1.0.0"
        )
        self.assertEqual(verdict["status"], "available")
        self.assertTrue(verdict["mandatory"])

    def test_platform_mismatch_is_idle(self):
        # 走治理面才能验到 service 自身的 matches 校验（镜像侧会先把它过滤掉）。
        body = {
            "update": True,
            "eligible": True,
            "reason": "available",
            "release": make_document(platform="darwin"),
        }
        verdict = self._service(base_url="", body=body).check(auto=False)
        self.assertEqual(verdict["status"], "idle")
        self.assertIn("不适配", verdict["reason"])

    def test_arch_mismatch_is_idle(self):
        body = {
            "update": True,
            "eligible": True,
            "reason": "available",
            "release": make_document(arch="arm64"),
        }
        verdict = self._service(base_url="", body=body).check(auto=False)
        self.assertEqual(verdict["status"], "idle")
        self.assertIn("不适配", verdict["reason"])

    def test_revoked_release_is_idle(self):
        # 镜像通道在 local_result 里就撤销了该版本；collect 只保留「无可用来源」。
        verdict = self._check(make_document(revoked_at=1700000000))
        self.assertEqual(verdict["status"], "idle")
        self.assertFalse(verdict["update"])

    def test_channel_outside_whitelist_makes_mirror_unusable(self):
        verdict = self._check(make_document(channel="nightly"))
        self.assertEqual(verdict["status"], "idle")
        self.assertTrue(any("channel" in note for note in verdict["notes"]))

    def test_governance_rollout_full_offers_update(self):
        body = {
            "update": True,
            "eligible": True,
            "reason": "available",
            "release": make_document(rollout_percent=100),
            "rollout": {"percent": 100, "matched": True},
        }
        verdict = self._service(base_url="", body=body).check(auto=False)
        self.assertEqual(verdict["status"], "available")
        self.assertEqual(verdict["release"]["rolloutPercent"], 100)

    def test_governance_rollout_zero_offers_nothing(self):
        body = {
            "update": False,
            "eligible": False,
            "reason": "not_in_rollout",
            "release": make_document(rollout_percent=0),
            "rollout": {"percent": 0, "matched": False},
        }
        verdict = self._service(base_url="", body=body).check(auto=False)
        self.assertEqual(verdict["status"], "idle")
        self.assertFalse(verdict["update"])

    def test_governance_channel_mismatch_is_accepted_today(self):
        """现状记录：客户端不比对 manifest.channel 与请求通道（靠服务端筛选）。"""
        body = {
            "update": True,
            "eligible": True,
            "reason": "available",
            "release": make_document(channel="beta"),
        }
        verdict = self._service(base_url="", channel="stable", body=body).check(auto=False)
        self.assertEqual(verdict["status"], "available")
        self.assertEqual(verdict["release"]["channel"], "beta")

    def test_missing_pubkey_fails_closed(self):
        _write_mirror(self.mirror, make_document())
        options = service.UpdateOptions(
            updates_dir=self.updates,
            channel="stable",
            base_url=str(self.mirror),
            pubkey_override="",
            current_version="1.0.0",
            platform="windows",
            arch="x64",
        )
        with mock.patch(
            "agent_core.update._builtin.PUBKEY", None
        ), mock.patch("agent_core.update.keys.BUILTIN_PUBKEY", None):
            verdict = service.UpdateService(options).check(auto=False)
        self.assertEqual(verdict["status"], "failed")
        self.assertIn("验签均失败", verdict["reason"])


if __name__ == "__main__":
    unittest.main()
