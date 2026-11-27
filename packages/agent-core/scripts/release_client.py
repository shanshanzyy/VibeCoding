"""把桌面安装包发布到治理面，或生成客户端可直接消费的本地镜像。

为什么需要这个脚本：安装包的 `sha256` / `size` / 版本号三者必须与
`agent_core.__version__` 严格对齐，手填 HTTP body 几乎必然出错；而 `--local`
生成的镜像清单必须是**治理面签过名**的清单（客户端只认签名，不认本地生成），
所以这里从治理面取回已签名的视图，而不是自己造一份。

用法：

    # 1. 预演：只算哈希并打印将提交的字段，不发请求
    python scripts/release_client.py --installer dist/desktop/installer/VibeAgent-Setup-0.15.0.exe \
        --server http://127.0.0.1:8701 --token <jwt> --dry-run

    # 2. 发布到治理面（签名在服务端完成，私钥不出治理面进程）
    python scripts/release_client.py --installer ... --server ... --token <jwt> \
        --url https://dl.example.com/VibeAgent-Setup-0.15.0.exe --notes "修复协作面板"

    # 3. 生成本地镜像（<dir>/<channel>/manifest.json + 安装包）并导出公钥给打包用
    python scripts/release_client.py --server ... --token <jwt> \
        --local E:\\mirror --pubkey-out E:\\mirror\\pubkey.json

    # 4. 把公钥注入发行版
    python scripts/build_desktop.py --backend --update-pubkey E:\\mirror\\pubkey.json

令牌也可以不写进命令行：`--email` + `--password` 会先登录再取 `accessToken`。
"""

from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
AGENT_CORE = ROOT / "packages" / "agent-core"
INSTALLER_DIR = ROOT / "dist" / "desktop" / "installer"
API = "/api/v1"


def core_version() -> str:
    """与 build_desktop.py 同源：版本号只有 `agent_core/__init__.py` 一处真源。"""
    init_file = AGENT_CORE / "agent_core" / "__init__.py"
    for line in init_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("__version__"):
            return stripped.split("=", 1)[1].strip().strip("\"'")
    raise SystemExit(f"没能在 {init_file} 里找到 __version__")


def _core_modules():
    """延迟导入内核模块（脚本可从仓库根直接运行）。"""
    if str(AGENT_CORE) not in sys.path:
        sys.path.insert(0, str(AGENT_CORE))
    from agent_core.update.download import package_filename, sha256_file

    return package_filename, sha256_file


