"""协作落盘目标（M35-A4）：本地工作区 / 远端工作区共用一套 apply/rollback。

协作服务的「记录、留底、审计」是本机资产，永远写在
`.vibe/collaborations/`；但**交付物落到哪里**取决于当前工作区。A 阶段之前
这里只有本地一种实现，代码里到处是 `Path` / `shutil.copy2` / `path.exists()`。
要把 apply/rollback 延伸到远端，又不复制一整套事务逻辑，就把「目标文件系统」
收成一个小接口：

- `LocalTarget`：原实现，行为逐字节不变；
- `RemoteTarget`：路径解析走 `RemotePathGuard`，读写在 SSHTransport 上做，
  写入沿用 `write_bytes()` 的「同目录临时文件 + mv」原子语义。

**留底永远在本机**：`backup()` 把远端字节读回本地备份文件，`restore()` 再写回
远端。这样即使远端机器失联，应用记录与回滚依据仍在。

关于符号链接：目标文件本身是链接时一律拒绝（本地 `Path.is_symlink`、远端
`test -L`，都是 POSIX 必备能力），避免写穿到工作区之外。
"""

from __future__ import annotations

import hashlib
import posixpath
import shutil
from pathlib import Path
from typing import Any

from ..errors import SandboxViolation
from ..remote.errors import RemoteError
from ..remote.workspace import RemoteWorkspace
from .service import CollaborationError, local_file

__all__ = ["LocalTarget", "RemoteTarget", "target_for"]

# 单文件搬运上限：协作产物是代码/文档，32 MiB 已远超合理范围；
# 超过就明确报错，而不是把整块内容读进内存。
MAX_TRANSFER_BYTES = 32 * 1024 * 1024


def _check_parts(name: str) -> None:
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise CollaborationError("成果路径必须是相对路径")
    if any(part in {".git", ".vibe"} for part in Path(name).parts):
        raise CollaborationError("成果路径越界或属于内部目录")


