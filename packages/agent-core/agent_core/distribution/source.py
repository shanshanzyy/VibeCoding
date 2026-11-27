"""内网静态源（M35-C / C4）：`file://` 与私网 HTTP 的只读 `index.json`。

安全边界：

- **只 GET、不执行**；不跟随重定向（3xx 直接拒绝），避免「先私网、再 302
  到公网 / 元数据地址」。
- HTTP 只允许本机 / 私网 / 链路本地地址：解析出的**每一个**地址都要通过，
  任一公网即拒。不使用环境变量代理。
- 读取按块累计并在上限 +1 处硬停，不信任 `Content-Length`。
- index 里的 `file` 只当**相对路径**，并与 index 同源解析。
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import url2pathname

from .bundle import KINDS, MAX_PACKAGE_BYTES, check_member
from .errors import DistributionError

MAX_INDEX_BYTES = 256 * 1024
MAX_INDEX_ENTRIES = 128
MAX_DESCRIPTION_CHARS = 500
_TIMEOUT = 10

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _is_private_host(host: str, port: int) -> None:
    """所有解析结果都必须是本机 / 私网 / 链路本地，否则拒绝。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DistributionError("io", f"无法解析来源主机：{exc}") from None
    if not infos:
        raise DistributionError("io", "来源主机没有可用地址")
    for info in infos:
        ip = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            raise DistributionError("policy", "来源主机解析出非法地址") from None
        if addr.is_unspecified or not (
            addr.is_private or addr.is_loopback or addr.is_link_local
        ):
            raise DistributionError("policy", "内网静态源只允许本机或私网地址")


def _read_file(path: Path, limit: int) -> bytes:
    try:
        if not path.is_file():
            raise DistributionError("io", f"来源文件不存在：{path}")
        size = path.stat().st_size
        if size > limit:
            raise DistributionError("size", f"来源文件超过 {limit} 字节")
        data = path.read_bytes()
    except DistributionError:
        raise
    except OSError as exc:
        raise DistributionError("io", f"来源文件读取失败：{exc}") from None
    if len(data) > limit:
        raise DistributionError("size", f"来源文件超过 {limit} 字节")
    return data


def _is_windows_path(text: str) -> bool:
    """`C:\\x` 在 urlsplit 里会被当成 scheme=`c`，必须先认出来。"""
    return len(text) >= 2 and text[1] == ":" and text[0].isalpha()


