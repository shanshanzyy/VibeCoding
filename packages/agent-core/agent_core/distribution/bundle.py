"""`.vibepkg` 包格式（M35-C / C1）。

一个包就是一份 zip：

    manifest.json
    files/agents/<id>.json
    files/skills/<skill-id>/SKILL.md
    files/extensions/<序号>.json

`manifest.json` 记录包级 kind、逐条目元数据与逐文件 sha256；可选
`signature` 为「去掉 signature 后的 canonical JSON」的 HMAC-SHA256。

## 校验纪律

- **先全量校验、再返回**：任何一条不合格都抛 `DistributionError`，绝不
  「跳过坏条目」——跳过就等于接受了一个内容与清单不一致的包。
- **不信 zip 声明**：按实际读出的字节数复核大小，并设包级 / 单文件 /
  总量 / 文件数 / 压缩比上限，防 zip bomb。
- **路径只按 POSIX 处理**：拒绝绝对路径、`..`、反斜杠、盘符、UNC、
  Windows 保留名、尾随点/空格、控制字符与符号链接；大小写与 Unicode
  归一化后重名也算重复。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import tempfile
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Mapping

from .errors import DistributionError

FORMAT = "vibepkg"
VERSION = 1

KINDS: tuple[str, ...] = ("agents", "skills", "extensions")
_KIND_ITEM = {"agents": "agent", "skills": "skill", "extensions": "extension"}

MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_FILES = 256
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
MAX_MANIFEST_BYTES = 256 * 1024

# 固定时间戳：同样的内容每次导出的字节完全一致（包指纹可复现）。
_FIXED_TIME = (1980, 1, 1, 0, 0, 0)
_FILE_MODE = 0o600 << 16

_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DRIVE = re.compile(r"^[A-Za-z]:")


# --------------------------------------------------------------------------- 路径
def check_member(name: Any) -> str:
    """校验一个 zip 成员 / 包内路径；不合格即抛 `path` 类错误。"""
    if not isinstance(name, str) or not name:
        raise DistributionError("path", "包内路径为空或不是字符串")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise DistributionError("path", "包内路径含控制字符", item=str(name))
    if "\\" in name or ":" in name:
        raise DistributionError("path", "包内路径不得含反斜杠或冒号", item=name)
    if name.startswith("/") or _DRIVE.match(name):
        raise DistributionError("path", "包内路径不得是绝对路径", item=name)
    parts = name.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise DistributionError("path", "包内路径含空段或 ..", item=name)
        if part != part.strip() or part.endswith("."):
            raise DistributionError("path", "包内路径不得以点或空格结尾", item=name)
        if part.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise DistributionError("path", "包内路径使用了 Windows 保留名", item=name)
    if name != "manifest.json" and not name.startswith("files/"):
        raise DistributionError("path", "包内只允许 manifest.json 与 files/ 下的文件", item=name)
    return name


def _key(name: str) -> str:
    """去重键：大小写不敏感 + Unicode NFC 归一化。"""
    return unicodedata.normalize("NFC", name).casefold()


# --------------------------------------------------------------------------- 签名
def _canonical(manifest: Mapping[str, Any]) -> bytes:
    body = {key: value for key, value in manifest.items() if key != "signature"}
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sign_manifest(manifest: Mapping[str, Any], key: str) -> dict[str, str]:
    value = hmac.new(
        key.encode("utf-8"), _canonical(manifest), hashlib.sha256
    ).hexdigest()
    return {"alg": "hmac-sha256", "value": value}


# --------------------------------------------------------------------------- 写
def _zipinfo(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = _FILE_MODE
    info.create_system = 3
    return info


def build_package(
    kind: str,
    items: list[dict[str, Any]],
    files: Mapping[str, bytes],
    out_path: str | Path,
    *,
    key: str = "",
    overwrite: bool = False,
) -> dict[str, Any]:
    """写一个 `.vibepkg`，返回 `{path, fingerprint, kind, count, signed, size}`。

    `items` 的每项提供 `kind/id/name/path`；`files` 是包内路径 → 字节。
    清单里的 sha256 / size 由这里统一计算，调用方不要自己填。
    """
    if kind not in KINDS:
        raise DistributionError("policy", f"未知的包类型：{kind}")
    if not items:
        raise DistributionError("manifest", "没有可导出的条目")

    payload = {path: bytes(data) for path, data in files.items()}
    if len(payload) > MAX_FILES:
        raise DistributionError("size", f"包内文件数超过上限 {MAX_FILES}")

    manifest_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for raw in items:
        item_kind = str(raw.get("kind") or "")
        if item_kind != _KIND_ITEM[kind]:
            raise DistributionError(
                "manifest", f"条目类型 {item_kind!r} 与包类型 {kind} 不一致"
            )
        path = check_member(str(raw.get("path") or ""))
        if path not in payload:
            raise DistributionError("manifest", "条目指向的文件不在包内", item=path)
        ident = str(raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        if not ident:
            raise DistributionError("manifest", "条目缺少 id", item=path)
        if not name:
            raise DistributionError("manifest", "条目缺少 name", item=path)
        folded = _key(path)
        if folded in seen_keys:
            raise DistributionError("path", "包内路径重复", item=path)
        seen_keys.add(folded)
        data = payload[path]
        if len(data) > MAX_FILE_BYTES:
            raise DistributionError("size", f"单个文件超过 {MAX_FILE_BYTES} 字节", item=path)
        manifest_items.append(
            {
                "kind": item_kind,
                "id": ident,
                "name": name,
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        )

    unknown = set(payload) - {item["path"] for item in manifest_items}
    if unknown:
        raise DistributionError(
            "manifest", "包内存在未登记的文件", item=sorted(unknown)[0]
        )

    manifest: dict[str, Any] = {
        "format": FORMAT,
        "version": VERSION,
        "kind": kind,
        "createdAt": _now(),
        "items": sorted(manifest_items, key=lambda item: item["path"]),
        "files": {
            item["path"]: item["sha256"]
            for item in sorted(manifest_items, key=lambda item: item["path"])
        },
    }
    signed = bool(key)
    if signed:
        manifest["signature"] = sign_manifest(manifest, key)
    text = json.dumps(
        manifest, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
    )

    target = Path(out_path).expanduser()
    if target.exists() and not overwrite:
        raise DistributionError("conflict", f"目标已存在：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".vibetmp", dir=str(target.parent)
    )
    os.close(fd)
    try:
        with zipfile.ZipFile(
            tmp_name, "w", zipfile.ZIP_DEFLATED, compresslevel=6
        ) as zf:
            zf.writestr(_zipinfo("manifest.json"), text.encode("utf-8"))
            for path in sorted(payload):
                zf.writestr(_zipinfo(path), payload[path])
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise

    data = target.read_bytes()
    return {
        "path": str(target),
        "fingerprint": hashlib.sha256(data).hexdigest(),
        "kind": kind,
        "count": len(manifest_items),
        "signed": signed,
        "size": len(data),
    }


# --------------------------------------------------------------------------- 读
def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DistributionError("manifest", f"manifest 含重复键：{key}")
        out[key] = value
    return out


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        raise DistributionError("size", "包内文件超过大小上限", item=info.filename)
    if (
        info.file_size > 1_000_000
        and info.compress_size > 0
        and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO
    ):
        raise DistributionError("size", "包内文件压缩比异常", item=info.filename)
    chunks: list[bytes] = []
    total = 0
    with zf.open(info) as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise DistributionError("size", "包内文件解压后超过大小上限", item=info.filename)
            chunks.append(chunk)
    return b"".join(chunks)


def _load_bytes(source: str | bytes | Path) -> tuple[bytes, str]:
    if isinstance(source, bytes):
        if len(source) > MAX_PACKAGE_BYTES:
            raise DistributionError("size", f"包超过 {MAX_PACKAGE_BYTES} 字节")
        return source, ""
    path = Path(source).expanduser()
    if not path.is_file():
        raise DistributionError("io", f"包不存在或不是普通文件：{path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DistributionError("io", f"无法读取包：{exc}") from None
    if size > MAX_PACKAGE_BYTES:
        raise DistributionError("size", f"包超过 {MAX_PACKAGE_BYTES} 字节")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DistributionError("io", f"无法读取包：{exc}") from None
    if len(data) > MAX_PACKAGE_BYTES:
        raise DistributionError("size", f"包超过 {MAX_PACKAGE_BYTES} 字节")
    return data, str(path)


def read_package(
    source: str | bytes | Path,
    *,
    key: str = "",
    require_signed: bool = False,
) -> dict[str, Any]:
    """读取并**完整校验**一个包；任何不合格都抛 `DistributionError`。

    返回：`path / kind / createdAt / items / files / fingerprint / signed /
    signature / totalBytes`。`signature` 为 `valid|unverified|unsigned`；
    有签名但本机无密钥时**不在这里拒绝**（inspect 要能展示），由导入方决定。
    """
    data, path = _load_bytes(source)
    fingerprint = hashlib.sha256(data).hexdigest()
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise DistributionError("manifest", f"不是合法的 zip 包：{exc}") from None

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES + 1:
            raise DistributionError("size", f"包内文件数超过上限 {MAX_FILES}")
        names: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            name = check_member(info.filename)
            folded = _key(name)
            if folded in names:
                raise DistributionError("path", "包内成员重名", item=name)
            if info.is_dir():
                raise DistributionError("path", "包内不允许目录条目", item=name)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise DistributionError("path", "包内不允许符号链接", item=name)
            names[folded] = info
        if _key("manifest.json") not in names:
            raise DistributionError("manifest", "包内缺少 manifest.json")

        manifest_info = names[_key("manifest.json")]
        raw = _read_member(zf, manifest_info, MAX_MANIFEST_BYTES)
        try:
            manifest = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys
            )
        except DistributionError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DistributionError("manifest", f"manifest 不是合法 JSON：{exc}") from None
        if not isinstance(manifest, dict):
            raise DistributionError("manifest", "manifest 顶层需为对象")

        if manifest.get("format") != FORMAT:
            raise DistributionError("manifest", "包格式标识不是 vibepkg")
        if manifest.get("version") != VERSION:
            raise DistributionError("manifest", f"不支持的包版本：{manifest.get('version')!r}")
        kind = manifest.get("kind")
        if kind not in KINDS:
            raise DistributionError("manifest", f"未知的包类型：{kind!r}")

        files_map = manifest.get("files")
        if not isinstance(files_map, dict) or not files_map:
            raise DistributionError("manifest", "manifest.files 需为非空对象")
        declared: dict[str, str] = {}
        for name, digest in files_map.items():
            check_member(name)
            if not name.startswith("files/"):
                raise DistributionError("manifest", "manifest.files 只允许 files/ 路径", item=name)
            if not isinstance(digest, str) or not _HEX64.match(digest):
                raise DistributionError("manifest", "manifest.files 的 sha256 非法", item=name)
            declared[name] = digest

        actual = {
            info.filename for info in infos if info.filename != "manifest.json"
        }
        if actual != set(declared):
            missing = sorted(set(declared) - actual)
            extra = sorted(actual - set(declared))
            detail = missing[0] if missing else (extra[0] if extra else "")
            raise DistributionError(
                "manifest", "manifest.files 与包内实际文件不一致", item=detail
            )

        raw_items = manifest.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise DistributionError("manifest", "manifest.items 需为非空数组")
        expected_item_kind = _KIND_ITEM[kind]
        items: list[dict[str, Any]] = []
        total = 0
        payload: dict[str, bytes] = {}
        for index, raw_item in enumerate(raw_items):
            if not isinstance(raw_item, dict):
                raise DistributionError("manifest", f"第 {index + 1} 个条目不是对象")
            item_kind = raw_item.get("kind")
            if item_kind != expected_item_kind:
                raise DistributionError(
                    "manifest", f"第 {index + 1} 个条目类型与包类型不一致"
                )
            item_path = check_member(raw_item.get("path"))
            if item_path not in declared:
                raise DistributionError("manifest", "条目路径未在 files 中登记", item=item_path)
            ident = raw_item.get("id")
            name = raw_item.get("name")
            if not isinstance(ident, str) or not ident.strip():
                raise DistributionError("manifest", f"第 {index + 1} 个条目缺少 id")
            if not isinstance(name, str) or not name.strip():
                raise DistributionError("manifest", f"第 {index + 1} 个条目缺少 name")
            digest = raw_item.get("sha256")
            if digest != declared[item_path]:
                raise DistributionError("hash", "条目的 sha256 与清单不一致", item=item_path)
            body = _read_member(zf, names[_key(item_path)], MAX_FILE_BYTES)
            total += len(body)
            if total > MAX_TOTAL_BYTES:
                raise DistributionError("size", f"解压总量超过 {MAX_TOTAL_BYTES} 字节")
            if len(body) != raw_item.get("size"):
                raise DistributionError("size", "条目声明的大小与实际不符", item=item_path)
            if hashlib.sha256(body).hexdigest() != digest:
                raise DistributionError("hash", "文件内容 sha256 校验失败", item=item_path)
            payload[item_path] = body
            items.append(
                {
                    "kind": item_kind,
                    "id": ident.strip(),
                    "name": name.strip(),
                    "path": item_path,
                    "sha256": digest,
                    "size": len(body),
                }
            )

        signature = manifest.get("signature")
        state = "unsigned"
        if signature is not None:
            if not isinstance(signature, dict):
                raise DistributionError("signature", "signature 需为对象")
            if signature.get("alg") != "hmac-sha256":
                raise DistributionError("signature", "仅支持 hmac-sha256 签名")
            value = signature.get("value")
            if not isinstance(value, str) or not _HEX64.match(value):
                raise DistributionError("signature", "签名值格式非法")
            if not key:
                state = "unverified"
            else:
                expected = hmac.new(
                    key.encode("utf-8"), _canonical(manifest), hashlib.sha256
                ).hexdigest()
                if not hmac.compare_digest(expected, value):
                    raise DistributionError("signature", "签名校验失败（密钥不匹配或包被篡改）")
                state = "valid"
        elif require_signed:
            raise DistributionError("signature", "当前策略要求包必须带签名，但该包未签名")

        return {
            "path": path,
            "kind": kind,
            "createdAt": str(manifest.get("createdAt") or ""),
            "items": items,
            "files": payload,
            "fingerprint": fingerprint,
            "signed": signature is not None,
            "signature": state,
            "totalBytes": total,
        }


def package_summary(pkg: Mapping[str, Any]) -> dict[str, Any]:
    """给界面/CLI 的安全摘要：不含文件正文。"""
    return {
        "path": pkg.get("path") or "",
        "kind": pkg.get("kind") or "",
        "createdAt": pkg.get("createdAt") or "",
        "fingerprint": pkg.get("fingerprint") or "",
        "signed": bool(pkg.get("signed")),
        "signature": pkg.get("signature") or "unsigned",
        "items": list(pkg.get("items") or []),
        "totalBytes": int(pkg.get("totalBytes") or 0),
    }


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "FORMAT",
    "KINDS",
    "MAX_FILE_BYTES",
    "MAX_FILES",
    "MAX_MANIFEST_BYTES",
    "MAX_PACKAGE_BYTES",
    "MAX_TOTAL_BYTES",
    "VERSION",
    "build_package",
    "check_member",
    "package_summary",
    "read_package",
    "sign_manifest",
]