class LocalTarget:
    """本机工作区（与 A 阶段之前的行为一致）。"""

    remote = False

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()

    # ---------------------------------------------------------------- 路径
    def resolve_dir(self, target: Any) -> tuple[Path, str]:
        if target in (None, "", "."):
            return self.workspace, ""
        _check_parts(str(target))
        rel = Path(str(target)).as_posix()
        root = (self.workspace / rel).resolve()
        if root == self.workspace.resolve() or not root.is_relative_to(self.workspace.resolve()):
            raise CollaborationError("交付目录越界")
        return root, rel

    def key_for(self, root_rel: str, name: str) -> str:
        """拼出工作区相对 key。**不解析软链** —— 解析会把链接身份丢掉，
        让「目标是符号链接」这条拦截失效。"""
        _check_parts(name)
        rel = posixpath.normpath(posixpath.join(root_rel, name))
        if rel in ("", ".", "..") or rel.startswith("../") or rel.startswith("/"):
            raise CollaborationError("成果路径越界或属于内部目录")
        _check_parts(rel)
        return rel

    def record_path(self, key: str) -> str:
        return key

    def key_of(self, value: str) -> str:
        return value

    def approval_root(self, rel: str) -> Path:
        return (self.workspace / rel).resolve() if rel else self.workspace

    def _abs(self, key: str) -> Path:
        return local_file(self.workspace, key)

    # ---------------------------------------------------------------- 查询
    def exists(self, key: str) -> bool:
        return self._abs(key).exists()

    def is_dir(self, key: str) -> bool:
        return self._abs(key).is_dir()

    def is_symlink(self, key: str) -> bool:
        """检查链接**本身**：不能用 resolve 后的路径判断，那会跟到目标上去。"""
        path = self.workspace / key
        try:
            path.relative_to(self.workspace)
        except ValueError:
            return False
        return path.is_symlink()

    def is_file(self, key: str) -> bool:
        return self._abs(key).is_file()

    def digest(self, key: str) -> str:
        return hashlib.sha256(self._abs(key).read_bytes()).hexdigest()

    # ---------------------------------------------------------------- 写入
    def copy_in(self, source: Path, key: str) -> None:
        destination = self._abs(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._copy_atomic(source, destination)

    def backup(self, key: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self._abs(key), destination)

    def restore(self, key: str, source: Path) -> None:
        destination = self._abs(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    def delete(self, key: str) -> None:
        self._abs(key).unlink()

    @staticmethod
    def _copy_atomic(source: Path, target: Path) -> None:
        temp = target.with_name("." + target.name + ".tmp-" + hashlib.md5(
            str(target).encode()).hexdigest()[:8])
        try:
            shutil.copyfile(source, temp)
            temp.replace(target)
        finally:
            if temp.exists():
                temp.unlink()


class RemoteTarget:
    """远端工作区。记录与备份仍由服务写在本机。"""

    remote = True

    def __init__(self, workspace: RemoteWorkspace, *, sub: str = "") -> None:
        self.workspace = workspace
        self.conn = workspace.conn
        # 工作区根相对连接 root 的子目录。记录的展示路径、越界判定都以它为基准，
        # 与 `@remote/<连接>/<子目录>` 的命名空间写法保持一致。
        self.sub = sub or ""

    # ---------------------------------------------------------------- 路径
    def resolve_dir(self, target: Any) -> tuple[str, str]:
        rel = self._normalize_rel(target, allow_empty=True)
        display = f"@remote/{self.conn.name}/{rel}".rstrip("/")
        return display, rel

    def _normalize_rel(self, value: Any, *, allow_empty: bool) -> str:
        text = "" if value in (None, "", ".") else str(value)
        if not text:
            if allow_empty:
                return self.sub
            raise CollaborationError("成果路径必须是相对路径")
        _check_parts(text)
        rel = posixpath.normpath(posixpath.join(self.sub, text))
        if rel.startswith("../") or rel == ".." or rel.startswith("/"):
            raise CollaborationError("成果路径越界")
        try:
            self.workspace.guard.normalize(rel)
        except SandboxViolation as exc:
            raise CollaborationError(str(exc)) from exc
        return rel

    def key_for(self, root_rel: str, name: str) -> str:
        _check_parts(name)
        rel = posixpath.normpath(posixpath.join(root_rel, name))
        if rel.startswith("../") or rel == ".." or rel.startswith("/"):
            raise CollaborationError("成果路径越界")
        try:
            self.workspace.guard.normalize(rel)
        except SandboxViolation as exc:
            raise CollaborationError(str(exc)) from exc
        return rel

    def record_path(self, key: str) -> str:
        return f"@remote/{self.conn.name}/{key}"

    def approval_root(self, rel: str) -> str:
        return f"@remote/{self.conn.name}/{rel}".rstrip("/")

    def key_of(self, value: str) -> str:
        """接受「记录里的展示路径」或「工作区相对路径」，统一成内部 key。"""
        prefix = f"@remote/{self.conn.name}/"
        return value[len(prefix):] if value.startswith(prefix) else value

    def _abs(self, key: str) -> str:
        return self.workspace.guard.normalize(self.key_of(key))

    # ---------------------------------------------------------------- 查询
    def exists(self, key: str) -> bool:
        return self.workspace.transport.exists(self._abs(key))

    def is_dir(self, key: str) -> bool:
        return self.workspace.transport.is_dir(self._abs(key))

    def is_symlink(self, key: str) -> bool:
        return self.workspace.transport.is_symlink(self._abs(key))

    def is_file(self, key: str) -> bool:
        return self.exists(key) and not self.is_dir(key) and not self.is_symlink(key)

    def digest(self, key: str) -> str:
        path = self._abs(key)
        data = self.workspace.transport.read_bytes(path, max_bytes=MAX_TRANSFER_BYTES)
        return hashlib.sha256(data).hexdigest()

    # ---------------------------------------------------------------- 写入
    def copy_in(self, source: Path, key: str) -> None:
        path = self._abs(key)
        self.workspace.transport.makedirs(posixpath.dirname(path) or "/")
        self.workspace.transport.write_bytes(path, source.read_bytes())

    def backup(self, key: str, destination: Path) -> None:
        path = self._abs(key)
        data = self.workspace.transport.read_bytes(path, max_bytes=MAX_TRANSFER_BYTES)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)

    def restore(self, key: str, source: Path) -> None:
        path = self._abs(key)
        self.workspace.transport.makedirs(posixpath.dirname(path) or "/")
        self.workspace.transport.write_bytes(path, source.read_bytes())

    def delete(self, key: str) -> None:
        try:
            self.workspace.transport.delete_file(self._abs(key))
        except RemoteError as exc:
            if exc.kind == "notfound":
                return
            raise


def target_for(config: Any, workspace: Path) -> LocalTarget | RemoteTarget:
    """按当前工作区模式选目标。远端连接失效时直接报错，不回退本地。"""
    from ..execution import default_connection
    from ..remote.degrade import is_remote_workspace

    if not is_remote_workspace(config):
        return LocalTarget(workspace)
    conn = default_connection(config)
    from ..remote.roots import parse_ns_root
    from ..remote.workspace import open_workspace

    _name, sub = parse_ns_root(str(getattr(config, "remote_workspace", "") or ""))
    return RemoteTarget(open_workspace(conn), sub=sub)