def read_source_bytes(source: str, limit: int) -> bytes:
    """只读取（不执行）一个 `file://`、本机路径或私网 HTTP(S) 资源。"""
    text = str(source or "").strip()
    if not text:
        raise DistributionError("policy", "缺少来源地址")
    if _is_windows_path(text):
        return _read_file(Path(text).expanduser(), limit)
    parts = urlsplit(text)
    scheme = parts.scheme.lower()

    if scheme == "":
        return _read_file(Path(text).expanduser(), limit)

    if scheme == "file":
        if parts.netloc and parts.netloc.lower() not in ("", "localhost"):
            raise DistributionError("policy", "不支持 UNC / 远程 file 地址")
        raw_path = url2pathname(unquote(parts.path))
        if raw_path.startswith("//") or raw_path.startswith("\\\\"):
            raise DistributionError("policy", "不支持 UNC 路径")
        return _read_file(Path(raw_path), limit)

    if scheme not in ("http", "https"):
        raise DistributionError("policy", "只支持 file:// 或 http(s):// 来源")

    host = parts.hostname or ""
    if not host:
        raise DistributionError("policy", "来源缺少主机名")
    port = parts.port or (443 if scheme == "https" else 80)
    _is_private_host(host, port)

    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    connection: http.client.HTTPConnection
    if scheme == "https":
        connection = http.client.HTTPSConnection(host, port, timeout=_TIMEOUT)
    else:
        connection = http.client.HTTPConnection(host, port, timeout=_TIMEOUT)
    try:
        connection.request(
            "GET",
            target,
            headers={
                "User-Agent": "vibe-distribution/1",
                "Accept": "application/json, application/zip, */*",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise DistributionError("io", f"来源返回 HTTP {response.status}")
        declared = response.getheader("Content-Length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise DistributionError("size", f"来源超过 {limit} 字节")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise DistributionError("size", f"来源超过 {limit} 字节")
            chunks.append(chunk)
        return b"".join(chunks)
    except DistributionError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise DistributionError("io", f"来源读取失败：{exc}") from None
    finally:
        connection.close()


def _relative_file(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        raise DistributionError("manifest", "index 条目缺少 file")
    if ":" in text or text.startswith("/") or "\\" in text:
        raise DistributionError("manifest", "index 条目的 file 必须是相对路径")
    parts = [part for part in text.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise DistributionError("manifest", "index 条目的 file 路径非法")
    return "/".join(parts)


def read_index(source: str) -> dict[str, object]:
    """读取并校验 `index.json`。只 GET，不执行，不跟随重定向。"""
    raw = read_source_bytes(source, MAX_INDEX_BYTES)
    fingerprint = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DistributionError("manifest", f"index.json 不是合法 JSON：{exc}") from None
    if not isinstance(data, dict):
        raise DistributionError("manifest", "index.json 顶层需为对象")
    if data.get("version") != 1:
        raise DistributionError("manifest", "index.json 版本需为 1")
    packages = data.get("packages")
    if not isinstance(packages, list) or not packages:
        raise DistributionError("manifest", "index.json 缺少 packages 数组")
    if len(packages) > MAX_INDEX_ENTRIES:
        raise DistributionError("size", f"index 条目超过上限 {MAX_INDEX_ENTRIES}")

    entries: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, item in enumerate(packages):
        if not isinstance(item, dict):
            raise DistributionError("manifest", f"index 第 {index + 1} 条不是对象")
        ident = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        kind = str(item.get("kind") or "").strip()
        if not ident or len(ident) > 64:
            raise DistributionError("manifest", f"index 第 {index + 1} 条 id 非法")
        if ident in seen:
            raise DistributionError("manifest", f"index 条目 id 重复：{ident}")
        seen.add(ident)
        if not name or len(name) > 200:
            raise DistributionError("manifest", f"index 条目 {ident} 的 name 非法")
        if kind not in KINDS:
            raise DistributionError("manifest", f"index 条目 {ident} 的 kind 非法")
        file_name = _relative_file(item.get("file"))
        check_member("files/" + file_name)
        digest = str(item.get("sha256") or "").strip().lower()
        if not _HEX64.match(digest):
            raise DistributionError("manifest", f"index 条目 {ident} 的 sha256 非法")
        size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise DistributionError("manifest", f"index 条目 {ident} 的 size 非法")
        if size > MAX_PACKAGE_BYTES:
            raise DistributionError("size", f"index 条目 {ident} 的包超过大小上限")
        description = str(item.get("description") or "").strip()
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise DistributionError("manifest", f"index 条目 {ident} 的描述过长")
        entries.append(
            {
                "id": ident,
                "name": name,
                "kind": kind,
                "file": file_name,
                "sha256": digest,
                "size": size,
                "description": description,
            }
        )
    return {"source": str(source), "fingerprint": fingerprint, "packages": entries}


def resolve_entry(source: str, file_name: str) -> str:
    """把 index 条目里的相对 file 解析成与 index 同源的地址。"""
    text = str(source or "").strip()
    if _is_windows_path(text):
        base = Path(text).expanduser().resolve().parent
        target = (base / file_name).resolve()
        if target != base and base not in target.parents:
            raise DistributionError("path", "index 条目越出静态源目录")
        return str(target)
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme == "file":
        base = Path(url2pathname(unquote(parts.path))).resolve().parent
        target = (base / file_name).resolve()
        if target != base and base not in target.parents:
            raise DistributionError("path", "index 条目越出静态源目录")
        return str(target)
    if scheme in ("http", "https"):
        resolved = urljoin(str(source), file_name)
        other = urlsplit(resolved)
        same_host = other.hostname == parts.hostname
        same_port = (other.port or (443 if scheme == "https" else 80)) == (
            parts.port or (443 if scheme == "https" else 80)
        )
        if other.scheme.lower() != scheme or not same_host or not same_port:
            raise DistributionError("policy", "index 条目必须与 index 同源")
        return resolved
    if scheme == "":
        base = Path(source).expanduser().resolve().parent
        target = (base / file_name).resolve()
        if target != base and base not in target.parents:
            raise DistributionError("path", "index 条目越出静态源目录")
        return str(target)
    raise DistributionError("policy", "只支持 file:// 或 http(s):// 来源")


def fetch_package(source: str, entry: dict[str, object]) -> tuple[bytes, str]:
    """按 index 条目下载包并复核 sha256 / size（安装前重新下载，避免 TOCTOU）。"""
    resolved = resolve_entry(source, str(entry.get("file") or ""))
    raw = read_source_bytes(resolved, MAX_PACKAGE_BYTES)
    if len(raw) != int(entry.get("size") or 0):
        raise DistributionError("size", "下载的包大小与 index 声明不一致")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != str(entry.get("sha256") or "").lower():
        raise DistributionError("hash", "下载的包 sha256 与 index 声明不一致")
    return raw, resolved


__all__ = [
    "MAX_INDEX_BYTES",
    "MAX_INDEX_ENTRIES",
    "fetch_package",
    "read_index",
    "read_source_bytes",
    "resolve_entry",
]