def _request(
    server: str, path: str, *, method: str = "GET", body: dict | None = None, token: str = ""
) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        server.rstrip("/") + path, data=data, method=method
    )
    request.add_header("content-type", "application/json")
    if token:
        request.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise SystemExit(f"{method} {path} 失败（HTTP {exc.code}）：{detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"连不上治理面 {server}：{exc.reason}") from exc


def _token(args: argparse.Namespace) -> str:
    if args.token:
        return args.token
    if not (args.email and args.password):
        raise SystemExit("需要 --token，或 --email + --password 先登录")
    result = _request(
        args.server,
        API + "/auth/login",
        method="POST",
        body={"email": args.email, "password": args.password},
    )
    return str(result.get("accessToken") or "")


def _latest_release(args: argparse.Namespace, token: str) -> dict:
    query = (
        f"?channel={args.channel}&platform={args.platform}&arch={args.arch}&limit=1"
    )
    body = _request(args.server, API + "/client/releases" + query, token=token)
    releases = body.get("releases") or []
    if not releases:
        raise SystemExit(f"{args.channel}/{args.platform}/{args.arch} 通道上还没有已发布的版本")
    return releases[0]


def _installer(args: argparse.Namespace, version: str, package_filename) -> Path:
    if args.installer:
        return Path(args.installer).expanduser().resolve()
    expected = INSTALLER_DIR / package_filename(version)
    if not expected.is_file():
        raise SystemExit(f"没找到安装包：{expected}（先跑 build_desktop.py --installer）")
    return expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="发布桌面客户端更新")
    parser.add_argument("--server", required=True, help="治理面地址，如 http://127.0.0.1:8701")
    parser.add_argument("--token", default="", help="治理面 accessToken（需 release:write）")
    parser.add_argument("--email", default="", help="改用账号登录换 token")
    parser.add_argument("--password", default="", help="配合 --email；不写则交互输入")
    parser.add_argument("--installer", default="", help="安装包路径（默认取 dist 下与版本匹配的那个）")
    parser.add_argument("--channel", default="stable", choices=("stable", "beta", "canary"))
    parser.add_argument("--platform", default="windows")
    parser.add_argument("--arch", default="x64")
    parser.add_argument("--url", default="", help="安装包下载地址（治理面/内网盘）")
    parser.add_argument("--notes", default="", help="发版说明")
    parser.add_argument("--mandatory", action="store_true", help="标记为强制更新")
    parser.add_argument("--min-version", default="", help="低于该版本必须升级")
    parser.add_argument("--rollout", type=int, default=100, help="灰度百分比 0-100")
    parser.add_argument("--local", default="", help="生成该目录下的本地镜像（含签名清单）")
    parser.add_argument("--pubkey-out", default="", help="导出治理面公钥 JSON（给 --update-pubkey 用）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将提交的字段，不发写请求")
    args = parser.parse_args(argv)

    if args.email and not args.password:
        args.password = getpass.getpass("治理面密码: ")
    if not 0 <= args.rollout <= 100:
        raise SystemExit("--rollout 必须在 0-100 之间")

    package_filename, sha256_file = _core_modules()
    version = core_version()
    installer = _installer(args, version, package_filename)

    expected_name = package_filename(version)
    if installer.name != expected_name:
        raise SystemExit(
            f"安装包文件名与版本不一致：期望 {expected_name}，实际 {installer.name}"
            "（客户端按 VibeAgent-Setup-<版本>.exe 取包）"
        )
    size = installer.stat().st_size
    if size <= 0:
        raise SystemExit(f"安装包是空文件：{installer}")
    digest = sha256_file(installer)

    payload = {
        "version": version,
        "channel": args.channel,
        "sha256": digest,
        "size": size,
        "platform": args.platform,
        "arch": args.arch,
        "url": args.url or f"{args.server.rstrip('/')}{API}/client/packages/{expected_name}",
        "notes": args.notes,
        "mandatory": bool(args.mandatory),
        "minVersion": args.min_version,
        "rolloutPercent": args.rollout,
    }
    print(f"版本 {version}  {installer.name}  {size} 字节")
    print(f"sha256 {digest}")

    if args.dry_run:
        print("[dry-run] 将提交：")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    token = _token(args)
    if not token:
        raise SystemExit("没拿到 token")

    if args.pubkey_out:
        listing = _request(
            args.server,
            API + f"/client/releases?channel={args.channel}&platform={args.platform}&arch={args.arch}&limit=1",
            token=token,
        )
        target = Path(args.pubkey_out).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(listing.get("pubkey") or {}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"公钥已导出：{target}")

    if args.local:
        release = _latest_release(args, token)
        mirror = Path(args.local).expanduser().resolve() / args.channel
        mirror.mkdir(parents=True, exist_ok=True)
        target = mirror / package_filename(str(release["version"]))
        if installer.resolve() != target.resolve():
            shutil.copy2(installer, target)
        # 镜像清单必须是治理面签名过的视图；`url` 不在签名输入里，
        # 清空它让客户端按「基址/通道/文件名」推导，避免又指回治理面。
        document = dict(release)
        document["url"] = ""
        (mirror / "manifest.json").write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"本地镜像已生成：{mirror}（manifest.json + {target.name}）")
        return 0

    created = _request(args.server, API + "/client/releases", method="POST", body=payload, token=token)
    print(
        "已发布：{id} {version} {channel} seq={seq} rollout={rolloutPercent}%".format(
            id=created.get("id", ""),
            version=created.get("version", ""),
            channel=created.get("channel", ""),
            seq=created.get("seq", ""),
            rolloutPercent=created.get("rolloutPercent", ""),
        )
    )
    print(f"客户端检查更新即可看到该版本（kid={created.get('pubkeyKid', '')}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
