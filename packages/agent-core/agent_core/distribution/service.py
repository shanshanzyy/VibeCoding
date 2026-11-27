"""本地分发的导出 / 导入编排（M35-C / C2–C5）。

三类资产共用一套 `.vibepkg`：

- **agents**：工作区档案集合，合并进 `<workspace>/.vibe/agents.json`；
- **skills**：`<skills_dir>/<id>/` 目录，先 staging 再 `os.replace` 落盘；
- **extensions**：MCP server 条目，合并进 `.vibe/mcp.json`。

## 纪律

- **先全量校验、再一次性提交**：任一校验失败 → 整包拒收、零落盘。
- **导出不含密钥/令牌**：`env` 一律剥离，URL 去 userinfo / query / fragment，
  argv 里的敏感值打码。
- **安装是用户本人动作**：外部 MCP 工具安装后仍恒 `Risk.REVIEW`；默认不重载。
- **审计只记元数据**：kind / count / fingerprint / signed / ok / origin / reason。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ..agents.profile import (
    AgentProfile,
    AgentProfileError,
    readonly_tool_names,
    validate_profile,
)
from ..agents.store import AgentStore, default_store_path
from ..mcp.client import McpError
from ..mcp.registry import McpServerConfig, load_servers_strict, save_servers
from ..skill.loader import parse_skill_text
from .bundle import (
    MAX_FILE_BYTES,
    build_package,
    check_member,
    package_summary,
    read_package,
)
from .errors import DistributionError
from .source import fetch_package, read_index as read_index_source

KINDS = ("agents", "skills", "extensions")

_TEXT_SUFFIXES = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".csv"})
_MAX_SKILL_FILES = 50
_MAX_SKILL_BODY_BYTES = 256_000
_MAX_SKILL_NAME_CHARS = 120

_SENSITIVE = re.compile(
    r"(?i)(api[-_]?key|token|secret|password|passwd|authorization|bearer|credential)"
)
_NAME_RE = re.compile(r"^\s*$")


def _inside(root: Path, target: Path) -> None:
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        raise DistributionError("path", "目标路径越出允许的目录") from None


def _safe_skill_id(value: object) -> str:
    text = str(value or "").strip().strip("/")
    if not text or text.startswith("."):
        raise DistributionError("path", "Skill 目录名非法")
    for part in text.split("/"):
        if part in ("", ".", "..") or part.startswith("."):
            raise DistributionError("path", "Skill 目录名非法")
    check_member(f"files/skills/{text}/SKILL.md")
    return text


def _sanitize_url(url: str) -> tuple[str, bool]:
    if not url:
        return "", False
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    cleaned = urlunsplit((parts.scheme, host, parts.path, "", ""))
    return cleaned, cleaned != url


def _sanitize_args(args: Iterable[str]) -> tuple[tuple[str, ...], bool]:
    out: list[str] = []
    changed = False
    redact_next = False
    for raw in args:
        text = str(raw)
        if redact_next:
            out.append("***")
            changed = True
            redact_next = False
            continue
        lowered = text.lower()
        if lowered.startswith("bearer "):
            out.append("Bearer ***")
            changed = True
            continue
        if "=" in text:
            key, _, _value = text.partition("=")
            if _SENSITIVE.search(key):
                out.append(f"{key}=***")
                changed = True
                continue
        if text.startswith("-") and _SENSITIVE.search(text):
            out.append(text)
            redact_next = True
            changed = True
            continue
        out.append(text)
    return tuple(out), changed


def _sanitize_server(server: McpServerConfig) -> tuple[dict[str, Any], bool]:
    """导出口径：剥离 env、清洗 URL/argv；返回 (payload, 是否有打码)。"""
    args, args_redacted = _sanitize_args(server.args)
    url, url_redacted = _sanitize_url(server.url)
    payload: dict[str, Any] = {"name": server.name, "transport": server.transport}
    if server.transport == "http":
        payload["url"] = url
    else:
        payload["command"] = server.command
        if args:
            payload["args"] = list(args)
    redacted = bool(server.env) or args_redacted or url_redacted
    if redacted:
        payload["redacted"] = True
    return payload, redacted


class DistributionService:
    """导出 / 校验 / 导入的唯一入口。宿主负责门控与错误映射。"""

    def __init__(
        self,
        workspace: str | Path,
        *,
        skills_dir: str | Path = ".vibe/skills",
        mcp_config_path: str | Path | None = None,
        extensions_enabled: bool = False,
        mcp_enabled: bool = False,
        signing_key: str = "",
        require_signed: bool = False,
        audit: Any = None,
        reload: Callable[[], Any] | None = None,
    ) -> None:
        self.workspace = Path(workspace).expanduser()
        self.skills_dir = str(skills_dir or ".vibe/skills")
        self.mcp_config_path = Path(
            mcp_config_path or (self.workspace / ".vibe" / "mcp.json")
        )
        self.extensions_enabled = bool(extensions_enabled)
        self.mcp_enabled = bool(mcp_enabled)
        self.signing_key = str(signing_key or "").strip()
        self.require_signed = bool(require_signed)
        self.audit = audit
        self._reload = reload

    # ------------------------------------------------------------------ 路径
    @property
    def skills_root(self) -> Path:
        root = Path(self.skills_dir).expanduser()
        if not root.is_absolute():
            root = self.workspace / root
        return root

    def default_export_dir(self) -> Path:
        return self.workspace / ".vibe" / "dist"

    def _resolve_out(self, kind: str, path: str | Path | None) -> Path:
        if path:
            target = Path(path).expanduser()
            if not target.is_absolute():
                target = self.workspace / target
            return target
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return self.default_export_dir() / f"{kind}-{stamp}.vibepkg"

    # ------------------------------------------------------------------ 审计
    @staticmethod
    def _clean(fields: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value for key, value in fields.items() if value is not None and value != ""
        }

    def _record_export(self, **fields: Any) -> None:
        """审计写入点：事件名必须是字面量（跨端守卫用 AST 扫这些字面量）。"""
        if self.audit is None:
            return
        try:
            self.audit.record("distribution.export", **self._clean(fields))
        except Exception:  # noqa: BLE001 — 审计失败不该反转已完成的动作
            pass

    def _record_import(self, **fields: Any) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record("distribution.import", **self._clean(fields))
        except Exception:  # noqa: BLE001
            pass

    def _record_failure(self, kind: str, fingerprint: str, signed: bool, origin: str, code: str) -> None:
        self._record_import(
            kind=kind,
            count=0,
            fingerprint=(fingerprint or "")[:16],
            signed=bool(signed),
            ok=False,
            origin=origin,
            reason=code,
        )

    # ------------------------------------------------------------------ 导出
    def export(
        self,
        kind: str,
        *,
        ids: Iterable[str] | None = None,
        path: str | Path | None = None,
        sign: bool = False,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        if kind not in KINDS:
            raise DistributionError("policy", f"未知的包类型：{kind}")
        if sign and not self.signing_key:
            raise DistributionError(
                "policy", "签名需要先配置分发密钥（VIBE_DISTRIBUTION_KEY 或用户级设置）"
            )

        selected = [str(item).strip() for item in (ids or []) if str(item).strip()]
        notices: list[str] = []
        if kind == "agents":
            items, files = self._export_agents(selected)
        elif kind == "skills":
            items, files, notices = self._export_skills(selected)
        else:
            items, files, notices = self._export_extensions(selected)

        built = build_package(
            kind,
            items,
            files,
            self._resolve_out(kind, path),
            key=self.signing_key if sign else "",
            overwrite=overwrite,
        )
        self._record_export(
            kind=kind,
            count=built["count"],
            fingerprint=str(built["fingerprint"])[:16],
            signed=bool(built["signed"]),
            ok=True,
            origin="file",
        )
        return {
            "ok": True,
            "path": built["path"],
            "kind": kind,
            "count": built["count"],
            "fingerprint": built["fingerprint"],
            "signed": built["signed"],
            "size": built["size"],
            "notices": notices,
        }

    def _export_agents(self, ids: list[str]) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
        try:
            store = AgentStore.load(default_store_path(self.workspace))
        except AgentProfileError as exc:
            raise DistributionError("io", f"智能体档案无法读取：{exc}") from None
        profiles = store.list()
        if ids:
            wanted = set(ids)
            known = {profile.id for profile in profiles}
            missing = sorted(wanted - known)
            if missing:
                raise DistributionError("conflict", f"未找到档案：{missing[0]}")
            profiles = [profile for profile in profiles if profile.id in wanted]
        items: list[dict[str, Any]] = []
        files: dict[str, bytes] = {}
        for profile in profiles:
            path = f"files/agents/{profile.id}.json"
            body = json.dumps(profile.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            files[path] = body
            items.append(
                {
                    "kind": "agent",
                    "id": profile.id,
                    "name": profile.name,
                    "path": path,
                }
            )
        return items, files

    def _export_skills(
        self, ids: list[str]
    ) -> tuple[list[dict[str, Any]], dict[str, bytes], list[str]]:
        root = self.skills_root
        if not root.is_dir():
            raise DistributionError("io", f"没有可导出的 Skill 目录：{root}")
        wanted = set(ids)
        found: list[tuple[str, Path]] = []
        for skill_md in sorted(root.rglob("SKILL.md")):
            try:
                if not skill_md.is_file() or skill_md.is_symlink():
                    continue
                rel_dir = skill_md.parent.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if any(part.startswith(".") for part in rel_dir.split("/")):
                continue  # 跳过 staging / backup / 隐藏目录
            found.append((rel_dir, skill_md))
        if wanted:
            found = [(rel, path) for rel, path in found if rel in wanted]
            missing = sorted(wanted - {rel for rel, _ in found})
            if missing:
                raise DistributionError("conflict", f"未找到 Skill：{missing[0]}")
        if not found:
            raise DistributionError("io", "没有可导出的 Skill")
        if len(found) > _MAX_SKILL_FILES:
            raise DistributionError("size", f"Skill 数量超过上限 {_MAX_SKILL_FILES}")

        items: list[dict[str, Any]] = []
        files: dict[str, bytes] = {}
        notices: list[str] = []
        seen_names: set[str] = set()
        total_body = 0
        for rel_dir, skill_md in found:
            sid = _safe_skill_id(rel_dir)
            try:
                text = skill_md.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise DistributionError("io", f"Skill 读取失败：{sid}（{exc}）") from None
            name, _description, body = parse_skill_text(text, fallback_name=skill_md.parent.name)
            if not name:
                raise DistributionError("manifest", f"Skill 缺少名称：{sid}")
            if len(name) > _MAX_SKILL_NAME_CHARS or _NAME_RE.match(name):
                raise DistributionError("manifest", f"Skill 名称非法：{sid}")
            if not body:
                raise DistributionError("manifest", f"Skill 正文为空：{sid}")
            if name in seen_names:
                raise DistributionError("conflict", f"Skill 重名：{name}")
            seen_names.add(name)
            total_body += len(body.encode("utf-8"))
            if total_body > _MAX_SKILL_BODY_BYTES:
                raise DistributionError(
                    "size", f"Skill 正文总量超过上限 {_MAX_SKILL_BODY_BYTES} 字节"
                )

            for file in sorted(skill_md.parent.rglob("*")):
                if not file.is_file() or file.is_symlink():
                    continue
                rel = file.relative_to(skill_md.parent).as_posix()
                if rel != "SKILL.md" and Path(rel).suffix.lower() not in _TEXT_SUFFIXES:
                    notices.append(f"已跳过非文本附件：{sid}/{rel}")
                    continue
                try:
                    data = file.read_bytes()
                except OSError as exc:
                    raise DistributionError("io", f"Skill 附件读取失败：{sid}/{rel}（{exc}）") from None
                if len(data) > MAX_FILE_BYTES:
                    raise DistributionError("size", f"Skill 附件过大：{sid}/{rel}")
                path = f"files/skills/{sid}/{rel}"
                files[path] = data
                items.append(
                    {"kind": "skill", "id": sid, "name": name, "path": path}
                )
        return items, files, notices

    def _export_extensions(
        self, ids: list[str]
    ) -> tuple[list[dict[str, Any]], dict[str, bytes], list[str]]:
        try:
            servers = load_servers_strict(self.mcp_config_path)
        except McpError as exc:
            raise DistributionError("io", str(exc)) from None
        wanted = set(ids)
        if wanted:
            servers = [server for server in servers if server.name in wanted]
            missing = sorted(wanted - {server.name for server in servers})
            if missing:
                raise DistributionError("conflict", f"未找到扩展：{missing[0]}")
        items: list[dict[str, Any]] = []
        files: dict[str, bytes] = {}
        notices: list[str] = []
        for index, server in enumerate(sorted(servers, key=lambda item: item.name)):
            payload, redacted = _sanitize_server(server)
            path = f"files/extensions/{index:03d}.json"
            files[path] = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            items.append(
                {
                    "kind": "extension",
                    "id": server.name,
                    "name": server.name,
                    "path": path,
                }
            )
            if redacted:
                notices.append(f"扩展 {server.name} 的密钥/令牌已剥离，安装后需手工补全")
        return items, files, notices

    # ------------------------------------------------------------------ 查看
    def inspect(self, path: str | Path) -> dict[str, Any]:
        pkg = read_package(path, key=self.signing_key)
        summary = package_summary(pkg)
        summary["ok"] = True
        summary["requireSigned"] = self.require_signed
        summary["needsKey"] = summary["signature"] == "unverified"
        notices: list[str] = []
        if summary["kind"] == "extensions":
            for item in pkg["items"]:
                try:
                    payload = json.loads(pkg["files"][item["path"]].decode("utf-8"))
                except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(payload, dict) and payload.get("redacted"):
                    notices.append(f"扩展 {item['name']} 的参数已打码，安装后需手工补全")
        summary["notices"] = notices
        return summary

    # ------------------------------------------------------------------ 导入
    def import_package(
        self,
        path: str | Path,
        *,
        overwrite: bool = False,
        reload: bool = False,
        origin: str = "file",
        index_fingerprint: str = "",
        source: str = "",
    ) -> dict[str, Any]:
        pkg: dict[str, Any] | None = None
        try:
            pkg = read_package(
                path, key=self.signing_key, require_signed=self.require_signed
            )
            if pkg["signature"] == "unverified":
                raise DistributionError(
                    "signature", "包带签名，但本机未配置分发密钥，已拒绝导入"
                )
            result = self._apply(pkg, overwrite=overwrite, reload=reload)
        except DistributionError as exc:
            self._record_failure(
                str((pkg or {}).get("kind") or ""),
                str((pkg or {}).get("fingerprint") or ""),
                bool((pkg or {}).get("signed")),
                origin,
                exc.code,
            )
            raise
        self._record_import(
            kind=result["kind"],
            count=result["count"],
            fingerprint=str(result["fingerprint"])[:16],
            signed=bool(result["signed"]),
            ok=True,
            origin=origin,
        )
        if index_fingerprint:
            result["indexFingerprint"] = index_fingerprint
        if source:
            result["source"] = source
        return result

    def _apply(
        self, pkg: Mapping[str, Any], *, overwrite: bool, reload: bool
    ) -> dict[str, Any]:
        kind = str(pkg["kind"])
        if kind == "agents":
            installed, replaced = self._import_agents(pkg, overwrite)
            notice = "档案已合并；正在进行的讨论不会自动换人，重启会话后完全生效"
            needs_reload = False
            reload_error = ""
        elif kind == "skills":
            installed, replaced = self._import_skills(pkg, overwrite)
            notice = "Skill 已落盘；重启会话或切换工作区后生效"
            needs_reload = False
            reload_error = ""
        else:
            installed, replaced, needs_reload, reload_error, notice = self._import_extensions(
                pkg, overwrite, reload
            )
        result: dict[str, Any] = {
            "ok": True,
            "kind": kind,
            "count": len(pkg["items"]),
            "installed": installed,
            "replaced": replaced,
            "fingerprint": pkg["fingerprint"],
            "signed": bool(pkg["signed"]),
            "signature": pkg["signature"],
            "needsReload": needs_reload,
            "reloadError": reload_error,
            "notice": notice,
        }
        return result

    def _import_agents(
        self, pkg: Mapping[str, Any], overwrite: bool
    ) -> tuple[list[str], list[str]]:
        try:
            store = AgentStore.load(default_store_path(self.workspace))
        except AgentProfileError as exc:
            raise DistributionError("io", f"现有智能体档案无法读取，已拒绝覆盖：{exc}") from None
        view = dict(store.agents)
        readonly = readonly_tool_names()
        planned: list[AgentProfile] = []
        installed: list[str] = []
        replaced: list[str] = []
        seen: set[str] = set()
        for item in pkg["items"]:
            try:
                raw = json.loads(pkg["files"][item["path"]].decode("utf-8"))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DistributionError(
                    "manifest", f"档案不是合法 JSON：{item['path']}（{exc}）", item=item["path"]
                ) from None
            try:
                profile = AgentProfile.from_dict(raw)
            except AgentProfileError as exc:
                raise DistributionError(
                    "manifest", f"档案校验失败：{exc}", item=item["path"]
                ) from None
            if not profile.id:
                raise DistributionError("manifest", "档案缺少 id", item=item["path"])
            if profile.id in seen:
                raise DistributionError("conflict", f"包内档案 id 重复：{profile.id}")
            seen.add(profile.id)
            if profile.id in view:
                if not overwrite:
                    raise DistributionError("conflict", f"档案 id 已存在：{profile.id}")
                view.pop(profile.id)
                replaced.append(profile.id)
            try:
                validate_profile(profile, existing=view, readonly_tools=readonly)
            except AgentProfileError as exc:
                raise DistributionError(
                    "manifest", f"档案校验失败：{exc}", item=profile.id
                ) from None
            view[profile.id] = profile
            planned.append(profile)
            installed.append(profile.id)
        for profile in planned:
            store.upsert(profile)
        try:
            store.save()
        except AgentProfileError as exc:
            raise DistributionError("size", str(exc)) from None
        return installed, replaced

    def _import_skills(
        self, pkg: Mapping[str, Any], overwrite: bool
    ) -> tuple[list[str], list[str]]:
        root = self.skills_root
        groups: dict[str, dict[str, bytes]] = {}
        for item in pkg["items"]:
            sid = _safe_skill_id(item["id"])
            if sid != str(item["id"]).strip().strip("/"):
                raise DistributionError("path", f"Skill id 非法：{item['id']}")
            prefix = f"files/skills/{sid}/"
            if not str(item["path"]).startswith(prefix):
                raise DistributionError("path", f"Skill 文件路径非法：{item['path']}")
            groups.setdefault(sid, {})[str(item["path"])[len(prefix):]] = pkg["files"][item["path"]]

        total_body = 0
        prepared: list[tuple[str, dict[str, bytes]]] = []
        seen_names: set[str] = set()
        for sid, entries in groups.items():
            rel = "SKILL.md"
            if rel not in entries:
                raise DistributionError("manifest", f"Skill 缺少 SKILL.md：{sid}")
            try:
                text = entries[rel].decode("utf-8")
            except UnicodeDecodeError:
                raise DistributionError("manifest", f"SKILL.md 不是 UTF-8：{sid}") from None
            name, _description, body = parse_skill_text(text, fallback_name=Path(sid).name)
            if not name or len(name) > _MAX_SKILL_NAME_CHARS or _NAME_RE.match(name):
                raise DistributionError("manifest", f"Skill 名称非法：{sid}")
            if not body:
                raise DistributionError("manifest", f"Skill 正文为空：{sid}")
            if name in seen_names:
                raise DistributionError("conflict", f"包内 Skill 重名：{name}")
            seen_names.add(name)
            total_body += len(body.encode("utf-8"))
            if total_body > _MAX_SKILL_BODY_BYTES:
                raise DistributionError(
                    "size", f"Skill 正文总量超过上限 {_MAX_SKILL_BODY_BYTES} 字节"
                )
            for file_name in entries:
                if file_name == "SKILL.md":
                    continue
                if Path(file_name).suffix.lower() not in _TEXT_SUFFIXES:
                    raise DistributionError(
                        "path", f"Skill 包内只允许文本附件：{sid}/{file_name}"
                    )
            target = root / sid
            _inside(root, target)
            if target.exists() and not overwrite:
                raise DistributionError("conflict", f"Skill 已存在：{sid}")
            prepared.append((sid, entries))

        if not prepared:
            raise DistributionError("manifest", "包内没有可安装的 Skill")
        return self._commit_skills(root, prepared, overwrite)

    def _commit_skills(
        self,
        root: Path,
        prepared: list[tuple[str, dict[str, bytes]]],
        overwrite: bool,
    ) -> tuple[list[str], list[str]]:
        root.mkdir(parents=True, exist_ok=True)
        stage = root / f".staging-{uuid.uuid4().hex}"
        backups: list[tuple[Path, Path]] = []
        applied: list[Path] = []
        installed: list[str] = []
        replaced: list[str] = []
        try:
            for sid, entries in prepared:
                dest = stage / sid
                dest.mkdir(parents=True, exist_ok=True)
                for rel, data in entries.items():
                    target = dest / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            for sid, _entries in prepared:
                target = root / sid
                target.parent.mkdir(parents=True, exist_ok=True)
                backup: Path | None = None
                if target.exists():
                    backup = root / f".backup-{uuid.uuid4().hex}"
                    os.replace(target, backup)
                    backups.append((backup, target))
                    replaced.append(sid)
                os.replace(stage / sid, target)
                applied.append(target)
                installed.append(sid)
            for _backup, _target in backups:
                shutil.rmtree(_backup, ignore_errors=True)
            backups.clear()
            return installed, replaced
        except BaseException:
            for target in reversed(applied):
                shutil.rmtree(target, ignore_errors=True)
            for backup, target in reversed(backups):
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                try:
                    os.replace(backup, target)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            for backup, _target in backups:
                shutil.rmtree(backup, ignore_errors=True)

    def _import_extensions(
        self, pkg: Mapping[str, Any], overwrite: bool, reload: bool
    ) -> tuple[list[str], list[str], bool, str, str]:
        if not (self.extensions_enabled and self.mcp_enabled):
            raise DistributionError(
                "policy", "扩展 / MCP 未启用，已拒绝写入（避免落一份不会生效的配置）"
            )
        try:
            existing = {
                server.name: server for server in load_servers_strict(self.mcp_config_path)
            }
        except McpError as exc:
            raise DistributionError("io", str(exc)) from None
        merged = dict(existing)
        installed: list[str] = []
        replaced: list[str] = []
        seen: set[str] = set()
        for item in pkg["items"]:
            try:
                payload = json.loads(pkg["files"][item["path"]].decode("utf-8"))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DistributionError(
                    "manifest", f"扩展不是合法 JSON：{item['path']}", item=item["path"]
                ) from None
            server = self._extension_from_payload(payload, item["path"])
            if server.name in seen:
                raise DistributionError("conflict", f"包内扩展重名：{server.name}")
            seen.add(server.name)
            if server.name in merged:
                if not overwrite:
                    raise DistributionError("conflict", f"扩展已存在：{server.name}")
                replaced.append(server.name)
            merged[server.name] = server
            installed.append(server.name)
        try:
            save_servers(merged.values(), self.mcp_config_path)
        except OSError as exc:
            raise DistributionError("io", f"MCP 配置写入失败：{exc}") from None
        reload_error = ""
        if reload:
            if self._reload is None:
                reload_error = "宿主未提供重载回调"
            else:
                try:
                    self._reload()
                except Exception as exc:  # noqa: BLE001 — 外部 server 起不来不撤销导入
                    reload_error = str(exc)
        return (
            installed,
            replaced,
            True,
            reload_error,
            "扩展配置已写入；默认不自动重载，请确认后手动重载（包内 env 不会被导入）",
        )

    @staticmethod
    def _extension_from_payload(payload: object, item: str) -> McpServerConfig:
        if not isinstance(payload, dict):
            raise DistributionError("manifest", "扩展条目需为对象", item=item)
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 64 or any(ord(ch) < 32 for ch in name):
            raise DistributionError("manifest", "扩展 name 非法", item=item)
        transport = str(payload.get("transport") or "stdio").lower()
        if transport not in ("stdio", "http"):
            raise DistributionError("manifest", f"扩展 {name} 的 transport 非法", item=item)
        args_raw = payload.get("args") or []
        if not isinstance(args_raw, list):
            raise DistributionError("manifest", f"扩展 {name} 的 args 需为数组", item=item)
        args = tuple(str(value) for value in args_raw)
        if transport == "http":
            url = str(payload.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                raise DistributionError("manifest", f"扩展 {name} 的 url 非法", item=item)
            return McpServerConfig(name=name, transport="http", url=url)
        command = str(payload.get("command") or "").strip()
        if not command:
            raise DistributionError("manifest", f"扩展 {name} 缺少 command", item=item)
        # env 一律忽略：包不应该向宿主进程注入环境变量。
        return McpServerConfig(
            name=name, transport="stdio", command=command, args=args
        )

    # ------------------------------------------------------------------ 内网源
    def read_index(self, source: str) -> dict[str, object]:
        return read_index_source(source)

    def install_from_index(
        self,
        source: str,
        entry_id: str,
        *,
        overwrite: bool = False,
        reload: bool = False,
    ) -> dict[str, Any]:
        index = read_index_source(source)
        entries = index["packages"]
        entry = next(
            (item for item in entries if item["id"] == str(entry_id or "").strip()),
            None,
        )
        if entry is None:
            raise DistributionError("conflict", f"index 中没有条目：{entry_id}")
        raw, _resolved = fetch_package(source, entry)
        origin = "http" if str(source).lower().startswith(("http://", "https://")) else "file"
        result = self.import_package(
            raw,
            overwrite=overwrite,
            reload=reload,
            origin=origin,
            index_fingerprint=str(index["fingerprint"]),
            source=str(source),
        )
        result["entry"] = dict(entry)
        return result


__all__ = ["DistributionService", "KINDS"]
