"""本地分发的命令行入口（M35-C）。

    python -m agent_core.distribution export --kind agents --out dist/agents.vibepkg
    python -m agent_core.distribution inspect dist/agents.vibepkg
    python -m agent_core.distribution import dist/agents.vibepkg --overwrite
    python -m agent_core.distribution index http://10.0.0.8/repo/index.json
    python -m agent_core.distribution install http://10.0.0.8/repo/index.json --id team

退出码：0 成功、1 业务拒绝、2 参数错误。业务拒绝时把逐条原因打到 stderr。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..config import Config
from ..host.settings import distribution_settings
from .errors import DistributionError
from .service import DistributionService


def _service(workspace: str) -> DistributionService:
    config = Config.load(workspace)
    policy = distribution_settings()
    return DistributionService(
        config.workspace,
        skills_dir=config.skills_dir,
        mcp_config_path=config.mcp_config_path,
        extensions_enabled=config.extensions_enabled,
        mcp_enabled=config.mcp_enabled,
        signing_key=policy["key"],
        require_signed=policy["require_signed"],
    )


def _print(result: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if isinstance(result, dict):
        path = result.get("path")
        if path:
            print(f"文件：{path}")
        kind = result.get("kind")
        if kind:
            print(f"类型：{kind}  条目：{result.get('count', 0)}")
        fingerprint = result.get("fingerprint")
        if fingerprint:
            print(f"指纹：{fingerprint}")
        if "signed" in result:
            print(f"签名：{'已签名' if result['signed'] else '未签名'}")
        if result.get("signature"):
            print(f"签名状态：{result['signature']}")
        if result.get("installed"):
            print("已安装：" + "、".join(map(str, result["installed"])))
        if result.get("replaced"):
            print("已替换：" + "、".join(map(str, result["replaced"])))
        if result.get("reloadError"):
            print(f"重载失败：{result['reloadError']}")
        for notice in result.get("notices") or []:
            print(f"提示：{notice}")
        if result.get("notice"):
            print(f"提示：{result['notice']}")
        for package in result.get("packages") or []:
            print(
                f"- {package.get('id')}  {package.get('name')}  "
                f"[{package.get('kind')}]  {package.get('sha256')}"
            )
    else:  # pragma: no cover - 只有 list 之类才会走到
        print(result)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent_core.distribution",
        description="Agent / Skill / 扩展的本地分发（.vibepkg）",
    )
    parser.add_argument("--workspace", default=".", help="工作区路径（默认当前目录）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    export = sub.add_parser("export", help="导出为 .vibepkg")
    export.add_argument("--kind", required=True, choices=["agents", "skills", "extensions"])
    export.add_argument("--id", action="append", default=[], help="只导出指定 id（可重复）")
    export.add_argument("--out", default="", help="输出路径；默认 <workspace>/.vibe/dist/")
    export.add_argument("--sign", action="store_true", help="使用用户级密钥做 HMAC 签名")
    export.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")

    inspect = sub.add_parser("inspect", help="校验并预览一个包")
    inspect.add_argument("path")

    imp = sub.add_parser("import", help="导入一个包（先全量校验，再落盘）")
    imp.add_argument("path")
    imp.add_argument("--overwrite", action="store_true", help="覆盖同名档案 / Skill / 扩展")
    imp.add_argument("--reload", action="store_true", help="扩展导入后立即重载 MCP")

    index = sub.add_parser("index", help="读取内网静态源 index.json（只 GET）")
    index.add_argument("source")

    install = sub.add_parser("install", help="从内网静态源安装一个包")
    install.add_argument("source")
    install.add_argument("--id", required=True, help="index 中的包 id")
    install.add_argument("--overwrite", action="store_true")
    install.add_argument("--reload", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    service = _service(str(Path(args.workspace)))
    try:
        if args.command == "export":
            result = service.export(
                args.kind,
                ids=args.id,
                path=args.out or None,
                sign=bool(args.sign),
                overwrite=bool(args.overwrite),
            )
        elif args.command == "inspect":
            result = service.inspect(args.path)
        elif args.command == "import":
            result = service.import_package(
                args.path, overwrite=bool(args.overwrite), reload=bool(args.reload)
            )
        elif args.command == "index":
            result = service.read_index(args.source)
        else:
            result = service.install_from_index(
                args.source,
                args.id,
                overwrite=bool(args.overwrite),
                reload=bool(args.reload),
            )
    except DistributionError as exc:
        print(f"拒绝：{exc.message}", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    _print(result, bool(args.json))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
