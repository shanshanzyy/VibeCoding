"""会话层：把 Agent 包装成一个可被界面远程驱动、且随时能中断的会话。

## 这里真正解决的问题

Agent 的两处接口天生是「同步、面向单机」的：

- `AgentHooks` 是回调，M0 里它直接 `print` 到终端；
- `Approver` 是个**阻塞**函数，M0 里它 `input()` 等用户敲键盘。

搬到界面上之后，审批变成了「Agent 线程暂停 → 事件推给浏览器 → 用户点按钮 →
HTTP 请求到达 → 唤醒 Agent 线程」。本模块用「事件总线 + 一次性的
`threading.Event` 会合点」把这条链路接起来，**不改动 Agent 循环一行逻辑**——
循环仍然以为自己在等一个同步函数返回。这是让 Core 保持与界面无关的关键。

## 失效安全（fail-safe）

审批闸门在以下任一情况一律**拒绝**，绝不默认放行：

- 超时未响应（默认 30 分钟）
- 当前没有任何界面连着（没人能按按钮）
- 任务已被请求中断

理由很直接：这道闸门是 ADR-008 的最后一道防线，它的默认值必须是「不放行」。
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import os
import posixpath
import shlex
import shutil
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

from .. import gitinfo
from .. import navigation
from .. import search as search_core
from ..audit import digest, record_session_end, record_session_start, verify_chain
from ..diagnostics import (
    LOGS,
    TIMING,
    app_info,
    safe_config,
    safe_path,
    safe_url,
    scrub_obj,
    scrub_text,
)
from ..config import Config
from ..context import build_refs_prompt
from ..context.images import identify_image, to_message_parts
from ..edit import (
    Hunk,
    TextDoc,
    EditTransaction,
    TransactionError,
    apply_hunks,
    commit_plan,
    plan_overwrite,
    split_hunks,
)
from ..edit.patcher import _diff
from ..errors import AgentError, LLMError, SandboxViolation, ToolError
from ..index import IndexWatcher, peek_index
from ..index.lexical import OVERLAP_LINES, WINDOW_LINES
from ..llm import (
    LLMClient,
    build_completion_prompt,
    build_rewrite_prompt,
    clean_completion_text,
    window_completion_context,
)
from ..loop import Agent, AgentHooks, ApprovalRequest, RunStats
from ..memory import MemoryStore
from ..lsp.manager import _uri_to_path, _workspace_edit_files, get_manager
from ..mcp.client import McpError as McpClientError
from ..mcp.manager import get_manager as get_mcp_manager
from ..mcp.registry import (
    NAME_PREFIX as MCP_NAME_PREFIX,
    load_servers as load_mcp_servers,
    merge_mcp,
    save_servers as save_mcp_servers,
    _to_server as _parse_mcp_server,
)
from ..preview_media import draft_rank
from ..review import (
    ModelReview,
    build_materials,
    build_review_messages,
    normalize_path,
    parse_diff,
    parse_model_output,
    reconcile_verdict,
    run_rules,
)
from ..sandbox import Risk
from ..execution import ExecTimeout, run_capture
from ..remote.connection import RemoteConnection, make_connection
from ..remote.degrade import is_remote_workspace, remote_degraded
from ..remote.errors import RemoteConfigError, RemoteError
from ..remote.roots import PREFIX, RemoteRoot, parse_ns_root, validate_root
from ..remote.session import ChangeEntry, RemoteSessions
from ..remote.store import RemoteStore, load_store, store_path_for
from ..remote.tunnel import MAX_TUNNELS, TunnelManager
from ..remote.workspace import open_workspace, transport_for
from ..terminal.manager import (
    TerminalError,
    default_shell_argv,
    get_manager as get_terminal_manager,
    shell_label,
)
from ..testing import collect as collect_tests, run as run_tests
from ..tools import (
    WEB_FETCH_SPEC,
    WEB_SEARCH_SPEC,
    ToolRegistry,
    ToolResult,
    ToolPreview,
    build_default_registry,
)
from ..tools.base import DEFAULT_IGNORED_DIRS, MAX_SCAN_BYTES
from ..tools.fs import _FILE_FOOTER, _FILE_HEADER
from ..tools.remote import _backup_before_write, locate_remote_turn, restore_turn
from ..tools.plan import PLAN_STATUSES
from ..update.service import UpdateOptions, UpdateService
from ..governance.client import GovernanceClient, GovernanceError
from ..governance.credentials import CredentialStore
from ..governance.runtime import is_config_locked, wire
from . import protocol as P
from . import visual
from .bus import EventBus
from .files import file_digest
from .store import SessionStore, validate_message_group

# 审批等待上限。超时即拒 —— 见模块头的失效安全说明。
DEFAULT_APPROVAL_TIMEOUT = 30 * 60

# 单次预演内容的上限。整文件写入可能有好几 MB，直接塞进事件流会拖垮界面。
MAX_PREVIEW_BYTES = 200_000

# 行内改写的选区上限。选区过大时模型改写质量骤降，也会把提示词撑爆；
# 宁可让用户缩小选区，也不要产出一份没法审阅的巨型 diff。
MAX_REWRITE_CHARS = 60_000
REWRITE_CONTEXT_LINES = 20

# 补全去重缓存（D3+）。只吃「打字停顿后重复触发」这一小段窗口；条目数封顶防无界增长。
# 只在内存、随会话消亡，绝不落盘 —— 补全正文不长期留存（ADR-006）。
COMPLETION_CACHE_TTL = 30.0  # 秒
COMPLETION_CACHE_MAX = 32

# 远端 @folder 引用一次最多列多少条（与本地 @folder 的渲染上限同量级）。
REMOTE_REF_LISTING_MAX = 400

# 远程终端的伪终端自检宽限期。本地 2.5s 足够，但 ssh 要握手 + 远端登录 +
# 加载 rc 文件，慢链路上很容易超过 —— 提前判「哑终端」会把一条好 PTY 降级成管道。
REMOTE_TERM_PROBE_SECONDS = 20.0


def remote_terminal_argv(sessions: Any, remote_workspace: str) -> tuple[list[str], str]:
    """拼「远程终端」的 argv：`ssh -tt <加固参数> <host> [cd <root> && exec $SHELL -l]`。

    返回 `(argv, 连接名)`。为什么走本地 ssh 子进程而不是另开协议：终端通路本来就是
    「本机起一个子进程、由伪终端接管按键与屏幕」，远程只是把子进程从 `powershell.exe`
    换成 `ssh` —— 按键、回显、resize、断开收尾全部复用现有链路（ADR-016 的边界一条不破）。
    `-tt` 是**强制分配远端 TTY**，没有它远端不认「交互式」、`vim`/`top` 直接退化。

    起始目录取连接的 root（外加 `@remote/<连接>/<子目录>` 里的子目录），用
    `cd <quoted> && exec "$SHELL" -l` 交回登录 shell —— 这条串要同时兼容
    bash/zsh/sh/fish，所以只用「单引号路径 + $SHELL + exec」这三样都成立的写法。
    """
    conn = sessions.active()
    if conn is None:
        raise ValueError("远程工作区尚未连上，无法启动远程终端")
    transport = sessions.require_workspace().transport
    # `-tt` 与端口转发的 `-T` 一样，是**代码拼出的常量**，不是用户可达的逃生口。
    argv = transport.base_argv(extra_options=["-tt"])
    _connection, sub = parse_ns_root(remote_workspace)
    start = str(getattr(conn, "root_normalized", "") or "")
    if sub:
        start = posixpath.join(start or "/", sub)
    if start and start != "/":
        argv.append(f"cd {shlex.quote(start)} && exec \"$SHELL\" -l")
    return argv, str(getattr(conn, "name", "") or "")


def _workspace_is_remote_doorplate(workspace: Any) -> bool:
    """工作区是不是 M11 §7 的「远端项目门牌」：除 `.vibe/` 外没有任何本地内容。

    M11 §7 的专用工作区就是「只放 `.vibe/remote.json` 的空本地目录」。用它把
    「远端项目工作区」与「本地项目顺手加了远端连接」区分开 —— 后者仍然应该起
    本机终端，不能因为 `.vibe/remote.json` 存在就把用户的本地 shell 换成 ssh。
    """
    try:
        entries = [
            entry for entry in Path(str(workspace)).iterdir() if entry.name != ".vibe"
        ]
    except OSError:
        return False
    return not entries


def manifest_terminal_argv(config: Any) -> tuple[list[str], str] | None:
    """「清单驱动的远端项目工作区」里的终端：同样落在远端设备上（M11 §7）。

    有些工作区本身就是**远端项目的门牌号** —— 目录里只有 `.vibe/remote.json`，
    代码全在设备上。这种工作区里起本地 shell 只会得到一个看着像项目、实际一行
    代码都没有的本机路径（用户以为在操作远端，命令却全跑在本机），所以这里把
    终端也接到清单里解析出来的那台设备上。

    返回 `None` 表示「本工作区不是这种门牌工作区」→ 调用方按本机终端处理：
    没有清单，或者本地还有项目文件（那是一个本地工作区，只是碰巧配了远端连接）。
    连接解析沿用 `RemoteStore.resolve` 的三级兜底（默认 > 唯一那条）；多条又没设
    默认时**不猜**，让错误原样上抛（猜错就是把命令打到错的机器上）。
    """
    if not _workspace_is_remote_doorplate(getattr(config, "workspace", "")):
        return None
    store = RemoteStore.load(store_path_for(config))
    if not store.names():
        return None
    conn = store.resolve(None)
    argv = transport_for(conn).base_argv(extra_options=["-tt"])
    start = str(getattr(conn, "root_normalized", "") or "")
    if start and start != "/":
        argv.append(f"cd {shlex.quote(start)} && exec \"$SHELL\" -l")
    return argv, str(getattr(conn, "name", "") or "")


def _remote_listing_text(ns_path: str, entries: list[dict[str, Any]]) -> str:
    """把远端 `list_dir` 的结果渲染成与本地 `@folder` 同构的一层清单。

    远端不返回 `Path`，因此不能复用 `render_dir_listing`；但口径必须一致：
    目录带 `/`、文件带字节数、跳过忽略目录与点开头项、空目录明说「空目录」。
    """
    lines = [f"{ns_path}/"]
    ordered = sorted(
        entries,
        key=lambda e: (
            str(e.get("type") or "") != "d",
            str(e.get("name") or "").lower(),
        ),
    )
    shown = 0
    for entry in ordered:
        if shown >= REMOTE_REF_LISTING_MAX:
            lines.append("  ... （条目过多，已截断）")
            break
        name = str(entry.get("name") or "")
        if not name or name in DEFAULT_IGNORED_DIRS or name.startswith("."):
            continue
        if str(entry.get("type") or "") == "d":
            lines.append(f"  {name}/")
        else:
            size = int(entry.get("size") or 0)
            lines.append(f"  {name}  ({size} B)")
        shown += 1
    if shown == 0:
        lines.append("  （空目录）")
    return "\n".join(lines)


def _clip_completion_lines(text: str, max_lines: int) -> str:
    """块补全的行数硬上限（M35-E1）。``max_lines <= 0`` 原样返回。"""
    if max_lines <= 0:
        return text
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines])


def _completion_cache_key(
    rel: str, prefix: str, suffix: str, limit: int, fim: bool, mode: str = ""
) -> str:
    """补全缓存键：把「影响结果的全部输入」并进指纹。

    开关 FIM / 改 token 上限 / 换上下文都改变结果，因此必须一起参与哈希 ——
    否则改了配置却命中旧缓存，用户会看到「设置没生效」。换模型由调用方
    `invalidate_completion_cache()` 覆盖。``mode`` 只在块补全时传入，
    行内模式保持原有指纹形态。
    """
    raw = f"{rel}\x00{prefix}\x00{suffix}\x00{limit}\x00{int(fim)}"
    if mode:
        raw += f"\x00{mode}"
    return digest(raw)


# 重命名新名称的长度上限。标识符没这么长，设上限是为了挡住「整段代码当名字」。
MAX_RENAME_NAME = 64

# 增量事件的节流参数（A1）。本地模型每秒吐几十 token，逐 token 发 SSE 会让
# 事件总线的回放历史被 delta 淹没；攒够一小段再发，实时感几乎无损。
DELTA_FLUSH_INTERVAL = 0.12  # 秒
DELTA_FLUSH_CHARS = 96


class BusyError(RuntimeError):
    """已有任务在执行中。"""


class StaleFileError(RuntimeError):
    """保存时磁盘内容与打开时的指纹不符 —— 乐观锁拒绝覆盖（D11）。"""


def _clip(text: str, limit: int = MAX_PREVIEW_BYTES) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def serialize_preview(preview: ToolPreview) -> dict[str, Any]:
    """把预演结果转成可 JSON 化的字典（供 SSE 推送）。"""
    body, clipped = _clip(preview.body)
    return {
        "kind": preview.kind,
        "body": body,
        "summary": preview.summary,
        "error": preview.error,
        "clipped": clipped,
    }


def _lsp_registration(config: Config) -> bool | None:
    """`lsp_diagnostics` 是否注册：`off` 明确不注册，其余交给 PATH 自动探测。

    返回 None = 「你自己探」（`build_default_registry` 会跑 `shutil.which`）——
    本机装了什么语言服务器只有运行时才知道，不该在配置层硬编码。

    远程工作区（M13）：本机语言服务器够不到远端的文件，**注册了只会给出假阴性**
    ——「诊断说没问题」比「明确说这一项不可用」难排查十倍，所以这里直接不注册。
    """
    if str(getattr(config, "remote_workspace", "") or "") and getattr(
        config, "remote_enabled", False
    ):
        return False
    mode = str(getattr(config, "lsp_mode", "auto") or "auto")
    return False if mode == "off" else None


def _mcp_registration(config: Config) -> list | None:
    """MCP 是否接入、接入哪些 server。

    返回 None = **未启用**（`mcp_enabled=false`，即默认）—— 与今天逐字节一致，
    不 spawn 任何子进程。启用时读 servers 配置文件；文件读不出来只记原因，
    返回空列表，绝不让会话启动失败。
    """
    if not getattr(config, "mcp_enabled", False):
        return None
    manager = get_mcp_manager()
    manager.bind_workspace(config.workspace)
    manager.set_timeout(int(getattr(config, "mcp_timeout", 30) or 30))
    try:
        return load_mcp_servers(config.mcp_config_path)
    except McpClientError as exc:
        manager.set_config_error(str(exc))
        return []


def _ssh_probe() -> dict[str, Any]:
    """本机是否有系统 ssh 客户端（远程链路的前提）。

    只回「有没有、路径是什么」—— 这是本机基础设施信息，给界面用来在
    「远程」面板上直说「本机没装 ssh，连不了」，而不是让用户点了「打开」才报错。
    """
    path = shutil.which("ssh")
    return {"available": bool(path), "path": path or ""}


def _spec_text(spec: Mapping[str, Any], key: str, base: Any, default: str = "") -> str:
    """取一个字符串字段（缺省沿用 `base` 的值）。类型不对就明确报错，不静默转型。"""
    if key in spec:
        value = spec[key]
    elif base is not None and hasattr(base, key):
        value = getattr(base, key)
    else:
        value = default
    if value is None:
        return default
    if not isinstance(value, str):
        raise AgentError(f"{key} 需为字符串（实际: {type(value).__name__}）")
    return value


def _spec_int(spec: Mapping[str, Any], key: str, base: Any, default: int) -> int:
    if key in spec:
        value = spec[key]
    elif base is not None and hasattr(base, key):
        value = getattr(base, key)
    else:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise AgentError(f"{key} 需为整数（实际: {value!r}）")
    return value


def _int_or_zero(value: Any) -> int:
    """审计用：把「可能不是整数」的入参收敛成整数，**绝不因为记审计而失败**。

    审计写不进去比少记一条严重得多（链断了之后所有后续条目都要重算），
    所以这里宁可记 0，也不在异常路径上再抛一次。
    """
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _spec_flag(spec: Any, key: str, default: bool = False) -> bool:
    """取一个布尔字段（`spec` 不是对象时直接回默认值，供 add 的 `default` 用）。"""
    if not isinstance(spec, dict):
        return default
    value = spec.get(key, default)
    if not isinstance(value, bool):
        raise AgentError(f"{key} 需为布尔值（实际: {value!r}）")
    return value


def _connection_from_spec(spec: object, *, base: RemoteConnection | None) -> RemoteConnection:
    """把界面提交的 spec 变成一条**已校验**的连接。

    `base` 给出时是「更新」：缺省字段沿用原值（部分更新也成立，但不支持改名 ——
    名字是清单主键，改名等于「删一条 + 加一条」，界面该显式做这两步）。
    没给 `base` 时是「新增」，`name` / `host` 必须有。
    """
    if not isinstance(spec, dict):
        raise AgentError("连接配置需为 JSON 对象（spec）")
    spec = dict(spec)
    # 允许界面用一个 `target`（`user@host`）字段，与 CLI 的写法对齐。
    if "target" in spec:
        target = _spec_text(spec, "target", None)
        user_part, _, host_part = target.rpartition("@")
        spec.setdefault("user", user_part)
        spec.setdefault("host", host_part or target)
    name = _spec_text(spec, "name", base, "")
    if base is not None:
        name = base.name  # 改名不走 update（见 docstring）
    if not name:
        raise AgentError("连接缺少 name")
    # 逐项校验前先看字段类型 —— 类型错的报错要比「host 格式非法」更早、更准。
    _spec_text(spec, "host", base, "")
    _spec_int(spec, "port", base, 22)
    _spec_int(spec, "connect_timeout", base, 10)
    _spec_int(spec, "command_timeout", base, 120)
    _spec_flag(spec, "allow_write", base.allow_write if base is not None else False)
    _spec_flag(spec, "allow_shell", base.allow_shell if base is not None else False)
    conn = make_connection(
        name,
        _spec_text(spec, "host", base, ""),
        user=_spec_text(spec, "user", base, ""),
        port=_spec_int(spec, "port", base, 22),
        root=_spec_text(spec, "root", base, "/"),
        identity_file=_spec_text(spec, "identity_file", base, ""),
        proxy_jump=_spec_text(spec, "proxy_jump", base, ""),
        host_key_policy=_spec_text(spec, "host_key_policy", base, "accept-new"),
        connect_timeout=_spec_int(spec, "connect_timeout", base, 10),
        command_timeout=_spec_int(spec, "command_timeout", base, 120),
        allow_write=_spec_flag(spec, "allow_write", base.allow_write if base is not None else False),
        allow_shell=_spec_flag(spec, "allow_shell", base.allow_shell if base is not None else False),
        note=_spec_text(spec, "note", base, ""),
    )
    # 最后收一次缺口：新增时 host 不能为空（`make_connection` 的校验会拦格式，
    # 但空串在 `_HOST_RE` 下同样非法 —— 这条只为把报错说成人话）。
    if not conn.host:
        raise AgentError("连接缺少 host（形如 `user@host` 或 `host`）")
    return conn


def _connection_view(conn: RemoteConnection, store: RemoteStore) -> dict[str, Any]:
    """单条连接的对外视图（与清单端点同形，供增 / 改 / 权限位端点复用）。"""
    return {
        **conn.to_dict(),
        "display": conn.display,
        "default": conn.name == store.default_name,
        "problems": conn.problems(),
    }


# 远端条目类型 → 界面的可读分类。`?` 是「远端没有 python3/find，拿不到类型」
# 那一档（见 transport.list_dir），如实标成 unknown，不假装是文件或目录。
_REMOTE_KINDS = {"d": "dir", "f": "file", "l": "link"}


def _diagnostic_api(item: dict[str, Any]) -> dict[str, Any]:
    """把 LSP 的 0 基位置转成对前端友好的形态（行号 1 基，列 0 基）。"""
    return {
        "line": int(item.get("line") or 0) + 1,
        "char": int(item.get("char") or 0),
        "endLine": int(item.get("endLine") or 0) + 1,
        "endChar": int(item.get("endChar") or 0),
        "severity": str(item.get("severity") or "info"),
        "message": str(item.get("message") or ""),
        "source": str(item.get("source") or ""),
        "code": str(item.get("code") or ""),
    }


def _apply_lsp_edits(text: str, edits: list[dict[str, Any]]) -> str | None:
    """按 LSP 的 `TextEdit` 列表改一份正文。

    位置是 0 基 (line, character)。**从后往前应用**，否则前面的编辑会挪动
    后面编辑的坐标。偏移量在**同一份原文**上一次性算好，因此天然免疫这个问题 ——
    实际上是「先算全部区间，再按倒序一次性拼接」。

    区间重叠（服务器给了互相冲突的编辑）返回 None，宁可整批不应用，
    也不要产出一份半对半错的代码。
    """
    lines = text.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)

    def pos_of(line: int, char: int) -> int:
        index = max(0, min(int(line), len(lines) - 1))
        base = offsets[index]
        return base + max(0, min(int(char), len(lines[index])))

    spans: list[tuple[int, int, str]] = []
    for edit in edits or []:
        if not isinstance(edit, dict):
            continue
        start = pos_of(edit.get("startLine", 0), edit.get("startChar", 0))
        end = pos_of(edit.get("endLine", 0), edit.get("endChar", 0))
        if end < start:
            start, end = end, start
        spans.append((start, end, str(edit.get("newText") or "")))

    spans.sort(key=lambda span: span[0], reverse=True)
    for index in range(len(spans) - 1):
        # 倒序排列下，前者起点更靠后；若它起点落在后者的区间内即重叠
        if spans[index][0] < spans[index + 1][1]:
            return None

    out = text
    for start, end, new_text in spans:
        out = out[:start] + new_text + out[end:]
    return out


@dataclass
class _PendingApproval:
    """一次等待用户决定的审批。Agent 线程挂在这个 gate 上。"""

    id: str
    request: ApprovalRequest
    gate: threading.Event
    decision: str = "deny"
    # 该审批对应的草稿 token（P1-2）。同一个审批重复请求预览时复用同一个 token ——
    # 每点一次就发一个新 token，等于让「已失效」这件事永远追不上新发的凭证。
    draft_token: str = ""


class Session:
    """一个工作区对应一个会话。线程安全。"""

    def __init__(
        self,
        config: Config,
        *,
        bus: EventBus | None = None,
        registry: ToolRegistry | None = None,
        client: LLMClient | None = None,
        approval_timeout: int = DEFAULT_APPROVAL_TIMEOUT,
        store: SessionStore | None = None,
    ) -> None:
        self.config = config
        self.bus = bus or EventBus()
        self.registry = registry or build_default_registry(
            lsp=_lsp_registration(config),
            # 子 Agent（M3）：默认关 —— 不配置时工具清单逐字节不变。
            # 显式传是因为 host 侧自建 registry，绕过 Agent 的默认注册调用。
            subagent=config.subagent_enabled,
            # 联网检索（M7）：默认关；恒 REVIEW + 结果 wrap_untrusted（tools/web.py）。
            web=config.web_enabled,
            # 远程设备（M10）：默认关 —— 不配置时工具清单逐字节不变。
            # 写/执行类恒 REVIEW，只读类恒 SAFE（remote_grep 除外）。
            remote=config.remote_enabled,
            # Spec 驱动开发（M35-D）：默认关 —— 不配置时工具清单逐字节不变。
            spec=config.spec_enabled,
            # 办公产物（M35-G）：默认关 —— 关着时工具清单逐字节不变。
            artifacts=config.artifact_enabled,
        )
        self.approval_timeout = approval_timeout
        self._client = client  # resume 重建 Agent 时要用同一个客户端
        # 会话持久化（A2）：store 由上层（HostServer）按配置注入。
        # None = 关闭落盘；store 自身的损坏容忍见 store.py。
        self.store = store

        self._lock = threading.RLock()
        self._state: str = P.STATE_IDLE
        self._run_id: str = ""
        self._run_seq: int = 0
        # 本轮的「用户消息 seq」锚点（P3 逐条回退）：提交时按库里的 max_seq 预测，
        # run 结束时用它给本轮检查点打标。0 = 未知（会话未持久化）。
        self._run_user_seq: int = 0
        self._interrupt = threading.Event()
        self._pending: dict[str, _PendingApproval] = {}
        self._thread: threading.Thread | None = None
        self._notices: list[str] = []
        self._answer: str = ""
        self._error: str = ""
        # 行内改写草稿缓存（D8）：token -> 服务端缓存的改写结果。
        # 前端回传 token 而非 new_text —— 否则伪造整段内容即可绕过 hunk 语义。
        self._rewrites: dict[str, dict[str, Any]] = {}
        # 重命名草稿缓存（E5）：token -> 服务端缓存的逐文件编辑结果。
        # 与 `_rewrites` 同一理由：前端回传正文一律不被信任，token 才是唯一凭据。
        self._renames: dict[str, dict[str, Any]] = {}
        # 代码操作草稿缓存（M19）：token -> 服务端缓存的逐文件编辑结果。
        # 与 `_renames` 同构、同生命周期（落盘即失效、切工作区即清空）。
        self._actions: dict[str, dict[str, Any]] = {}
        # 补全附带编辑草稿缓存（M35-E1）：token -> 逐文件编辑结果。
        # 与 `_actions` 同构、同生命周期；只在补全增强开启时才会写入。
        self._completion_edits: dict[str, dict[str, Any]] = {}
        # 终端输出快照（M35-E2）：浏览器持有回滚缓冲、服务端从不常驻正文，
        # 因此由界面把「用户选中的那一段」推上来，这里只保留有限几条短期快照。
        # token -> {"label": str, "text": str}；先进先出，最多 8 条。
        self._term_snapshots: dict[str, dict[str, str]] = {}
        # 审批期草稿缓存（P1-2）：token -> {approvalId, files{rel: 正文}, primary, ...}。
        # **只存内存、只活一次审批**（审批解决即整体丢弃）。它是全项目唯一一个
        # 「内容由模型产生、却尚未落盘」的对外读取面，因此边界必须窄：
        #   · 没有这个 token 就读不到（不可枚举，token 为随机 hex）；
        #   · 审批一结束 token 立即失效（不留「批完还能翻旧稿」的窗口）；
        #   · 正文只在内存里，任何时候都不写盘（写盘只能走结构化补丁）。
        self._drafts: dict[str, dict[str, Any]] = {}
        # 补全去重缓存（D3+）：digest -> (monotonic_ts, payload)。仅内存、不落盘、
        # 不跨会话；命中直接复用，省掉一次模型调用（详见 complete()）。
        self._completions: dict[str, tuple[float, dict[str, Any]]] = {}
        # 本地代码审查缓存（M35-E / R2）：source -> {diffSha, rules, model}。
        # 按 diffSha 失效 —— 文件一变旧意见立即丢弃，绝不拿旧结论套新改动；
        # 只存内存、不落盘，reset 时清空。意见正文不出机（ADR-006）。
        self._review_cache: dict[str, dict[str, Any]] = {}
        # 审查与 Agent 任务互斥；同一时刻也只允许一场审查（见 _review_begin）。
        self._review_run_lock = threading.Lock()
        # 会话标题（A2）取用户原文，而不是带引用块的前置提示 ——
        # 否则每条会话的标题都会变成「[引用上下文] 用户引用了 N 项内容」。
        self._title_hint: str = ""

        # 测试树（K/P2-14）：收集结果只缓存不落盘，最近一次结果同理。
        # 两把锁分工明确 —— `_tests_lock` 护缓存，`_tests_run_lock` 保证
        # 「同一时刻只跑一批」（见 tests_run 的说明）。
        self._tests_lock = threading.Lock()
        self._tests_cache: Any = None
        self._tests_run_lock = threading.Lock()
        self._tests_seq = 0
        self._tests_last: dict[str, Any] | None = None
        self._tests_thread: threading.Thread | None = None

        # 交互式终端（M/P1-7）：只记「本会话开过哪些终端」，会话收尾时按 id 关掉。
        # 终端进程由进程内单例管理（见 terminal/manager.py）；这里不持管理器实例，
        # 避免切工作区时把别的会话的终端一起误关。
        self._term_ids: set[str] = set()

        # 调试器（M17 / ADR-044）：默认关 —— `VIBE_DEBUG=0` 时管理器为 None，
        # 端点 fail-closed、无子进程、无新事件，行为与未实现前**逐字节一致**。
        # 惰性建（首次用到才加载 debug.json），与 watcher / 任务池同生命周期。
        self._debug: Any | None = None

        # 扩展目录（M17 / ADR-045）：默认关 —— `VIBE_EXTENSIONS=0` 时不加载清单、
        # 无端点、无页签；安装 / 启停 / 移除全部复用 MCP 配置通道。
        self._extensions: Any | None = None

        # 本地分发（M35-C）：默认关 —— `VIBE_DISTRIBUTION=0` 时不导入模块、
        # 无端点、无页签、不读写任何包。
        self._distribution: Any | None = None

        # 治理面接入（M3）：桌面端后端与 CLI 走同一装配入口。
        # 用户在环境变量里配置 VIBE_SERVER_URL 并用 CLI 登录过，
        # 桌面端启动时就自动获得策略收紧、网关模型与审计上报 ——
        # 不需要在桌面端再做一套登录 UI（那是 M3 之后的增强）。
        self.governance = None
        # 客户端自动更新（M9）：懒装配、按 options 变化重建（见 _update_service）。
        self._update: UpdateService | None = None
        constraints = None
        if client is None and config.server_url:
            self.governance = wire(config)
            for note in self.governance.notices:
                self._record_notice(note)
                self.bus.publish(P.event(P.RUN_NOTICE, runId="", text=note))
            config = self.governance.config
            client = self.governance.client
            constraints = self.governance.constraints

        self._collaboration_constraints = constraints
        self._collaboration = None
        self._collaboration_lock = threading.RLock()
        self._collaboration_approval_lock = threading.Lock()
        # Spec 驱动开发（M35-D）：惰性构造；关闭时不导入 spec 包。
        self._spec_service = None
        self.agent = Agent(
            config=config,
            registry=self.registry,
            client=client,
            constraints=constraints,
            hooks=_SessionHooks(self),
            approver=self._approve,
            should_stop=self._interrupt.is_set,
        )
        # 跨会话记忆（P2-15）：与 Agent 共用同一个库实例 —— `/api/memories`
        # 与 Agent 每轮注入必须看到同一份数据，各建一个连接迟早会读写不一致。
        # 关掉 VIBE_MEMORY 时 Agent.memory 为 None，会话层同样不碰。
        self.memory: MemoryStore | None = self.agent.memory
        self._started_at = time.time()
        record_session_start(self.agent.audit, config)

        # MCP 客户端（L/P1-6）：在 Agent 建好之后并入 —— 这样 `mcp.server_start`
        # 有审计落点（Agent 的 audit）。未启用时 `_mcp_registration` 返回 None，
        # 一行都不做。某个 server 起不来只影响它自己（见 merge_mcp）。
        mcp_servers = _mcp_registration(config)
        if mcp_servers:
            merge_mcp(
                self.registry, mcp_servers, audit=self.agent.audit, manager=get_mcp_manager()
            )

        # 增量索引 / 文件监听（J）：watch 挂在**会话**上而不是进程上 ——
        # 会话与工作区是一对一的（切工作区会换掉整个 Session），生命周期天然吻合。
        # 参数取自 agent.config 而不是入参 config：治理面可能收紧过配置，
        # 而真正读它的是 Agent 及其工具（semantic_search）。
        self.watcher: IndexWatcher | None = None
        # 远程工作区（M13）：watch 监听的是本机目录，而此刻代码在远端 ——
        # 起一个永远扫不到东西的线程毫无意义，还会让 preview.changed 显得像是好的。
        if self.agent.config.index_watch and not self._is_remote_workspace():
            self.watcher = IndexWatcher(
                self.agent.config.workspace,
                # 用 PathGuard.relative 而不是默认实现：必须与 semantic_search
                # 建索引时的相对路径口径**逐字符一致**，否则增量会找不到旧块。
                self.agent.ctx.paths.relative,
                interval=self.agent.config.index_watch_interval,
                max_files=self.agent.config.semantic_max_files,
                # 检索增强（M3+）同样要传：watcher 与 semantic_search 必须 pin
                # 同一个索引形状的实例，否则增量对检索不可见。
                enhanced=self.agent.config.retrieval_enhanced,
                audit=self.agent.audit,
                # 预览自动刷新（P0）：只广播「变化路径」，不带内容。关掉索引监听
                # （VIBE_INDEX_WATCH=0）时自然没有这个能力，界面如实提示而不假装能用。
                on_change=self._on_files_changed,
            )
            self.watcher.start()

        # 后台 / 并行 Agent（M9-D）：默认关 —— `VIBE_ASYNC_AGENT=0` 时任务池为
        # None，`/api/tasks` 端点不暴露、行为与未实现前**逐字节一致**。启用后
        # 用户本人可经界面发起后台任务（只读工具面、审计链共用），结果异步回传。
        # 任务池挂在会话上（与 watcher 同生命周期）—— 切工作区换掉整个 Session
        # 时，旧任务池随 close() 一起收掉。
        self.tasks: AgentTaskPool | None = None
        if self.agent.config.async_agent_enabled:
            from ..async_agent import AgentTaskPool

            self.tasks = AgentTaskPool(
                parent=self.agent,
                max_workers=self.agent.config.async_agent_max,
                timeout=self.agent.config.async_agent_timeout,
                on_state=self._on_task_state,
            )

        # 定时任务调度（M10）：默认关 —— `VIBE_SCHEDULER=0` 时调度器为 None，
        # `/api/schedules` 端点不暴露、无线程、无库文件，行为与未实现前
        # **逐字节一致**。**依赖 M9-D 池**：池未启用时不建调度器并明说原因
        #（fail-closed，不静默降级）。调度器挂在会话上（与 watcher / 任务池同
        # 生命周期）—— 切工作区换掉整个 Session 时，旧调度器随 close() 一起收掉。
        self.scheduler: Scheduler | None = None
        if self.agent.config.scheduler_enabled:
            if self.tasks is None:
                self._notices.append(
                    "定时任务未启动：需要先开启 VIBE_ASYNC_AGENT=1"
                    "（定时任务只投只读后台任务）。"
                )
            else:
                from ..scheduler import JobStore, Scheduler

                self.scheduler = Scheduler(
                    pool=self.tasks,
                    # 落 <workspace>/.vibe/scheduler.db（宿主资产，同 checkpoints）
                    store=JobStore(self.agent.config.scheduler_db_path),
                    audit=self.agent.audit,
                    tick=self.agent.config.scheduler_tick,
                    max_per_tick=self.agent.config.scheduler_max_per_tick,
                    max_jobs=self.agent.config.scheduler_max_jobs,
                    catch_up=self.agent.config.scheduler_catch_up,
                    on_state=self._on_job_state,
                )
                # start() 内做「装载定义 + 重启补跑」，再起常驻线程。
                self.scheduler.start()

        # 治理面任务下发（D2）：默认关 —— `VIBE_TASK_DISPATCH=0` 时无线程、
        # 无请求，行为与未实现前**逐字节一致**。开启后轮询治理面领取任务，
        # 只投只读后台任务池（不新增 shell / 写盘通道）。未接入治理面或池
        # 未启用时不启动并明说原因（fail-closed，不静默降级）。
        self.dispatcher: Any | None = None
        if self.agent.config.task_dispatch_enabled:
            governance_client = getattr(self.governance, "client", None)
            if self.tasks is None:
                self._notices.append(
                    "任务下发未启动：需要先开启 VIBE_ASYNC_AGENT=1"
                    "（下发任务只投只读后台任务池）。"
                )
            elif governance_client is None:
                self._notices.append(
                    "任务下发未启动：本机尚未接入治理面"
                    "（配置 VIBE_SERVER_URL 并完成登录）。"
                )
            else:
                from ..dispatch import TaskDispatcher

                self.dispatcher = TaskDispatcher(
                    client=governance_client,
                    pool=self.tasks,
                    interval=self.agent.config.task_dispatch_interval,
                )
                self.dispatcher.start()

        # 远程设备工作面（M11）：默认关 —— `VIBE_REMOTE=0` 时不暴露任何远程
        # 端点、界面不渲染「远程」面板，行为与未实现前**逐字节一致**。状态层
        # **惰性建**（首次用到才分配），与 watcher / 任务池同生命周期 —— 切工作区
        # 换掉整个 Session 时，活动连接的传输随 close() 一起收掉。
        self._remote: RemoteSessions | None = None

        # 远端预览的转发通道（P3）：与 `_remote` 同生命周期、同样惰性建。
        # 单独一层而不是塞进 RemoteSessions —— 前端连接状态（在哪个目录浏览）
        # 与「开了几条转发」是两件事：断开连接不该顺手掐掉预览，反之亦然。
        self._tunnels: TunnelManager | None = None
        # 转发状态机上一次的取值。只用于「跃迁才落审计」——
        # 每次状态回调都记一条会把审计刷成噪声，反而看不出什么时候真断过。
        self._tunnel_states: dict[str, str] = {}

        # 远程工作区（M13 / ADR-042）：这是在这次不对一成不变的本机模式下才做的事 ——
        # `remote_workspace` 非空即表示「本次会话的工作区在一台远端机器上」，
        # 于是进来就把那条连接打开：一次只活动一条连接（M11/M12 纪律）下，
        # 「进得了这个工作区」与「那条连接可用」本来就是同一件事。
        #
        # 失败**刻意不致命**（`Config.remote_workspace` 的连通性在
        # `switch_workspace(remote=…)` 里已经验证过一次；这里再失败多半是
        # ControlMaster 过期之类的偶发）—— 让界面能显示「远端连不上：<原因>」
        # 比让整个会话起不来有用得多。
        self._remote_error: str = ""
        if self.agent.config.remote_enabled and str(
            getattr(self.agent.config, "remote_workspace", "") or ""
        ):
            self._open_remote_workspace()

        # 多智能体讨论（M14-C）：一场讨论跑在独立守护线程里，同一时刻只允许一场
        # （并发会同时写同一个 AuditLog，链交错即判篡改；也会同时打同一个模型端点）。
        # 这里只持锁与线程句柄；讨论自身的状态全部在 `<workspace>/.vibe/discussions/`。
        self._discussion_lock = threading.Lock()
        self._discussion_thread: threading.Thread | None = None
        self._discussion_stop: threading.Event | None = None
        self._discussion_active_id: str = ""
        self._discussion_engine: Any | None = None

    def _open_remote_workspace(self) -> None:
        """打开远程工作区指向的那条连接，并把浏览位置落到子目录上。

        任何异常都收敛进 `_remote_error` —— Session 构造期的一次网络抖动不该
        演变成「界面打不开」。真正的冰冻点是此刻的状态既不谎称可用、
        也不假装无事：`remote_error()` 会把原因带出去。
        """
        try:
            connection, sub = parse_ns_root(self.agent.config.remote_workspace)
            if not connection:
                return
            sessions = self.remote_sessions()
            sessions.open(connection)
            if sub:
                sessions.chdir(sub)
        except Exception as exc:  # noqa: BLE001 — 见上：这里失败是**预期内的一种状态**
            self._remote_error = str(exc)

    def _is_remote_workspace(self) -> bool:
        """是不是远程工作区会话（ADR-042）。本机模式恒 False。

        这个判定要在 **Agent 建好之后**才能用 —— 这里读的是 `agent.config`：
        治理面可能收紧过配置，真正生效的是那一份。

        真源在 `remote/degrade.py`（只依赖 Config，供提示词与端点共用）。
        """
        return is_remote_workspace(self.agent.config)

    def remote_error(self) -> str:
        """远程工作区连接失败的原因（空串 = 正常）。给端点与界面显示用的。"""
        return self._remote_error

    def _on_task_state(self, payload: dict[str, Any]) -> None:
        """后台任务状态变化 → 广播 `task.state` 事件给界面（M9-D）。"""
        # 定时任务投出后，这里的终态要回填给对应 job，否则界面永远停在
        # 「已触发」——用户看不出这次到底成功还是失败。非定时任务的
        # taskId 匹配不到任何 job，record_result 直接返回 False。
        scheduler = self.scheduler
        if scheduler is not None:
            scheduler.record_result(
                str(payload.get("taskId") or ""), str(payload.get("state") or "")
            )
        self.bus.publish(P.event(P.TASK_STATE, **payload))
        # M35-F：终态顺带发一条连接器通知。失败完全吞掉，绝不影响任务本身。
        state = str(payload.get("state") or "")
        if state in ("succeeded", "failed"):
            try:
                self.connector_notify(
                    "task.done" if state == "succeeded" else "task.failed",
                    "后台任务完成" if state == "succeeded" else "后台任务失败",
                    fields={
                        "status": state,
                        "taskId": str(payload.get("taskId") or ""),
                    },
                )
            except Exception:  # noqa: BLE001 —— 通知不参与主流程
                pass

    def _on_job_state(self, payload: dict[str, Any]) -> None:
        """定时任务状态变化 → 广播 `schedule.state` 事件给界面（M10）。"""
        self.bus.publish(P.event(P.SCHEDULE_STATE, **payload))

    def _on_files_changed(self, paths: list[str]) -> None:
        """文件增删改 → 广播 `preview.changed` 事件（P0）。

        唯一用途是让已打开的预览标签决定要不要重载 —— 改动可能来自 Agent，
        也可能来自用户在编辑器里手存，所以它不属于 `run.*`。

        刻意**只带相对路径**：内容留在本机（ADR-006），这条事件也不进审计链
        （落链的只有计数类事件）。截断策略：一次 poll 可能扫出成百上千条变化
        （切分支、批量生成），路径最多带 200 条并置 `truncated`，界面改为刷新
        全部预览标签 —— 这比让「恰好排在 201 位之后」的那个文件静默不刷新诚实。
        """
        if not paths:
            return
        ordered = sorted(dict.fromkeys(str(p) for p in paths))
        limit = 200
        self.bus.publish(
            P.event(
                P.PREVIEW_CHANGED,
                paths=ordered[:limit],
                count=len(ordered),
                truncated=len(ordered) > limit,
            )
        )

    def close(self) -> None:
        """释放会话持有的进程资源（索引 watch 线程 + 交互式终端）。

        切换工作区时由 HostServer 调用：旧 Session 可以丢弃，但它的后台线程
        与子进程不能跟着「丢」在进程里 —— 那会留下一串持续运行、无人使用的
        终端进程（见 terminal/manager 的 atexit 兜底）。
        """
        if self._collaboration is not None:
            self._collaboration.close()
        watcher, self.watcher = self.watcher, None
        if watcher is not None:
            watcher.stop()
        # 定时任务调度（M10）：先停调度线程，再关掉它投递的任务池
        # （否则调度线程可能在池已关后再 submit）。
        scheduler, self.scheduler = self.scheduler, None
        if scheduler is not None:
            scheduler.stop()
        # 任务下发（D2）：先停轮询线程，再关任务池 —— 反过来的话，轮询线程
        # 可能在池已关之后还 submit，落成一条永远失败的回报。
        dispatcher, self.dispatcher = self.dispatcher, None
        if dispatcher is not None:
            dispatcher.stop()
        # 多智能体讨论（M14-C）：给正在跑的讨论发停止信号，让它在回合边界
        # 收尾成 stopped 并落盘 —— 守护线程不 join，但不会有人在关掉的会话上
        # 再写事件（引擎的 on_event 只走 bus，bus 生命周期由 HostServer 管）。
        stop_event, self._discussion_stop = self._discussion_stop, None
        if stop_event is not None:
            stop_event.set()
        # 后台任务池（M9-D）：会话收尾时一起关掉（wait=False，进程内任务随会话结束）。
        tasks, self.tasks = self.tasks, None
        if tasks is not None:
            tasks.shutdown()
        # 记忆库（P2-15）：切工作区会换掉整个 Session，旧库连接必须关掉 ——
        # Windows 下未关闭的 sqlite 会锁住库文件（新会话连同一个用户级库时踩到）。
        if self.memory is not None:
            self.memory.close()
        # 远程设备工作面（M11）：关掉活动连接的传输（含复用中的 ControlMaster），
        # 不留悬挂的 ssh 子进程。`close()` 里由 RemoteSessions 精确关**这一条**。
        remote, self._remote = self._remote, None
        if remote is not None:
            remote.close()
        # 远端预览转发（P3）：会话收尾必须收干净 —— 它们是**本机监听口**，
        # 留着比留着 ssh 子进程更糟（下次启动会撞「端口被占」）。
        tunnels, self._tunnels = self._tunnels, None
        if tunnels is not None:
            tunnels.close_all()
        # 调试会话（M17 / ADR-044）：会话收尾必须先停调试 —— 适配器与被调试
        # 程序是两棵真实进程树，不能跟着「丢」在进程里（同终端的收尾纪律）。
        debug, self._debug = self._debug, None
        if debug is not None:
            try:
                debug.stop("exit")
            except Exception:  # noqa: BLE001 — 收尾失败不能拖住工作区切换
                pass
        term_ids, self._term_ids = set(self._term_ids), set()
        if term_ids:
            manager = get_terminal_manager()
            for term_id in term_ids:
                try:
                    manager.close(term_id)
                except TerminalError:
                    pass

    def index_status(self) -> dict[str, Any]:
        """`GET /api/index/status` 的载荷：索引健康度（只读，绝不建索引）。"""
        watcher = self.watcher
        if watcher is not None:
            return watcher.status()
        config = self.agent.config
        index = peek_index(
            config.workspace,
            config.semantic_max_files,
            WINDOW_LINES,
            OVERLAP_LINES,
            config.retrieval_enhanced,
        )
        return {
            "watching": False,
            "interval": int(config.index_watch_interval),
            # watch 关时索引只在第一次 semantic_search 之后才存在，没有就如实回 0。
            "files": len(index.files) if index is not None else 0,
            "chunks": len(index.chunks) if index is not None else 0,
            "edges": index.graph.edge_count() if index is not None else 0,
            "lastUpdate": 0,
            "pending": 0,
        }

    # ------------------------------------------------------------------ 后台任务（M9-D）
    def task_submit(self, prompt: str) -> dict[str, Any]:
        """`POST /api/tasks`：用户本人发起一个后台任务，返回 task_id。"""
        if self.tasks is None:
            raise AgentError("后台任务未启用（VIBE_ASYNC_AGENT=0）")
        try:
            task_id = self.tasks.submit(prompt)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        return {"ok": True, "taskId": task_id}

    def task_list(self) -> list[dict[str, Any]]:
        """`GET /api/tasks`：后台任务列表（只回摘要，不含正文）。"""
        return self.tasks.list_tasks() if self.tasks is not None else []

    def task_status(self, task_id: str) -> dict[str, Any] | None:
        """`GET /api/tasks/{id}`：单个任务状态 / 结果（完成后含正文）。"""
        if self.tasks is None:
            return None
        return self.tasks.result(task_id)

    def task_cancel(self, task_id: str) -> bool:
        """`POST /api/tasks/{id}/cancel`：请求取消。"""
        if self.tasks is None:
            return False
        return self.tasks.cancel(task_id)

    def task_board(self) -> dict[str, Any]:
        """`GET /api/tasks/board`：后台任务的**只读**聚合视图（M35-E5）。

        只做投影，不新增任何执行通道：排队位次由提交顺序派生，依赖与产物
        只读自协作计划与既有变更集；任务正文（prompt）**不出现**在任何字段里
        （ADR-006），因此重试按钮在界面上恒不显示，改为提示原因。
        """
        cfg = self.agent.config
        if not cfg.task_board_enabled:
            raise ValueError("任务看板未启用（VIBE_TASK_BOARD=0）")

        tasks = [dict(item) for item in self.task_list()]
        counts = {
            "pending": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
        }
        queued = 0
        for item in tasks:
            state = str(item.get("state") or "")
            counts[state] = counts.get(state, 0) + 1
            if state == "pending":
                queued += 1
                item["queuePosition"] = queued
            else:
                item["queuePosition"] = 0
            # 重试视图：只标记「值得重试」，但不提供正文 —— 正文不外露，
            # 所以界面不出现「用原 prompt 重试」按钮（不新增执行通道）。
            item["retryable"] = state in ("failed", "cancelled")
            item["promptAvailable"] = False

        dependencies: dict[str, Any] = {
            "available": False,
            "reason": "协作计划未启用或不存在",
            "projects": [],
        }
        outputs: list[dict[str, Any]] = []
        if cfg.collaboration_enabled:
            try:
                service = self.collaboration_service()
                projects: list[dict[str, Any]] = []
                for summary in service.summaries(limit=10):
                    try:
                        project = service.get(str(summary.get("id") or ""))
                    except Exception:  # noqa: BLE001 —— 单条坏记录不拖垮看板
                        continue
                    steps = [
                        {
                            "id": str(task.get("id") or ""),
                            "role": str(task.get("role") or ""),
                            "state": str(task.get("state") or "pending"),
                            "dependsOn": [
                                str(dep) for dep in (task.get("dependsOn") or [])
                            ],
                            "attempt": int(task.get("attempt") or 0),
                            "maxAttempts": int(task.get("maxAttempts") or 1),
                        }
                        for task in (project.get("tasks") or [])
                        if isinstance(task, dict)
                    ]
                    projects.append(
                        {
                            "id": str(project.get("id") or ""),
                            "state": str(project.get("state") or ""),
                            "steps": steps,
                        }
                    )
                dependencies = {"available": True, "reason": "", "projects": projects}
                # 已应用协作记录的产物清单（只读文件名，不回正文）。
                # 记录里的 `files` 是对象列表（name/path/status/...），不是字符串集合。
                for record_path in sorted(
                    (service.root / "applied").glob("*.json")
                )[:50]:
                    try:
                        record = json.loads(record_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    entries = record.get("files") or []
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        rel = entry.get("name") if isinstance(entry, dict) else entry
                        if isinstance(rel, str) and rel:
                            outputs.append({"path": rel, "source": "collaboration"})
            except Exception as exc:  # noqa: BLE001 —— 看板是只读投影，坏数据降级
                dependencies = {
                    "available": False,
                    "reason": f"{type(exc).__name__}: {exc}",
                    "projects": [],
                }

        for change in self.agent.ctx.changes_by_file():
            outputs.append(
                {
                    "path": change["path"],
                    "added": change["added"],
                    "removed": change["removed"],
                    "source": "session",
                }
            )

        # 产物按路径去重：协作交付与本会话变更可能指向同一文件。会话条目在后，
        # 覆盖同路径的协作条目（保留 diff 统计），位置不变。
        merged: dict[str, dict[str, Any]] = {}
        for item in outputs:
            merged[str(item["path"])] = item
        outputs = list(merged.values())

        return {
            "enabled": self.tasks is not None,
            "reason": "" if self.tasks is not None else "后台任务未启用（VIBE_ASYNC_AGENT=0）",
            "tasks": tasks,
            "counts": counts,
            "dependencies": dependencies,
            "outputs": outputs,
        }

    # ------------------------------------------------------------------ 定时任务（M10）
    def _require_scheduler(self) -> Scheduler:
        """取调度器；未启用一律报错（host 层转 400，fail-closed）。"""
        if self.scheduler is None:
            raise AgentError(
                "定时任务未启用（VIBE_SCHEDULER=0，或未开启 VIBE_ASYNC_AGENT=1）"
            )
        return self.scheduler

    def job_create(
        self, name: str, schedule: str, prompt: str, *, enabled: bool = True
    ) -> dict[str, Any]:
        """`POST /api/schedules`：用户本人新建一个定时任务。"""
        from ..scheduler import ScheduleError

        scheduler = self._require_scheduler()
        try:
            job = scheduler.add_job(name, schedule, prompt, enabled=enabled)
        except (ScheduleError, ValueError) as exc:
            raise AgentError(str(exc)) from exc
        return {"ok": True, "jobId": job.job_id}

    def job_list(self) -> list[dict[str, Any]]:
        """`GET /api/schedules`：任务列表（只回元数据，不含 prompt 正文）。"""
        return self.scheduler.list_jobs() if self.scheduler is not None else []

    def job_update(
        self,
        job_id: str,
        *,
        name: str | None = None,
        schedule: str | None = None,
        prompt: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        """`POST /api/schedules/{id}`：整体更新。不存在返回 None。"""
        from ..scheduler import ScheduleError

        scheduler = self._require_scheduler()
        try:
            job = scheduler.update_job(
                job_id, name=name, schedule=schedule, prompt=prompt, enabled=enabled
            )
        except (ScheduleError, ValueError) as exc:
            raise AgentError(str(exc)) from exc
        return job.describe() if job is not None else None

    def job_toggle(self, job_id: str, enabled: bool) -> dict[str, Any] | None:
        """启用 / 停用一个任务。不存在返回 None。"""
        scheduler = self._require_scheduler()
        job = scheduler.set_enabled(job_id, enabled)
        return job.describe() if job is not None else None

    def job_delete(self, job_id: str) -> bool:
        """`POST /api/schedules/{id}/delete`：删除。"""
        return self._require_scheduler().remove_job(job_id)

    def job_run_now(self, job_id: str) -> str | None:
        """`POST /api/schedules/{id}/run`：立即投一次后台任务。"""
        return self._require_scheduler().run_now(job_id)

    def schedule_status(self) -> dict[str, Any] | None:
        """调度器状态（只读）：未启用返回 None。"""
        return self.scheduler.status() if self.scheduler is not None else None

    # ------------------------------------------------------------------ 智能体档案（M14-A）
    # 档案是**用户本人**维护的配置（ADR-011 同口径），不是 Agent 可写的状态：
    # 这里只提供宿主侧读写，讨论引擎（B1）再按档案派生只读子 Agent。
    # 门控 fail-closed：`VIBE_MULTI_AGENT=0` 时一律报错（host 转 400），
    # 不返回空列表 —— 「静默回空」会让用户以为档案丢了。
    def _require_multi_agent(self) -> None:
        if not self.agent.config.multi_agent_enabled:
            raise AgentError("多智能体讨论未启用（可在设置面板开启，或设 VIBE_MULTI_AGENT=1）")

    def _agent_store(self) -> "AgentStore":
        from ..agents.store import AgentStore, store_path_for

        return AgentStore.load(store_path_for(self.agent.config))

    def _collaboration_profiles(self) -> dict[str, dict[str, str]]:
        """协作可用的档案快照（M32-A）：只读、失败回空。

        刻意不播种默认档案：协作不是档案管理入口，不能因为跑一场任务就
        往用户工作区写 `agents.json`。
        """
        try:
            store = self._agent_store()
        except Exception:   # noqa: BLE001 — 档案坏了也不能阻断协作
            return {}
        return {
            profile.id: {"name": profile.name, "role": profile.role,
                         "systemPrompt": profile.system_prompt}
            for profile in store.list() if profile.enabled
        }

    def agent_profiles(self) -> dict[str, Any]:
        """`GET /api/agents`：档案列表 + 当前可用的只读工具名。"""
        from ..agents.profile import readonly_tool_names

        self._require_multi_agent()
        store = self._agent_store()
        # 不再播种内置三角色（M35-A）：角色由议题自动识别，或由用户手动创建；
        # 已存在的档案不删除、不改写。
        return {
            "enabled": True,
            "agents": [profile.to_dict() for profile in store.list()],
            "tools": readonly_tool_names(),
        }

    def agent_save(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /api/agents`：新增或更新一条档案（落盘前校验，坏档案不落盘）。"""
        from ..agents.profile import (
            AgentBackend,
            AgentProfile,
            AgentProfileError,
            readonly_tool_names,
            validate_profile,
        )

        self._require_multi_agent()
        store = self._agent_store()
        raw_id = str(payload.get("id") or "").strip()
        existing = store.get(raw_id) if raw_id else None
        if raw_id and existing is None:
            raise AgentError(f"智能体档案不存在：{raw_id}")
        if raw_id:
            agent_id = raw_id
        else:
            agent_id = uuid.uuid4().hex[:12]
            while store.get(agent_id) is not None:
                agent_id = uuid.uuid4().hex[:12]

        # 更新时省略字段 = 保留原值（尤其 tools：省略绝不能等于「恢复全部」，
        # 否则一次改名就会把裁剪过的工具面静默放大）。
        if "tools" in payload:
            tools_raw = payload.get("tools")
            if not isinstance(tools_raw, list):
                raise AgentError("tools 需为数组")
            tools = tuple(str(item) for item in tools_raw)
        elif existing is not None:
            tools = existing.tools
        else:
            tools = tuple(readonly_tool_names())

        enabled = payload.get("enabled", existing.enabled if existing else True)
        if not isinstance(enabled, bool):
            raise AgentError("enabled 需为布尔值")

        role = payload.get("role", existing.role if existing else "")
        prompt = payload.get(
            "systemPrompt",
            payload.get(
                "system_prompt",
                existing.system_prompt if existing else "",
            ),
        )
        name = payload.get("name", existing.name if existing else "")

        # M34-A：省略 backend = 保留原值；旧界面不带这个字段，
        # 不能因为一次改名就把「外部发言后端」静默改回 builtin。
        if "backend" in payload:
            backend_raw = payload.get("backend")
            if backend_raw is None:
                backend = None
            else:
                try:
                    backend = AgentBackend.from_dict(backend_raw)
                except AgentProfileError as exc:
                    raise AgentError(str(exc)) from exc
        else:
            backend = existing.backend if existing else None

        profile = AgentProfile(
            id=agent_id,
            name=str(name or "").strip(),
            role=str(role or "").strip(),
            system_prompt=str(prompt or ""),
            tools=tools,
            enabled=enabled,
            backend=backend,
        )
        try:
            validate_profile(
                profile,
                existing=store.agents,
                readonly_tools=readonly_tool_names(),
            )
        except AgentProfileError as exc:
            raise AgentError(str(exc)) from exc

        store.upsert(profile)
        try:
            store.save()
        except AgentProfileError as exc:
            raise AgentError(str(exc)) from exc
        return {"ok": True, "agent": profile.to_dict()}

    def agent_delete(self, agent_id: str) -> bool:
        """`POST /api/agents/delete`：删除一条档案。不存在明确报错。"""
        self._require_multi_agent()
        store = self._agent_store()
        if not store.remove(agent_id):
            raise AgentError(f"智能体档案不存在：{agent_id}")
        store.save()
        return True

    # -------------------------------------------------- 外部发言后端连接（M34-B）
    def _agent_cli_allowed(self) -> tuple[str, ...]:
        """用户级命令白名单。设置写坏时回落到默认，不阻断讨论。"""
        from ..agents.backends import ALLOWED_COMMANDS, BackendError, parse_allowed_commands

        raw = getattr(self.config, "agent_cli_allowed", "")
        try:
            return parse_allowed_commands(raw)
        except BackendError:
            return tuple(sorted(ALLOWED_COMMANDS))

    def agent_backends(self) -> dict[str, Any]:
        """`GET /api/agent-backends`：连接清单 + 白名单。

        两条刻意与讨论执行不同的口径：

        1. **坏 JSON 不抛 400**，而是回 `error` + 空列表 —— 界面需要一个
           能看到原因并整份重写的机会；运行时仍然 fail-closed。
        2. **未授权的条目也返回**（`allowed: false`），否则用户没法在界面上
           修正它；保存时会被白名单挡住并给出明确提示。
        """
        from ..agents.backends import (
            BackendError,
            command_allowed,
            connections_path,
            load_connections,
        )

        self._require_multi_agent()
        allowed = self._agent_cli_allowed()
        payload: dict[str, Any] = {
            "enabled": True,
            "path": str(connections_path(self.config.workspace)),
            "allowedCommands": list(allowed),
            "backends": [],
            "error": "",
        }
        try:
            connections = load_connections(
                self.config.workspace, allowed_commands=None
            )
        except BackendError as exc:
            payload["error"] = str(exc)
            return payload
        for connection in connections.values():
            item = connection.to_dict()
            item["allowed"] = command_allowed(connection.command, allowed)
            payload["backends"].append(item)
        return payload

    def agent_backends_save(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /api/agent-backends`：整份重写连接清单（先全量校验再原子替换）。"""
        from ..agents.backends import BackendError, save_connections

        self._require_multi_agent()
        entries = payload.get("backends")
        if not isinstance(entries, list):
            raise AgentError("backends 需为数组")
        allowed = self._agent_cli_allowed()
        try:
            saved = save_connections(
                self.config.workspace, entries, allowed_commands=allowed
            )
        except BackendError as exc:
            raise AgentError(str(exc)) from exc
        self.agent.audit.record(
            "multiagent.backend.save",
            connections=sorted(saved),
            count=len(saved),
        )
        return {"ok": True, **self.agent_backends()}

    def agent_backend_test(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /api/agent-backends/test`：只读自检（版本 / 登录状态）。

        只跑 `--version` 与 `codex login status`，不发真实发言，不消耗额度。
        """
        from ..agents.backends import BackendError, load_connections, probe_connection

        self._require_multi_agent()
        backend_id = str(payload.get("id") or "").strip()
        if not backend_id:
            raise AgentError("缺少连接 id")
        try:
            connections = load_connections(
                self.config.workspace, allowed_commands=self._agent_cli_allowed()
            )
        except BackendError as exc:
            raise AgentError(str(exc)) from exc
        connection = connections.get(backend_id)
        if connection is None:
            raise AgentError(f"未找到外部后端连接：{backend_id}")
        result = probe_connection(connection, workspace=self.config.workspace)
        return {"ok": bool(result.get("ok")), "probe": result}

    # ------------------------------------------------------------------ 多智能体讨论（M14-C）
    def _discussion_store(self) -> "DiscussionStore":
        from ..agents.discussion import DiscussionStore

        return DiscussionStore(self.agent.config.workspace)

    def _discussion_new_engine(self, stop: threading.Event) -> "DiscussionEngine":
        from ..agents.discussion import DiscussionEngine

        return DiscussionEngine(
            self.agent.config,
            self._agent_store().list(),
            self.agent.client,
            audit=self.agent.audit,
            should_stop=stop.is_set,
            on_event=self._on_discussion_event,
            store=self._discussion_store(),
        )

    def _reject_if_discussion_running(self) -> None:
        """同一时刻只允许一场讨论：并发会交错写同一条审计链、并把模型端点打满。"""
        if self._discussion_thread is not None and self._discussion_thread.is_alive():
            raise BusyError("已有一场讨论正在进行，请先停止或等待它结束")

    def discussion_list(self) -> dict[str, Any]:
        """`GET /api/discussions`：最近讨论摘要（不含正文）。"""
        self._require_multi_agent()
        return {
            "enabled": True,
            "activeId": self._discussion_active_id,
            "discussions": self._discussion_store().summaries(),
        }

    def discussion_plan(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /api/discussions/plan`：按议题识别临时角色（不落盘）。

        只做一次模型调用（失败时规划器自动走规则兜底），不写档案、不建讨论记录。
        """
        from ..agents.planner import plan_roles

        self._require_multi_agent()
        topic = str(payload.get("topic") or "").strip()
        if not topic:
            raise AgentError("议题不能为空")
        try:
            plan = plan_roles(topic, self.agent.client)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        return {
            "ok": True,
            "plan": {
                "rationale": plan.rationale,
                "source": plan.source,
                "participants": [
                    {"id": f"auto-{index}", **role.to_dict()}
                    for index, role in enumerate(plan.participants, start=1)
                ],
                "moderator": {"id": "auto-host", **plan.moderator.to_dict()},
            },
        }

    @staticmethod
    def _valid_auto_id(agent_id: str) -> bool:
        """临时角色 id 只允许 `auto-` 前缀（避免与用户档案冲突）。"""
        if not agent_id.startswith("auto-") or len(agent_id) > 40:
            return False
        tail = agent_id[5:]
        return bool(tail) and all(ch.isalnum() or ch in "-_" for ch in tail)

    def _auto_profile(self, raw: Any, tools: tuple[str, ...]) -> "AgentProfile":
        """把 plan 里的一项角色规整成临时档案；非法直接 400。"""
        from ..agents.profile import (
            MAX_NAME_CHARS,
            MAX_PROMPT_BYTES,
            MAX_ROLE_CHARS,
            AgentProfile,
        )

        if not isinstance(raw, Mapping):
            raise AgentError("plan 里的角色需为对象")
        agent_id = str(raw.get("id") or "").strip()
        if not self._valid_auto_id(agent_id):
            raise AgentError("plan 里的角色 id 需形如 auto-1")
        name = str(raw.get("name") or "").strip()
        if not name:
            raise AgentError("plan 里的角色名称不能为空")
        if len(name) > MAX_NAME_CHARS:
            raise AgentError(f"plan 里的角色名称最多 {MAX_NAME_CHARS} 个字符")
        prompt = str(raw.get("systemPrompt") or raw.get("system_prompt") or "")
        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise AgentError(
                f"plan 里的角色提示词最多 {MAX_PROMPT_BYTES // 1024} KB"
            )
        role = str(raw.get("role") or "").strip()
        return AgentProfile(
            id=agent_id,
            name=name,
            role=role[:MAX_ROLE_CHARS],
            system_prompt=prompt,
            tools=tools,
            enabled=True,
        )

    def _plan_to_profiles(
        self, raw: Any
    ) -> tuple[list[str], str, list["AgentProfile"]]:
        """校验请求里携带的 plan，返回（参与者 id、主持人 id、临时档案）。"""
        from ..agents.profile import readonly_tool_names

        if not isinstance(raw, Mapping):
            raise AgentError("plan 需为对象")
        raw_participants = raw.get("participants")
        if not isinstance(raw_participants, (list, tuple)):
            raise AgentError("plan.participants 需为数组")
        if not 2 <= len(raw_participants) <= 4:
            raise AgentError("plan.participants 需为 2–4 人")

        tools = tuple(readonly_tool_names())
        profiles: list[AgentProfile] = []
        ids: list[str] = []
        names: set[str] = set()
        for item in raw_participants:
            profile = self._auto_profile(item, tools)
            if profile.id in ids:
                raise AgentError(f"plan 里的角色 id 重复：{profile.id}")
            if profile.name in names:
                raise AgentError(f"plan 里的角色名称重复：{profile.name}")
            ids.append(profile.id)
            names.add(profile.name)
            profiles.append(profile)

        moderator = self._auto_profile(raw.get("moderator"), tools)
        if moderator.id in ids:
            # 主持人就是某位参与者：直接复用，不额外登记。
            moderator_id = moderator.id
        else:
            if moderator.name in names:
                raise AgentError(f"plan 里的角色名称重复：{moderator.name}")
            profiles.append(moderator)
            moderator_id = moderator.id
        return ids, moderator_id, profiles

    def discussion_start(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """`POST /api/discussions`：开一场讨论（后台线程跑，立即返回 id）。

        参数在**起线程之前**同步校验：坏参数必须当场 400，而不是先回 200
        再在事件流里冒一个 `discussion.failed` —— 后者用户既看不懂也无从修正。
        """
        from ..agents.discussion import DiscussionError

        self._require_multi_agent()
        request_id = str(
            payload.get("requestId") or payload.get("request_id") or ""
        ).strip()
        if not request_id:
            raise AgentError("缺少 requestId（同一 requestId 重放不会新开一场）")
        store = self._discussion_store()
        cached = store.find_by_request(request_id)
        if cached is not None:
            return {
                "ok": True,
                "discussionId": cached.id,
                "state": cached.state,
                "reused": True,
            }
        topic = str(payload.get("topic") or "").strip()
        raw_plan = payload.get("plan")
        if raw_plan is not None:
            # 自动识别模式：参与者 / 主持人以 plan 为准，忽略请求里的同名字段。
            participants, moderator, extra_profiles = self._plan_to_profiles(raw_plan)
        else:
            raw = payload.get("participants")
            if not isinstance(raw, (list, tuple)):
                raise AgentError("participants 需为数组")
            participants = [str(item).strip() for item in raw if str(item).strip()]
            moderator = str(payload.get("moderator") or "").strip()
            extra_profiles = []
        try:
            max_rounds = int(payload.get("maxRounds", payload.get("max_rounds", 3)))
        except (TypeError, ValueError) as exc:
            raise AgentError("maxRounds 需为整数") from exc
        speaker_policy = str(
            payload.get("speakerPolicy")
            or payload.get("speaker_policy")
            or "round_robin"
        )
        raw_attachments = payload.get("attachments") or []
        if not isinstance(raw_attachments, (list, tuple)):
            raise AgentError("attachments 需为工作区相对路径数组")
        attachments = [
            str(item).strip() for item in raw_attachments if str(item).strip()
        ]
        discussion_id = uuid.uuid4().hex[:12]
        with self._discussion_lock:
            self._reject_if_discussion_running()
            stop = threading.Event()
            engine = self._discussion_new_engine(stop)
            try:
                engine.validate(
                    topic=topic,
                    participants=participants,
                    moderator=moderator,
                    max_rounds=max_rounds,
                    speaker_policy=speaker_policy,
                    extra_profiles=extra_profiles,
                )
            except DiscussionError as exc:
                raise AgentError(str(exc)) from exc
            self._discussion_stop = stop
            self._discussion_engine = engine
            self._discussion_active_id = discussion_id
            thread = threading.Thread(
                target=self._discussion_worker,
                args=(engine, "start", discussion_id),
                kwargs={
                    "topic": topic,
                    "participants": participants,
                    "moderator": moderator,
                    "max_rounds": max_rounds,
                    "speaker_policy": speaker_policy,
                    "request_id": request_id,
                    "attachments": attachments,
                    "extra_profiles": extra_profiles,
                },
                name=f"vibe-discussion-{discussion_id}",
                daemon=True,
            )
            self._discussion_thread = thread
            # 在锁内启动：否则「已赋值但尚未 start」的空隙会被第二个请求
            # 误判为没有讨论在跑（is_alive() 仍为 False），从而并发起两场。
            thread.start()
        return {"ok": True, "discussionId": discussion_id, "state": "running"}

    def discussion_detail(self, discussion_id: str, after: str = "") -> dict[str, Any]:
        """`GET /api/discussions/{id}?after=<seq>`：全量或增量（刷新续播）。"""
        from ..agents.discussion import DiscussionError

        self._require_multi_agent()
        try:
            discussion = self._discussion_store().load(discussion_id)
        except DiscussionError as exc:
            raise AgentError(str(exc)) from exc
        data = discussion.to_dict()
        data["active"] = self._discussion_active_id == discussion_id
        try:
            cursor = int(after) if str(after or "").strip() else 0
        except (TypeError, ValueError):
            cursor = 0
        if cursor > 0:
            # 逐 Turn 落盘时 seq 与 Turn 序号一一对应（每完成一条 +1），
            # 因此按位置过滤即可，不需要给 Turn 再存一份 seq。
            data["turns"] = [
                turn
                for index, turn in enumerate(data.get("turns") or [], start=1)
                if (turn.get("seq") or index) > cursor
            ]
            data["after"] = cursor
        return data

    def discussion_message(self, discussion_id: str, text: str) -> dict[str, Any]:
        """`POST /api/discussions/{id}/message`：用户插话，下一个模型边界注入。"""
        from ..agents.discussion import DiscussionError

        self._require_multi_agent()
        with self._discussion_lock:
            engine = self._discussion_engine
            active = self._discussion_active_id == discussion_id
        if engine is None or not active:
            raise AgentError("讨论未在进行中")
        try:
            record = engine.interject(text)
        except DiscussionError as exc:
            raise AgentError(str(exc)) from exc
        return {"ok": True, "chars": int(record.get("chars") or 0)}

    def discussion_resume(self, discussion_id: str) -> dict[str, Any]:
        """`POST /api/discussions/{id}/resume`：从最后一个未完成 Turn 接着跑。"""
        from ..agents.discussion import DiscussionError

        self._require_multi_agent()
        try:
            discussion = self._discussion_store().load(discussion_id)
        except DiscussionError as exc:
            raise AgentError(str(exc)) from exc
        if discussion.state not in ("interrupted", "stopped"):
            raise AgentError(
                f"只有 interrupted / stopped 的讨论可以继续，当前状态：{discussion.state}"
            )
        with self._discussion_lock:
            self._reject_if_discussion_running()
            stop = threading.Event()
            engine = self._discussion_new_engine(stop)
            self._discussion_stop = stop
            self._discussion_engine = engine
            self._discussion_active_id = discussion_id
            thread = threading.Thread(
                target=self._discussion_worker,
                args=(engine, "resume", discussion_id),
                name=f"vibe-discussion-{discussion_id}",
                daemon=True,
            )
            self._discussion_thread = thread
            thread.start()
        return {"ok": True, "discussionId": discussion_id}

    def discussion_stop(self, discussion_id: str) -> dict[str, Any]:
        """`POST /api/discussions/{id}/stop`：掐断当前发言并在回合边界收尾。"""
        from ..agents.discussion import DiscussionError

        self._require_multi_agent()
        try:
            discussion = self._discussion_store().load(discussion_id)
        except DiscussionError as exc:
            raise AgentError(str(exc)) from exc
        with self._discussion_lock:
            if (
                self._discussion_active_id != discussion_id
                or self._discussion_stop is None
            ):
                raise AgentError("讨论未在进行中")
            self._discussion_stop.set()
            rounds = discussion.rounds()
        # 审计只记元数据：停在哪一轮、停的是哪场。发言正文不落审计。
        self.agent.audit.record(
            "multiagent.stop",
            discussion_id=discussion_id,
            rounds=rounds,
        )
        return {"ok": True, "stopping": True}

    # ------------------------------------------------------------------ E：结论出口
    def discussion_insert(self, discussion_id: str) -> dict[str, Any]:
        """`POST /api/discussions/{id}/insert`：把结论作为一条用户消息插入对话。

        不启动新一轮：用户此刻可能只是想「把这段讨论记下来」。写盘只发生在
        会话库里（与普通消息同一条通道），讨论期间工作区零写盘的口径不变。
        """
        text = self._conclusion_text(discussion_id, as_task=False)
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("已有任务正在执行，等它结束后再插入结论")
            self.agent.record_user_message(text)
        return {
            "ok": True,
            "mode": "insert",
            "discussionId": discussion_id,
            "chars": len(text),
        }

    def discussion_dispatch(self, discussion_id: str) -> dict[str, Any]:
        """`POST /api/discussions/{id}/dispatch`：把结论作为新任务下发。

        走的是普通 `submit` 通道 —— 也就是说结论只是「用户的一次派活」，
        真要改文件仍由主 Agent 走既有审批漏斗（ADR-008），不新增写盘捷径。
        """
        text = self._conclusion_text(discussion_id, as_task=True)
        run_id = self.submit(text)
        return {
            "ok": True,
            "mode": "dispatch",
            "discussionId": discussion_id,
            "runId": run_id,
        }

    def _conclusion_text(self, discussion_id: str, *, as_task: bool) -> str:
        """读结论并包装：来源标注 + `wrap_untrusted`，两条出口共用。"""
        from ..agents.discussion import DiscussionError, conclusion_prompt

        self._require_multi_agent()
        try:
            discussion = self._discussion_store().load(discussion_id)
        except DiscussionError as exc:
            raise AgentError(str(exc)) from exc
        # 还在跑的讨论没有「结论」，此刻插入会把半成品当成最终意见。
        if discussion.state == "running":
            raise AgentError("讨论还在进行中，结束后才能插入或下发")
        return conclusion_prompt(discussion, as_task=as_task)

    def _discussion_worker(
        self,
        engine: Any,
        mode: str,
        discussion_id: str,
        **kwargs: Any,
    ) -> None:
        """讨论工作线程：引擎自身负责逐 Turn 落盘与 failed 收敛。"""
        try:
            if mode == "start":
                engine.start(discussion_id=discussion_id, **kwargs)
            else:
                engine.resume(discussion_id)
        except Exception as exc:  # noqa: BLE001 — 后台线程不能让异常穿出去
            self.bus.publish(
                P.event(P.RUN_NOTICE, runId="", text=f"讨论异常结束：{exc}")
            )
            # 线程已经退出，记录不能停在 running（否则界面永久「进行中」且无法 resume）。
            try:
                engine.settle_aborted(discussion_id)
            except Exception:  # noqa: BLE001 — 收敛失败也不该盖住原始异常
                pass
        finally:
            with self._discussion_lock:
                if self._discussion_thread is threading.current_thread():
                    self._discussion_thread = None
                    self._discussion_stop = None
                    self._discussion_engine = None
                    self._discussion_active_id = ""

    # 引擎事件 → 协议事件。只在这里做一次翻译，引擎不依赖 host 层。
    _DISCUSSION_EVENT_MAP = {
        "discussion.round": P.DISCUSSION_ROUND,
        "discussion.turn_started": P.DISCUSSION_TURN_STARTED,
        "discussion.agent_state": P.DISCUSSION_AGENT_STATE,
        "discussion.observe": P.DISCUSSION_OBSERVE,
        "discussion.delta": P.DISCUSSION_DELTA,
        "discussion.consensus": P.DISCUSSION_CONSENSUS,
        "discussion.vote": P.DISCUSSION_VOTE,
        "discussion.evidence": P.DISCUSSION_EVIDENCE,
        "discussion.message": P.DISCUSSION_MESSAGE,
    }

    def _on_discussion_event(self, event: Mapping[str, Any]) -> None:
        """引擎的窄回调：翻译成 `discussion.*` 广播，并落**元数据**审计。"""
        kind = str(event.get("type") or "")
        payload = {key: value for key, value in event.items() if key != "type"}
        discussion_id = str(payload.get("discussionId") or "")
        audit = self.agent.audit
        if kind == "discussion.started":
            audit.record(
                "multiagent.start",
                discussion_id=discussion_id,
                participants=len(payload.get("participants") or []),
                rounds=int(payload.get("maxRounds") or 0),
            )
            self.bus.publish(P.event(P.DISCUSSION_STARTED, **payload))
            return
        if kind == "discussion.resumed":
            # 续跑不重复记 start（否则一场讨论会被算成两场）。
            self.bus.publish(P.event(P.DISCUSSION_STARTED, **payload, resumed=True))
            return
        if kind == "turn.done":
            turn = payload.pop("turn", None)
            # 引擎发的是 Turn 对象（B1 定稿），这里统一转成 camelCase 视图。
            turn = turn.to_dict() if hasattr(turn, "to_dict") else (turn or {})
            view = {
                **payload,
                "round": int(turn.get("round") or 0),
                "agentId": str(turn.get("agentId") or ""),
                "stance": str(turn.get("stance") or "unknown"),
                "points": list(turn.get("points") or []),
                "claim": str(turn.get("claim") or ""),
                "confidence": float(turn.get("confidence") or 0.0),
                "unsupported": bool(turn.get("unsupported", False)),
                "evidenceIds": list(turn.get("evidenceIds") or []),
                "chars": int(turn.get("chars") or 0),
                "ok": bool(turn.get("ok", False)),
                "errorKind": str(turn.get("error") or "").split(":", 1)[0].lower(),
            }
            audit.record(
                "multiagent.turn",
                discussion_id=discussion_id,
                round=view["round"],
                stance=view["stance"],
                chars=view["chars"],
                ok=view["ok"],
            )
            self.bus.publish(P.event(P.DISCUSSION_TURN, **view))
            return
        if kind == "interjection":
            record = payload.pop("interjection", None) or {}
            accepted = bool(record.get("accepted", False))
            chars = int(record.get("chars") or 0)
            audit.record(
                "multiagent.interject",
                discussion_id=discussion_id,
                round=int(record.get("round") or 0),
                accepted=accepted,
                chars=chars,
            )
            self.bus.publish(
                P.event(
                    P.DISCUSSION_INTERJECTION,
                    **payload,
                    accepted=accepted,
                    chars=chars,
                    text=str(record.get("text") or ""),
                    stage=str(record.get("stage") or ""),
                )
            )
            return
        if kind == "discussion.finished":
            audit.record(
                "multiagent.finish",
                discussion_id=discussion_id,
                state=str(payload.get("state") or ""),
                reason=str(payload.get("terminationReason") or ""),
                rounds=int(payload.get("rounds") or 0),
                chars=int(payload.get("finalChars") or 0),
            )
            self.bus.publish(P.event(P.DISCUSSION_FINISHED, **payload))
            return
        if kind == "discussion.failed":
            audit.record(
                "multiagent.finish",
                discussion_id=discussion_id,
                state=str(payload.get("state") or "interrupted"),
                reason=str(payload.get("terminationReason") or "failed"),
                rounds=0,
                chars=0,
            )
            self.bus.publish(
                P.event(
                    P.DISCUSSION_FAILED,
                    **payload,
                    kind=str(payload.get("kind") or "error"),
                )
            )
            return
        mapped = self._DISCUSSION_EVENT_MAP.get(kind)
        if mapped:
            self.bus.publish(P.event(mapped, **payload))

    # ------------------------------------------------------------------ 远程设备工作面（M11）
    # 这一层是**用户面**（ADR-011：用户本人动作），与 Agent 侧的 8 个
    # `tool.remote_*` 工具是两条互不干扰的路：工具面重启始终走审批漏斗，
    # 用户面是用户在「远程」面板里亲手做的动作，不需要重复审批 ——
    # 但写入路径**必须**满足留底 + 乐观锁 + 受控覆盖（见 save_remote_file）。
    # 清单读写一律复用 `remote/store.py` 的原子写，不另造一条配置通道。
    def _require_remote(self) -> None:
        """门控：未启用一律报错（host 层转 400，fail-closed，不静默降级）。"""
        if not self.agent.config.remote_enabled:
            raise AgentError("远程工作面未启用（VIBE_REMOTE=0）")

    def _remote_store(self) -> RemoteStore:
        """载入连接清单并顺手校验每条 —— 一份手动改坏的清单不该等到「用的时候」才炸。"""
        store = load_store(self.agent.config)
        for conn in store.list():
            conn.validate()
        return store

    def remote_sessions(self) -> RemoteSessions:
        """取会话级远程状态层（惰性建）。

        `denied_patterns` / `allow_sensitive` 直接取自本地 PathGuard ——
        治理面下发的路径拒绝清单与敏感读取策略对远端同样生效，不另开策略通道。
        """
        self._require_remote()
        sessions = self._remote
        if sessions is None:
            paths = self.agent.ctx.paths
            sessions = RemoteSessions(
                self.agent.config,
                allow_sensitive=paths.allow_sensitive,
                denied_patterns=tuple(paths.denied_patterns),
            )
            self._remote = sessions
        return sessions

    def _remote_audit(
        self,
        action: str,
        conn: RemoteConnection | None,
        *,
        ok: bool = True,
        ms: int = 0,
    ) -> None:
        """记一次远程连接管理动作（只记元数据，host / 密钥路径不出机，ADR-006）。"""
        self.agent.audit.record(
            "remote.connection",
            connection=conn.name if conn is not None else "",
            action=action,
            allow_write=bool(conn.allow_write) if conn is not None else False,
            allow_shell=bool(conn.allow_shell) if conn is not None else False,
            ok=ok,
            ms=ms,
        )

    def _publish_remote_state(self) -> None:
        """把当前远程状态广播给界面（`remote.state`）。未建状态层则什么都不发。"""
        sessions = self._remote
        if sessions is None:
            return
        self.bus.publish(P.event(P.REMOTE_STATE, **sessions.snapshot()))

    def remote_state(self) -> dict[str, Any]:
        """`GET /api/remote/state`：活动连接 + 浏览位置 + 权限位 + 能力降级（**不含正文**）。"""
        sessions = self.remote_sessions()
        return {"enabled": True, **sessions.snapshot()}

    def remote_connections(self) -> dict[str, Any]:
        """`GET /api/remote/connections`：清单 + 默认项 + 权限位 + 本机 ssh 探测结论。"""
        self._require_remote()
        store = self._remote_store()
        active = self._remote.connection if self._remote is not None else None
        return {
            "enabled": True,
            "configPath": str(store.path),
            "default": store.default_name,
            "active": active.name if active is not None else "",
            "ssh": _ssh_probe(),
            "connections": [
                {
                    **conn.to_dict(),
                    "display": conn.display,
                    "default": conn.name == store.default_name,
                    # 结构问题如实列出（界面据此在原表单上标红），而不是等保存时才报。
                    "problems": conn.problems(),
                }
                for conn in store.list()
            ],
        }

    def remote_connection_add(self, spec: object) -> dict[str, Any]:
        """`POST /api/remote/connections`：新增一条连接。

        **写前校验**：字段结构（`problems()`）与私钥存在性（`validate_local()`）
        都必须在落盘之前过 —— 一份写进清单却连不上的配置，排查时会被误当成网络问题。
        """
        self._require_remote()
        store = self._remote_store()
        conn = _connection_from_spec(spec, base=None)
        conn.validate_local()
        saved = store.upsert(conn, make_default=bool(_spec_flag(spec, "default", False)))
        self._remote_audit("added", saved)
        self._publish_remote_state()
        return {"ok": True, "connection": _connection_view(saved, store)}

    def remote_connection_update(self, name: str, spec: object) -> dict[str, Any]:
        """`POST /api/remote/connections/{name}`：整体更新（缺省字段沿用原值）。"""
        self._require_remote()
        store = self._remote_store()
        base = store.require(name)
        conn = _connection_from_spec(spec, base=base)
        conn.validate_local()
        saved = store.upsert(conn)
        self._refresh_active_connection(name)
        self._remote_audit("updated", saved)
        return {"ok": True, "connection": _connection_view(saved, store)}

    def remote_connection_remove(self, name: str) -> dict[str, Any]:
        """`POST /api/remote/connections/{name}/delete`：删除一条连接。

        删默认连接后**不自动选接任者**（`store.remove` 的既有语义）——
        静默改默认会让下一次「不带名字」的操作打到用户没预期的设备上。
        """
        self._require_remote()
        store = self._remote_store()
        conn = store.require(name)
        store.remove(name)
        # 删掉的正是在用的那条：断掉它的传输，但**保留**改动台账（审查线索）。
        if self._remote is not None:
            self._remote.disconnect(name)
        self._remote_audit("removed", conn)
        self._publish_remote_state()
        return {"ok": True, "removed": name, "default": store.default_name}

    def remote_connection_default(self, name: str) -> dict[str, Any]:
        """`POST /api/remote/connections/{name}/default`：设默认连接。"""
        self._require_remote()
        store = self._remote_store()
        conn = store.require(name)
        store.set_default(name)
        self._remote_audit("default", conn)
        return {"ok": True, "default": store.default_name}

    def remote_connection_permissions(
        self,
        name: str,
        *,
        allow_write: bool | None = None,
        allow_shell: bool | None = None,
    ) -> dict[str, Any]:
        """`POST /api/remote/connections/{name}/permissions`：改两个权限位。

        权限位是**热**开关：改完立刻对活动连接生效（`_refresh_active_connection`
        会把连接对象换成新值），不必重开面板。
        """
        self._require_remote()
        changes: dict[str, Any] = {}
        if allow_write is not None:
            changes["allow_write"] = bool(allow_write)
        if allow_shell is not None:
            changes["allow_shell"] = bool(allow_shell)
        if not changes:
            raise AgentError("permissions 需至少给出 allow_write 或 allow_shell 一项")
        store = self._remote_store()
        conn = store.require(name)
        saved = store.upsert(conn.with_changes(**changes))
        self._refresh_active_connection(name)
        self._remote_audit("permissions", saved)
        self._publish_remote_state()
        return {"ok": True, "connection": _connection_view(saved, store)}

    def _refresh_active_connection(self, name: str) -> None:
        """若 `name` 正是活动连接，按新值刷新会话状态（权限位 / 目标随时可能变过）。

        经 `RemoteSessions.open()` 走一遍：同一条链路只换连接对象（不重握手），
        target / root / 密钥变了才真正重连 —— 这正是 `_swap` 里那条分叉的意义。
        """
        sessions = self._remote
        if sessions is None or sessions.active() is None:
            return
        if sessions.active().name != name:  # type: ignore[union-attr]
            return
        try:
            sessions.open(name)
        except RemoteError as exc:
            # 刷新失败不该把「改配置」这个动作本身判成失败：配置已落盘，
            # 只是暂时连不上。如实提示，让界面提示用户去「测试」里看细节。
            self._record_notice(f"远程连接 {name} 刷新失败：{exc}")
        self._publish_remote_state()

    def remote_connection_test(self, name: str = "") -> dict[str, Any]:
        """`POST /api/remote/connections/{name}/test`：测连通性 + 环境 + **能力降级**。

        **不落盘、不改清单、不改活动连接** —— 只探一次，把 `report()` 原样回给界面。
        连不上返回 `ok:false` 而不是抛错：连不上是**正常结果**，界面上要能解释原因。
        """
        self._require_remote()
        store = self._remote_store()
        conn = store.resolve(name or None)
        started = time.monotonic()
        try:
            workspace = open_workspace(
                conn,
                allow_sensitive=self.agent.ctx.paths.allow_sensitive,
                denied_patterns=tuple(self.agent.ctx.paths.denied_patterns),
            )
            caps = workspace.capabilities()
        except RemoteError as exc:
            ms = int((time.monotonic() - started) * 1000)
            self._remote_audit("test", conn, ok=False, ms=ms)
            return {
                "ok": False,
                "connection": conn.name,
                "display": conn.display,
                "kind": getattr(exc, "kind", "remote"),
                "reason": str(exc),
                "ms": ms,
            }
        ms = int((time.monotonic() - started) * 1000)
        self._remote_audit("test", conn, ok=True, ms=ms)
        return {
            "ok": True,
            "connection": conn.name,
            "display": conn.display,
            "root": workspace.guard.root_resolved,
            "ms": ms,
            "report": workspace.report(),
            "capabilities": {
                "os": caps.os_name,
                "arch": caps.arch,
                "kernel": caps.kernel,
                "user": caps.user,
                "cwd": caps.cwd,
                "git": caps.git_version,
                "python": caps.python_version,
                "multiplexed": caps.multiplexed,
                "root_writable": caps.root_writable,
                "degraded": list(caps.degraded),
            },
        }

    # ------------------------------------------------------------------ 远程工作区根（M12）
    # 「把远端目录加入工作区」是**用户本人动作**（与连接管理同一条纪律），
    # 但它的后果落在模型侧：登记之后，模型用本地同名文件工具写
    # `@remote/<连接名>/<子目录>` 就能直接操作远端（见 remote/routing.py）。
    # 因此根变更后必须让**当轮会话**的提示词立刻知道新根 —— 否则会出现
    # 「用户刚加完，模型却说这个目录没加入工作区」的错位。
    def _roots_payload(self, store: RemoteStore) -> dict[str, Any]:
        """根清单的对外视图（含纯文本校验结论与**被跳过的坏根**原因）。

        `ok/reason` 是**纯文本校验**结论（连接是否存在、sub 写法是否合法），
        **不探远端** —— 离线也能把根加好，不可达留到展开目录时如实报错。
        """
        roots: list[dict[str, Any]] = []
        for root in store.roots:
            reason = validate_root(root, store)
            conn = store.get(root.connection)
            roots.append(
                {
                    "connection": root.connection,
                    "sub": root.sub,
                    "nsPath": root.ns_path(),
                    "label": root.label or f"{root.connection}:{root.sub or '.'}",
                    "target": getattr(conn, "target", "") if conn is not None else "",
                    "ok": not reason,
                    "reason": reason,
                }
            )
        return {"roots": roots, "problems": list(store.problems)}

    def _after_roots_change(self, store: RemoteStore, action: str, root: RemoteRoot) -> None:
        """根增删后的统一收尾：审计 → 失效路由快照 → 重算提示词 → 广播状态。"""
        self._remote_audit(action, store.get(root.connection))
        router = getattr(self.agent, "remote_router", None)
        if router is not None:
            router.invalidate()
        refresh = getattr(self.agent, "refresh_system_prompt", None)
        if callable(refresh):
            refresh()
        self._publish_remote_state()

    def remote_roots(self) -> dict[str, Any]:
        """`GET /api/remote/roots`：已加入工作区的远端根清单（只读）。

        **不读文件正文** —— 只回命名空间路径与校验结论，供界面渲染工作区树的远端根。
        """
        self._require_remote()
        store = self._remote_store()
        return {"enabled": True, **self._roots_payload(store)}

    def remote_root_add(
        self, connection: str, sub: str = "", label: str = ""
    ) -> dict[str, Any]:
        """`POST /api/remote/roots`：把一个远端目录加入工作区。

        校验是**纯文本**的（连接是否存在、sub 是否越出 root），落盘经既有原子写。
        未知连接 / 写法非法 / 重复登记一律人话报错（400），**不静默成功**。
        """
        self._require_remote()
        store = self._remote_store()
        root = store.add_root(connection, sub, label)
        self._after_roots_change(store, "root_add", root)
        return {"ok": True, **self._roots_payload(store)}

    def remote_root_remove(self, connection: str, sub: str = "") -> dict[str, Any]:
        """`POST /api/remote/roots/delete`：把一个远端目录移出工作区。

        不存在则报错（不静默成功）—— 「以为移出了、其实还在」会让模型继续
        写一个用户以为已经撤掉的位置。
        """
        self._require_remote()
        store = self._remote_store()
        root = store.remove_root(connection, sub)
        self._after_roots_change(store, "root_remove", root)
        return {"ok": True, **self._roots_payload(store)}

    # ------------------------------------------------------------------ 远程文件面（M11-C）
    # 浏览 / 读取 / 保存 / 补丁都作用于**活动连接**（一次只活动一条，见
    # remote/session.py 的纪律）。写入恒走「留底 → 乐观锁 → 受控覆盖 → 回读校验」，
    # 与本地编辑面同一套纪律；正文与 diff 只走端点响应与界面，审计只记元数据。
    def remote_open(self, name: str = "") -> dict[str, Any]:
        """`POST /api/remote/open`：打开 / 切换活动连接。

        换连接 = 关旧开新（见 `RemoteSessions.open`），并广播 `remote.state`。
        连不上时 `RemoteError` 如实上抛（由 host 层按 kind 映射状态码），
        不做「假装连上了」的降级 —— 一个连不上的面板比一个空面板更误导。
        """
        sessions = self.remote_sessions()
        workspace = sessions.open(name or None)
        conn = sessions.active()
        self._remote_audit("open", conn)
        self._publish_remote_state()
        return {
            "ok": True,
            "root": workspace.guard.root_resolved,
            **sessions.snapshot(),
        }

    def remote_tree(self, path: str = "", connection: str = "") -> dict[str, Any]:
        """`GET /api/remote/tree?connection=&path=`：列某连接的目录（一层，懒加载）。

        不一次递归到底：远端往往是高延迟链路（内网/VPN），铺整棵树意味着每条
        子目录都要一次往返。界面按需展开，点一次拉一层。

        `connection` 给出时（M12：工作区树的远端根会指着**非活动**连接）：
        只在它**正是活动连接**时才列 —— 不在位则如实回「该连接未打开」，
        **不替用户偷偷换连接**（一次只活动一条连接是 M11 的纪律；静默换连接
        会把用户当前的浏览位置和改动台账串到另一台机器上）。
        `path` 与既有语义一致：**相对该连接 root** 的路径（根自己的 sub 就是起点）。
        """
        sessions = self.remote_sessions()
        wanted = str(connection or "").strip()
        if wanted:
            active = sessions.active()
            if active is None or active.name != wanted:
                return {
                    "ok": False,
                    "reason": "该连接未打开",
                    "connection": wanted,
                    "path": "",
                    "entries": [],
                    "degraded": [],
                }
        workspace = sessions.require_workspace()
        rel = sessions.chdir(path or "")
        entries = workspace.list_dir(rel or None)
        nodes = [
            {
                "name": str(entry.get("name") or ""),
                "path": f"{rel}/{entry.get('name')}" if rel else str(entry.get("name") or ""),
                # `?` 档（远端无 python3/find）如实标 unknown，不假装成文件或目录。
                "type": _REMOTE_KINDS.get(str(entry.get("type") or ""), "unknown"),
                "size": int(entry.get("size") or 0),
                # 符号链接单列标出：远端 jail 的第二道防线（realpath）只在读/写时
                # 生效，列目录阶段不跟随链，界面据此提示「点进去会不会越界」。
                "link": str(entry.get("type") or "") == "l",
            }
            for entry in entries
        ]
        nodes.sort(key=lambda node: (node["type"] != "dir", node["name"].lower()))
        conn = sessions.active()
        self._publish_remote_state()
        return {
            "ok": True,
            "connection": conn.name if conn is not None else "",
            "path": rel,
            "entries": nodes,
            "degraded": list(workspace.capabilities().degraded),
        }

    def remote_read_file(self, path: str) -> dict[str, Any]:
        """`GET /api/remote/file?path=`：读活动连接上的单个文件。

        正文只走**端点响应与界面**，一个字符都不进审计（ADR-006）；审计只记
        路径 / 字节数 / 指纹。返回的 `digest` 是保存时的乐观锁基准 ——
        与本地 `/api/file` 同一语义（磁盘已被改则拒绝覆盖）。
        """
        sessions = self.remote_sessions()
        workspace = sessions.require_workspace()
        result = workspace.read(path, max_bytes=MAX_SCAN_BYTES)
        # 二进制如实拒绝（与本地 read_file 同一条口径：头部出现 NUL 即视为二进制）。
        # 不做「latin-1 误解码出来的伪文本」预览 —— 一份看着像文本的乱码比明说
        # 「不支持预览」更容易让人误判，也更可能在界面上被当成真内容改回去。
        if b"\x00" in result.data[:4096]:
            raise AgentError(
                f"{result.rel_path} 看起来是二进制文件，界面不支持预览。"
            )
        conn = sessions.active()
        digest = hashlib.sha256(result.data).hexdigest()[:16]
        self._remote_file_audit(
            "read", conn, result.rel_path, bytes=result.size, sha256=digest
        )
        return {
            "connection": conn.name if conn is not None else "",
            "path": result.rel_path,
            "text": result.text,
            "size": result.size,
            "encoding": result.encoding,
            "newline": result.newline_label,
            "bom": result.had_bom,
            "lines": len(result.text.split("\n")),
            "digest": digest,
        }

    def remote_save(
        self, path: str, content: str, expected_digest: str = ""
    ) -> dict[str, Any]:
        """`POST /api/remote/save`：整文件保存（留底 + 乐观锁 + 回读校验 + 审计）。

        与本地 `save()` 同一套纪律，只是落点换成远端：
          - 执行中 409（不打断在跑的任务）；
          - `allow_write=off` 的连接**拒绝**（只读连接不该被写）；
          - `expected_digest` 不匹配 → `StaleFileError`（409），绝不静默覆盖；
          - 覆盖已有文件前先在本机留底，存不下就中止（不落盘）。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法保存远端文件，请等任务结束或先中断")
        sessions = self.remote_sessions()
        workspace = sessions.require_workspace()
        conn = workspace.conn
        if not conn.allow_write:
            raise AgentError(
                f"连接 {conn.name} 是只读的（allow_write=off），已拒绝写入。\n"
                "  如需修改该设备上的代码，请先在「远程」面板里为它打开可写。"
            )
        abs_path = workspace.guard.check_write(path)
        rel = workspace.guard.relative(abs_path)
        existed = workspace.transport.exists(abs_path)

        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        newline = "\n"
        old_text = ""
        old_digest = ""
        backed_up = False
        backup_path = ""
        if existed:
            old = workspace.read(rel, max_bytes=MAX_SCAN_BYTES)
            old_text = old.text
            old_digest = hashlib.sha256(old.data).hexdigest()[:16]
            newline = old.newline
            if expected_digest and old_digest != expected_digest:
                raise StaleFileError(
                    "远端文件已被改动（可能来自远端 Agent、其他协作者或外部编辑器），"
                    "请重新加载后再保存"
                )
            # 先留底、后改动：顺序不能反（与 tools/remote.py 同一条原则）。
            backup_path = str(_backup_before_write(self.agent.ctx, conn, rel, old.data))
            backed_up = True
            if normalized == old_text.replace("\r\n", "\n"):
                return {
                    "ok": True,
                    "changed": False,
                    "connection": conn.name,
                    "path": rel,
                    "digest": old_digest,
                    "notice": "内容与远端一致，无需保存",
                }

        info = workspace.write(rel, normalized, newline=newline)
        fresh = workspace.read(rel, max_bytes=MAX_SCAN_BYTES)
        new_digest = hashlib.sha256(fresh.data).hexdigest()[:16]
        diff_text, added, removed = _diff(old_text, normalized, rel)
        action = "save" if existed else "create"
        sessions.note_change(
            ChangeEntry(
                rel_path=rel,
                connection=conn.name,
                abs_path=abs_path,
                action=action,
                bytes=len(fresh.data),
                sha256=new_digest,
                added=added,
                removed=removed,
                backed_up=backed_up,
                backup_path=backup_path,
            )
        )
        self._remote_file_audit(
            action,
            conn,
            rel,
            bytes=int(info.get("bytes") or 0),
            sha256=new_digest,
            added=added,
            removed=removed,
            backed_up=backed_up,
        )
        self.bus.publish(
            P.event(
                P.REMOTE_EDIT,
                connection=conn.name,
                path=rel,
                action=action,
                added=added,
                removed=removed,
                strategy="overwrite",
                sha256=new_digest,
                diff=diff_text,
            )
        )
        note = f"已保存远端 {conn.name}:{rel}（+{added}/-{removed}）"
        self._record_notice(note)
        self._publish_remote_state()
        return {
            "ok": True,
            "changed": True,
            "connection": conn.name,
            "path": rel,
            "action": action,
            "added": added,
            "removed": removed,
            "bytes": int(info.get("bytes") or 0),
            "digest": new_digest,
            "diff": diff_text,
            "notice": note,
        }

    def remote_patch(
        self,
        path: str,
        search: str,
        replace: str,
        *,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """`POST /api/remote/patch`：结构化补丁（复用本地三级匹配引擎）。

        `changed=false`（search 与现有内容等价）时**不写回** —— 与
        `RemoteWorkspace.edit` 的语义一致：换行是「按多数判定」，无改动却写回
        会把整份文件的换行统一掉，属于静默的破坏性副作用。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法修改远端文件，请等任务结束或先中断")
        sessions = self.remote_sessions()
        workspace = sessions.require_workspace()
        conn = workspace.conn
        if not conn.allow_write:
            raise AgentError(
                f"连接 {conn.name} 是只读的（allow_write=off），已拒绝写入。"
            )
        abs_path = workspace.guard.check_write(path)
        rel = workspace.guard.relative(abs_path)
        old_bytes = workspace.transport.read_bytes(abs_path, max_bytes=MAX_SCAN_BYTES)
        backup_path = str(_backup_before_write(self.agent.ctx, conn, rel, old_bytes))

        result = workspace.edit(path, search, replace, replace_all=replace_all)
        if not result.changed:
            return {
                "ok": True,
                "changed": False,
                "connection": conn.name,
                "path": result.rel_path,
                "notice": "search 与远端现有内容等价，未写入",
            }

        fresh = workspace.read(result.rel_path, max_bytes=MAX_SCAN_BYTES)
        digest = hashlib.sha256(fresh.data).hexdigest()[:16]
        sessions.note_change(
            ChangeEntry(
                rel_path=result.rel_path,
                connection=conn.name,
                abs_path=result.abs_path,
                action="edit",
                bytes=len(fresh.data),
                sha256=digest,
                added=result.added,
                removed=result.removed,
                backed_up=True,
                backup_path=backup_path,
            )
        )
        self._remote_file_audit(
            "edit",
            conn,
            result.rel_path,
            bytes=len(fresh.data),
            sha256=digest,
            added=result.added,
            removed=result.removed,
            backed_up=True,
        )
        self.bus.publish(
            P.event(
                P.REMOTE_EDIT,
                connection=conn.name,
                path=result.rel_path,
                action="edit",
                added=result.added,
                removed=result.removed,
                strategy=result.strategy,
                sha256=digest,
                diff=result.diff,
            )
        )
        note = (
            f"已在远端 {conn.name}:{result.rel_path} 应用补丁"
            f"（+{result.added}/-{result.removed}，策略 {result.strategy}）"
        )
        self._record_notice(note)
        self._publish_remote_state()
        return {
            "ok": True,
            "changed": True,
            "connection": conn.name,
            "path": result.rel_path,
            "added": result.added,
            "removed": result.removed,
            "strategy": result.strategy,
            "digest": digest,
            "diff": result.diff,
            "notice": note,
        }

    def remote_restore(self, checkpoint_id: str) -> dict[str, Any]:
        """`POST /api/remote/restore`：把远端恢复到某一轮开始之前（P4）。

        只认本会话留底里**存在 manifest 的轮次**（前端传什么都不会被当成路径）。
        两阶段校验与执行全部在 `restore_turn` 里，这里只负责门控、播报与审计入口。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法回退远端文件，请等任务结束或先中断")
        self._require_remote()
        result = restore_turn(self.agent.ctx, checkpoint_id)
        restored = len(result.get("restored") or [])
        deleted = len(result.get("deleted") or [])
        skipped = len(result.get("skipped") or [])
        note = f"已回退远端 {result.get('connection') or ''}：恢复 {restored} 个、删除 {deleted} 个文件"
        if skipped:
            note += f"，跳过 {skipped} 个（见详情）"
        note += "。"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        self._publish_remote_state()
        return {"ok": True, **result, "notice": note}

    def _remote_file_audit(
        self,
        action: str,
        conn: RemoteConnection | None,
        path: str,
        *,
        bytes: int = 0,
        sha256: str = "",
        added: int = 0,
        removed: int = 0,
        backed_up: bool = False,
    ) -> None:
        """记一次远端文件读 / 写动作（只记元数据；正文与 diff 不出机，ADR-006）。"""
        self.agent.audit.record(
            "remote.file",
            connection=conn.name if conn is not None else "",
            path=path,
            action=action,
            bytes=int(bytes),
            sha256=sha256,
            added=int(added),
            removed=int(removed),
            backed_up=bool(backed_up),
        )

    # ------------------------------------------------------------------ 远程审查面（M11-D）
    # 台账由 `remote_save` / `remote_patch` 在改动落地后登记（只记元数据），
    # diff 按需现算：**旧内容取本机留底、新内容取远端当前**，两端都在本机算，
    # 因此不必把远端文件往回传两遍，也天然覆盖「保存后又被远端别人改过」的情形。
    def remote_changes(self) -> dict[str, Any]:
        """`GET /api/remote/changes`：本会话远端改动台账（**只读元数据**）。

        返回的是台账的只读视图 —— 路径、动作、增删行、改动后指纹、是否留底，
        **不含任何正文**（ADR-006）。审查界面据此列出「这次会话在远端改过哪些
        文件」，正文按需从 `/api/remote/file` 取、diff 从 `/api/remote/diff` 取。
        """
        sessions = self.remote_sessions()
        conn = sessions.active()
        return {
            "enabled": True,
            "connection": conn.name if conn is not None else "",
            "changes": sessions.list_changes(),
        }

    def remote_diff(self, path: str, connection: str = "") -> dict[str, Any]:
        """`GET /api/remote/diff?connection=&path=`：留底 vs 远端当前的 unified diff。

        三种「没有 diff 可看」如实分档，不假装成功：
          - 台账里没有该文件的改动记录 → 没改过，没什么可审；
          - 留底缺失（纯新建）→ 按**全新增**处理，旧内容为空串；
          - 远端文件已不存在 → 明确报「远端已删除」，不臆造内容。
        diff 正文只走端点响应（**不进审计**，ADR-006）。
        """
        sessions = self.remote_sessions()
        entry = sessions.get_change(path, connection or None)
        if entry is None:
            return {
                "available": False,
                "connection": connection or "",
                "path": path,
                "reason": "该文件在本会话中没有改动记录",
            }
        workspace = sessions.require_workspace()
        conn = workspace.conn
        if conn.name != entry.connection:
            # 一次只活动一条连接：别的连接的改动，现时读不到「远端当前内容」。
            return {
                "available": False,
                "connection": entry.connection,
                "path": entry.rel_path,
                "reason": f"该改动属于连接 {entry.connection}，请先切换到该连接再查看 diff",
            }

        old_text = ""
        if entry.backed_up and entry.backup_path:
            backup = Path(entry.backup_path)
            if backup.is_file():
                old_text = TextDoc.load(backup).text
        try:
            fresh = workspace.read(entry.rel_path, max_bytes=MAX_SCAN_BYTES)
        except RemoteError as exc:
            reason = (
                "远端文件已不存在（可能已被删除或移动）"
                if getattr(exc, "kind", "") == "notfound"
                else f"无法读取远端当前内容：{exc}"
            )
            return {
                "available": False,
                "connection": conn.name,
                "path": entry.rel_path,
                "reason": reason,
            }

        new_text = fresh.text
        diff_text, added, removed = _diff(old_text, new_text, entry.rel_path)
        hunks = split_hunks(old_text, new_text)
        return {
            "available": True,
            "connection": conn.name,
            "path": entry.rel_path,
            "added": added,
            "removed": removed,
            "diff": diff_text,
            "hunks": [hunk.to_api() for hunk in hunks],
        }

    # ------------------------------------------------------------------ 远端预览转发（P3 / ADR-040）
    # 这一档解决的问题：代码在开发机上、`npm run dev` 也在开发机上，人坐在本机前。
    # 做法是 `ssh -L` 把**远端环回端口**映射到**本机环回**，再交给 P2 的跨源帧渲染。
    # 因此它不新增任何 CSP 放宽点 —— 转发落地在 127.0.0.1，正好在 ADR-039 已放行
    # 的那一条 `frame-src` 里（这一点由测试钉住，避免将来有人再加一条）。
    def _require_preview_remote(self) -> None:
        """双门控：`VIBE_PREVIEW_REMOTE` 打开这一档，`VIBE_REMOTE` 提供连接与 SSH 加固。

        两个都必须是**显式**打开 —— 远端预览会把一个远端端口变成本机监听口，
        属于「新增一条网络路径」，不该是任何一次升级的默认结果。
        """
        if not bool(getattr(self.agent.config, "preview_remote", False)):
            raise AgentError(
                "远端预览未启用（VIBE_PREVIEW_REMOTE=0）；"
                "开启后界面才能把远端设备的环回端口转发到本机"
            )
        self._require_remote()

    def _tunnel_manager(self) -> TunnelManager:
        manager = self._tunnels
        if manager is None:
            manager = TunnelManager(on_state=self._on_tunnel_state)
            self._tunnels = manager
        return manager

    def _on_tunnel_state(self, snapshot: dict[str, Any]) -> None:
        """转发状态变化 → 广播 `preview.tunnel`，并对**非用户发起**的跃迁落审计。

        这个回调跑在监工线程上（断线重连时），所以这里刻意只做两件事：
        发事件、写审计 —— 两者各自线程安全，且**都不带正文与主机名**。
        用户发起的 open / close 由端点自己记，避免同一次动作写两条。
        """
        tunnel_id = str(snapshot.get("id") or "")
        state = str(snapshot.get("state") or "")
        self.bus.publish(P.event(P.PREVIEW_TUNNEL, **snapshot))
        if not tunnel_id:
            return
        previous = self._tunnel_states.get(tunnel_id, "")
        self._tunnel_states[tunnel_id] = state
        if state == previous:
            return
        action = ""
        if state == "down" and previous not in ("", "closed"):
            action = "down"
        elif state == "up" and previous == "reconnecting":
            action = "recovered"
        if not action:
            return
        self.agent.audit.record(
            "preview.tunnel",
            action=action,
            connection=str(snapshot.get("connection") or ""),
            remote_port=int(snapshot.get("remotePort") or 0),
            local_port=int(snapshot.get("localPort") or 0),
            ok=action == "recovered",
        )

    def preview_tunnels(self) -> dict[str, Any]:
        """`GET /api/preview/tunnel`：门控状态 + 当前所有转发（**不含任何内容**）。

        门控关着时如实回 `enabled:false` 与空列表，而不是 403 —— 界面首帧就要知道
        「入口该不该出现」，让它先撞一次错误再隐藏是更差的体验（P2 同口径）。
        """
        enabled = bool(getattr(self.agent.config, "preview_remote", False)) and bool(
            self.agent.config.remote_enabled
        )
        if not enabled:
            return {"enabled": False, "tunnels": [], "max": MAX_TUNNELS}
        return {
            "enabled": True,
            "tunnels": self._tunnel_manager().list(),
            "max": MAX_TUNNELS,
        }

    def preview_tunnel_open(
        self, connection: str = "", remote_port: Any = None
    ) -> dict[str, Any]:
        """`POST /api/preview/tunnel`：把远端环回端口转发到本机，返回可预览的地址。

        返回值里的 `url` 必须能通过 `validate_external_preview_url` —— 那条校验
        与 CSP 放行的集合是同一个，两者不一致就会出现「开得成、白屏」。
        """
        self._require_preview_remote()
        store = self._remote_store()
        conn = store.resolve(connection or None)
        started = time.monotonic()
        try:
            info = self._tunnel_manager().open(conn, remote_port)
        except ValueError as exc:
            self.agent.audit.record(
                "preview.tunnel",
                action="open",
                connection=conn.name,
                remote_port=_int_or_zero(remote_port),
                local_port=0,
                ok=False,
                ms=int((time.monotonic() - started) * 1000),
            )
            raise AgentError(str(exc)) from exc
        except RemoteError as exc:
            self.agent.audit.record(
                "preview.tunnel",
                action="open",
                connection=conn.name,
                remote_port=_int_or_zero(remote_port),
                local_port=0,
                ok=False,
                ms=int((time.monotonic() - started) * 1000),
                reason=getattr(exc, "kind", "transport"),
            )
            raise
        ms = int((time.monotonic() - started) * 1000)
        self.agent.audit.record(
            "preview.tunnel",
            action="open",
            connection=conn.name,
            remote_port=int(info.get("remotePort") or 0),
            local_port=int(info.get("localPort") or 0),
            ok=True,
            ms=ms,
        )
        return {"ok": True, **info}

    def preview_tunnel_close(self, tunnel_id: str = "") -> dict[str, Any]:
        """`POST /api/preview/tunnel/close`：释放一次引用；减到 0 才真的收转发。"""
        self._require_preview_remote()
        manager = self._tunnel_manager()
        # 先把快照取出来：关掉之后 tunnel 就不在名单里了，而审计要能回答
        # 「关的是哪条、哪个端口」。这属于元数据，不含内容（ADR-006）。
        info = manager.get(tunnel_id).snapshot() if manager.get(tunnel_id) else {}
        try:
            result = manager.close(tunnel_id)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        if result.get("closed"):
            self._tunnel_states.pop(tunnel_id, None)
        self.agent.audit.record(
            "preview.tunnel",
            action="close",
            connection=str(info.get("connection") or ""),
            remote_port=int(info.get("remotePort") or 0),
            local_port=int(info.get("localPort") or 0),
            closed=bool(result.get("closed")),
            refs=int(result.get("refs") or 0),
        )
        return {"ok": True, **result}

    # ---- 预览反推源码（M35-E3）-------------------------------------------
    def preview_resolve(
        self,
        path: str,
        *,
        data_source: str = "",
        element_id: str = "",
        selector: str = "",
    ) -> dict[str, Any]:
        """`POST /api/preview/resolve`：把预览里选中的元素定位到源码文件与行。

        只有能给出「文件 + 行」才 `ok:true`；否则如实回原因与 DOM 路径，
        绝不猜一个看起来合理的行号。两类来源：

        1. 元素或祖先带 `data-source="rel:line"`（构建期/手写标注都行）；
        2. 退而求其次，按元素的 `id` 属性在文件文本里做**首次**字符串匹配。

        只读：不写盘、不改文件、不进审批。
        """
        cfg = self.agent.config
        if not cfg.preview_source_map:
            raise ValueError("预览反推源码未启用（VIBE_PREVIEW_SOURCE_MAP=0）")
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        rel = paths.relative(abs_path)
        if not abs_path.is_file():
            raise ValueError(f"{rel} 不存在或不是普通文件")

        ds = str(data_source or "").strip()
        if ds:
            target, sep, line_text = ds.partition(":")
            line = int(line_text) if sep and line_text.strip().isdigit() else 0
            if sep and line > 0:
                try:
                    target_abs = paths.check_read(target)
                except SandboxViolation:
                    raise
                if target_abs.is_file():
                    target_rel = paths.relative(target_abs)
                    self.agent.audit.record(
                        "preview.resolve",
                        path=target_rel,
                        method="data-source",
                        ok=True,
                        line=line,
                    )
                    return {
                        "ok": True,
                        "path": target_rel,
                        "line": line,
                        "method": "data-source",
                    }
            # 标注存在但无效：明确失败，不继续猜。
            self.agent.audit.record(
                "preview.resolve", path=rel, method="data-source", ok=False, line=0
            )
            return {
                "ok": False,
                "reason": f"data-source 标注无效：{ds!r}（应为 <相对路径>:<行号>）",
                "domPath": str(selector or ""),
            }

        eid = str(element_id or "").strip()
        if eid:
            try:
                raw = abs_path.read_bytes()
            except OSError as exc:
                raise ValueError(f"读取 {rel} 失败：{exc}") from exc
            if b"\x00" not in raw:
                text = raw.decode("utf-8", errors="replace")
                index = -1
                for probe in (f'id="{eid}"', f"id='{eid}'"):
                    found = text.find(probe)
                    if found >= 0 and (index < 0 or found < index):
                        index = found
                if index >= 0:
                    line = text.count("\n", 0, index) + 1
                    self.agent.audit.record(
                        "preview.resolve",
                        path=rel,
                        method="id-match",
                        ok=True,
                        line=line,
                    )
                    return {
                        "ok": True,
                        "path": rel,
                        "line": line,
                        "method": "id-match",
                    }

        reason = (
            "未能定位到源码行（元素缺少 data-source 标注，且无可用 id）"
            if not eid
            else f'未能定位到源码行（文件 {rel} 中未找到 id="{eid}"）'
        )
        self.agent.audit.record(
            "preview.resolve", path=rel, method="none", ok=False, line=0
        )
        return {"ok": False, "reason": reason, "domPath": str(selector or "")}

    # ------------------------------------------------------------------ 状态
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def run_id(self) -> str:
        with self._lock:
            return self._run_id

    @property
    def pending_approval(self) -> dict[str, Any] | None:
        with self._lock:
            items = list(self._pending.values())
        if not items:
            return None
        return _approval_payload(items[0])

    @property
    def changed_files(self) -> list[str]:
        return list(dict.fromkeys(self.agent.ctx.written_files))

    def describe(self) -> dict[str, Any]:
        """会话快照。界面初次连接时用它铺出全貌。"""
        cfg = self.agent.config
        base = {
            "sessionId": cfg.session_id,
            "workspace": str(cfg.workspace),
            "model": cfg.model,
            "baseUrl": cfg.base_url,
            "state": self.state,
            "runId": self.run_id,
            "auditPath": str(cfg.audit_path),
            "tools": [
                {
                    "name": spec.name,
                    "risk": spec.risk.value,
                    "description": spec.description.splitlines()[0],
                }
                for spec in (self.registry.get(n) for n in self.registry.names())
                if spec is not None
            ],
            "config": {
                "temperature": cfg.temperature,
                "maxIterations": cfg.max_iterations,
                "maxContextChars": cfg.max_context_chars,
                "toolOutputLimit": cfg.tool_output_limit,
                "allowWrite": cfg.allow_write,
                "allowShell": cfg.allow_shell,
                "allowNetworkCommands": cfg.allow_network_commands,
                "commandTimeout": cfg.command_timeout,
                "autoApproveReview": cfg.auto_approve_review,
                "stream": cfg.stream_enabled,
                # 补全能力（D）：fimEnabled=false 时界面可提示「已禁用 FIM，走 chat 回退」
                "fimEnabled": cfg.fim_enabled,
                # 补全参数（D3+）：前端据此算截断窗口，并把面板回填成当前值
                "completionMaxTokens": cfg.completion_max_tokens,
                "completionPrefixChars": cfg.completion_prefix_chars,
                "completionSuffixChars": cfg.completion_suffix_chars,
                # 补全增强（M35-E1）：默认 false —— 界面不请求块模式、
                # 不渲染附带编辑确认条；两个 edits 端点同门 400。
                "completionEnhancedEnabled": cfg.completion_enhanced,
                "completionBlockLines": cfg.completion_block_lines,
                # 上下文源扩展（M35-E2）：默认 false —— @ 提及不出现三类新候选。
                "refsExtendedEnabled": cfg.context_refs_extended,
                # 预览反推源码（M35-E3）：默认 false —— 不渲染「选取元素」入口。
                "previewSourceMapEnabled": cfg.preview_source_map,
                # 记忆自动写入（M35-E4）：false 时不注册 remember 工具（CLI）。
                "memoryAutoWriteEnabled": cfg.memory_auto_write,
                # 任务看板（M35-E5）：默认 false —— 不渲染看板视图、端点 400。
                "taskBoardEnabled": cfg.task_board_enabled,
                # 输入区 V2（Composer）：默认 false —— 不生成工具栏 DOM。
                "composerV2Enabled": cfg.composer_v2,
                # 审批模式：SAFE 级是否自动放行；REVIEW 恒人工确认（ADR-008）。
                "autoApproveSafeEnabled": cfg.auto_approve_safe,
                # 办公生态连接器（M35-F）：默认 false —— 界面不渲染连接器区块。
                "connectorEnabled": cfg.connector_enabled,
                # 交互式终端（M/P1-7）：false（VIBE_TERM=0）时界面隐藏整个终端入口
                "terminalEnabled": cfg.terminal_enabled,
                # 多模态输入（N/P1-10）：off（默认）时界面隐藏贴图/选图入口并提示开法；
                # 非 off 时界面上传后走 image 引用（会随请求外发到用户配置的端点）。
                "visionMode": cfg.vision_mode,
                "visionMaxImageBytes": cfg.vision_max_image_bytes,
                # 跨会话记忆（P2-15）：false（VIBE_MEMORY=0）时界面隐藏记忆面板
                "memoryEnabled": cfg.memory_enabled,
                # 后台 / 并行 Agent（M9-D）：false（VIBE_ASYNC_AGENT=0）时界面隐藏任务入口
                "asyncAgentEnabled": cfg.async_agent_enabled,
                "asyncAgentMax": cfg.async_agent_max,
                # 定时任务调度（M10）：false 时界面隐藏「定时任务」页签入口
                #（调度器本身也依赖 VIBE_ASYNC_AGENT，两者都真才可用）
                "schedulerEnabled": self.scheduler is not None,
                "schedulerTick": cfg.scheduler_tick,
                # Skill / 斜杠命令（M9-A）：false（VIBE_SKILLS=0）时界面不出现 Skill 入口
                "skillsEnabled": cfg.skills_enabled,
                # 代码审阅（M9-H）：false（VIBE_REVIEW=0）时界面不出现审阅浮层
                "reviewEnabled": cfg.review_enabled,
                # 模型选择器（M9-I）：false（VIBE_MODEL_ROUTER=0）时界面隐藏选择入口
                "modelRouterEnabled": cfg.model_router_enabled,
                "modelRouterPolicy": cfg.model_router_policy,
                "modelRouterDefault": cfg.model_router_default,
                # 远程设备文件工作面（M11）：false（VIBE_REMOTE=0，默认）时界面隐藏
                #「远程设备」页签入口 —— 与端点门控同一道门（无端点 / 无页签）。
                "remoteEnabled": cfg.remote_enabled,
                # 调试器 / 扩展目录（M17 / ADR-044、ADR-045）：默认 false ——
                # 界面据此**不渲染**入口与页签；端点同门 fail-closed（400）。
                "debugEnabled": cfg.debug_enabled,
                "extensionsEnabled": cfg.extensions_enabled,
                # 本地分发（M35-C）：默认 false —— 界面不渲染入口页签；
                # 端点同门 fail-closed（400），且关着时不导入分发模块。
                "distributionEnabled": cfg.distribution_enabled,
                # Spec 驱动开发（M35-D）：默认 false —— 关着时无命令/工具/端点，
                # 计划卡 payload 不带 spec 字段。
                "specEnabled": cfg.spec_enabled,
                # 扩展安装依赖 MCP（复用配置与重载通道）：目录可看，写入拒绝。
                "mcpEnabled": cfg.mcp_enabled,
                # 诊断与自愈（M20）：false 时界面不渲染「诊断」页签。
                "diagnosticsEnabled": cfg.diagnostics_enabled,
                "timingEnabled": cfg.timing_enabled,
                # 办公套件四入口（P0 骨架）：各自独立门控活动栏按钮与 stub 端点
                "officePptEnabled": cfg.office_ppt_enabled,
                "officeMeetingEnabled": cfg.office_meeting_enabled,
                "officeDocformatEnabled": cfg.office_docformat_enabled,
                "officeConvertEnabled": cfg.office_convert_enabled,
                "officeGjbEnabled": cfg.office_gjb_enabled,
                "officeSecretEnabled": cfg.office_secret_enabled,
                "officeQuizEnabled": cfg.office_quiz_enabled,
                "officeProofEnabled": cfg.office_proof_enabled,
            },
            # 已加载的 Skill 工作流（M9-A）：只给 name + description（正文与来源不出机，
            # 供界面「运行 Skill…」命令面板枚举用）；关闭时恒为空列表。
            "skills": [
                {"name": s.name, "description": s.description}
                for s in getattr(self.agent, "skills", None) or []
            ],
            # 项目规则（C1）：source 为空 = 工作区没有 VIBE.md，UI 不显示徽标
            "projectInstructions": (
                {
                    "source": self.agent.project_instructions.source,
                    "chars": self.agent.project_instructions.chars,
                    "truncated": self.agent.project_instructions.truncated,
                }
                if self.agent.project_instructions.source
                else None
            ),
            "changedFiles": self.changed_files,
            "notices": list(self._notices),
            # 计划（P2-12）：运行态，但**页面刷新不能丢** —— 快照带出去，
            # 界面重新连接时直接铺回计划卡片（不落盘，见 protocol.py 的说明）。
            "plan": self._state_plan(),
            # 上下文用量（P2-17）：预算条的首帧数据 —— 界面重连后不必额外发
            # 一次请求就能画出「用在哪、还剩多少」。
            "context": self.agent.context_stats(),
            # 治理面接入状态（M3）：None = 纯本地（界面不显示治理徽标）。
            # 视图由 GovernanceRuntime.describe() 提供，**不含任何令牌**。
            "governance": self.governance.describe() if self.governance is not None else None,
            # 客户端自动更新（M9）：只读状态文件（不联网、不检查）。界面据此在
            # 重连后立刻恢复 `#chip-update` 的可见性，不必先发一次 check。
            "update": self.update_view(),
            "lastAnswer": self._answer,
            "pendingApproval": self.pending_approval,
        }
        # 远程工作区（M13 / ADR-042）：本机模式**一个键都不追加** —— `describe()`
        # 的形状必须与未启用时逐字节一致（决策 11）。
        extra = self._remote_describe()
        # 多智能体讨论（M14-C）：关闭时同样**一个键都不追加**；开启时只给
        # 「有没有在跑的那一场」，档案列表走 `/api/agents`（不把正文塞进快照）。
        if cfg.multi_agent_enabled:
            extra["multiAgent"] = {
                "enabled": True,
                "activeId": self._discussion_active_id,
            }
        if cfg.collaboration_enabled:
            extra["collaboration"] = {"enabled": True}
        return {**base, **extra}

    def _remote_describe(self) -> dict[str, Any]:
        """`describe()` 里的远程工作区段。非远程工作区时恒返回空字典。"""
        root = str(getattr(self.agent.config, "remote_workspace", "") or "")
        if not root or not self.agent.config.remote_enabled:
            return {}
        connection, sub = "", ""
        try:
            connection, sub = parse_ns_root(root)
        except Exception:  # noqa: BLE001 — 坏写法不该让整个 describe() 起不来
            pass
        return {
            "remoteWorkspace": root,
            "remoteConnection": connection,
            "remoteSub": sub,
            "remoteError": self._remote_error,
            "remoteDegraded": self.remote_degraded(),
        }

    def remote_degraded(self) -> dict[str, str]:
        """远程工作区模式下的「本机能力已不可用」清单。**全项目唯一真源。**

        键是能力名、值是人话原因。界面、端点、提示词三处都从这里取，
        于是不会出现「界面说支持、内核说不支持」这种错位（ADR-042 决策 9）。

        本机模式恒返回空字典 —— 这也是「本机模式行为不变」的一条可断言锚点。

        真源在 `remote/degrade.py`（一个只依赖 Config 的纯函数）—— HTTP 端点的
        降级守卫、系统提示词都从那里取，于是三处口径必然一致。
        """
        return remote_degraded(self.agent.config)

    # ------------------------------------------------------------------ 治理面登录（M3+）
    def governance_login(
        self, email: str, password: str, *, server_url: str = "", device_name: str = ""
    ) -> dict[str, Any]:
        """`POST /api/governance/login`：在本机登录治理面（用户本人动作）。

        桌面端过去只能「先用 CLI 登录、再重启」；这里把「填地址 → 登录 → 热接入」
        做成闭环，**不必重启**。令牌由 `GovernanceClient` 写进用户级
        `~/.vibe/credentials.json`（0o600 原子写），响应只回掩码视图，绝不回明文。
        """
        self._governance_guard()
        target = self._resolve_governance_server(server_url)
        credentials = GovernanceClient(target, store=CredentialStore()).login(
            email=email, password=password, device_name=device_name
        )
        runtime = self._install_governance(target)
        self.agent.audit.record(
            "governance.login",
            ok=True,
            status=runtime.status,
            user_id=str(getattr(credentials, "user_id", "") or ""),
            device_id=str(getattr(credentials, "device_id", "") or ""),
        )
        return self._governance_response()

    def governance_register(
        self,
        enrollment_token: str,
        email: str,
        password: str,
        *,
        display_name: str = "",
        server_url: str = "",
        device_name: str = "",
    ) -> dict[str, Any]:
        """`POST /api/governance/register`：用邀请码兑换账号并登录（用户本人动作）。"""
        self._governance_guard()
        target = self._resolve_governance_server(server_url)
        credentials = GovernanceClient(target, store=CredentialStore()).register(
            enrollment_token=enrollment_token,
            email=email,
            password=password,
            display_name=display_name,
            device_name=device_name,
        )
        runtime = self._install_governance(target)
        self.agent.audit.record(
            "governance.register",
            ok=True,
            status=runtime.status,
            user_id=str(getattr(credentials, "user_id", "") or ""),
            device_id=str(getattr(credentials, "device_id", "") or ""),
        )
        return self._governance_response()

    def governance_logout(self, *, all_devices: bool = False) -> dict[str, Any]:
        """`POST /api/governance/logout`：退出登录并清除本机凭证（用户本人动作）。

        网络失败**不阻止**本地清除凭证 —— 否则一个不可达的治理面会让用户永远
        退不出去。清除后按配置重新装配，当前会话立即回落到本地直连。
        """
        self._governance_guard()
        target = str(self.agent.config.server_url or "").strip().rstrip("/")
        user_id = ""
        if self.governance is not None and self.governance.governance is not None:
            existing = self.governance.governance.credentials
            user_id = str(getattr(existing, "user_id", "") or "")
        store = CredentialStore()
        if target:
            try:
                GovernanceClient(target, store=store).logout(all_devices=all_devices)
            except GovernanceError:
                pass  # logout() 内部已吞网络错误；这里再兜一层
        store.clear()  # 兜底：即使没走到 client.logout，也确保本地一定退出
        self._install_governance(target)
        self.agent.audit.record("governance.logout", ok=True, user_id=user_id)
        return self._governance_response()

    def governance_config(self, *, server_url: str = "") -> dict[str, Any]:
        """`GET /api/governance/config`：探测治理面注册策略（登录门用）。

        只读、零副作用：不写凭证、不热接入、执行中也不 409。治理面不可达时
        回 `ok=False` 而不是抛错 —— 界面据此退化为「邀请码按需填写」。
        """
        try:
            target = self._resolve_governance_server(server_url)
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}
        try:
            body = GovernanceClient(target, store=CredentialStore()).auth_config()
        except GovernanceError as exc:
            return {"ok": False, "reason": str(exc)}
        return {"ok": True, "registrationOpen": bool(body.get("registrationOpen"))}

    def _governance_guard(self) -> None:
        """登录 / 登出的前置闸门：执行中 409。

        它们会换掉模型客户端与策略闸门，与「执行中不可改模型设置」同一纪律
        （见 apply_settings）—— 不给运行中的任务换一套客户端引用。
        """
        if self.state != P.STATE_IDLE:
            raise BusyError("任务执行中，无法登录/登出治理面，请先中断或等任务结束")

    def _resolve_governance_server(self, server_url: str) -> str:
        """定治理面地址：入参 > 当前配置；都没有 / 非法则 ValueError（→ 400）。"""
        target = str(server_url or "").strip().rstrip("/")
        if not target:
            target = str(self.agent.config.server_url or "").strip().rstrip("/")
        if not target:
            raise ValueError("请先填写治理面地址（例如 https://vibe.内网域名）")
        if not target.startswith(("http://", "https://")):
            raise ValueError("治理面地址必须以 http:// 或 https:// 开头")
        return target

    def _install_governance(self, server_url: str) -> Any:
        """按最新凭证重新装配并**热接入**当前会话，返回新的 GovernanceRuntime。

        与启动时的 `wire()` 走同一个入口：写入 server_url 后重新装配策略、网关
        客户端与审计上传器，再把结果换进当前 Agent（见 `Agent.install_governance`）。
        当前对话、检查点与审计链都原样保留。`wire()` 永不抛异常 —— 降级信息在
        runtime 的 notices / degradedReason 里，由界面按治理面视图展示。
        """
        base = self.agent.config
        if str(base.server_url or "") != server_url:
            base = replace(base, server_url=server_url)
        runtime = wire(base)
        self.governance = runtime
        self.config = runtime.config
        self.agent.install_governance(
            config=runtime.config, client=runtime.client, constraints=runtime.constraints
        )
        self._client = self.agent.client
        return runtime

    def _governance_response(self) -> dict[str, Any]:
        """登录 / 登出后的统一回包：广播新快照 + 只回掩码视图。"""
        self.bus.publish(P.event(P.SESSION_READY, **self.describe()))
        return {
            "ok": True,
            "governance": self.governance.describe() if self.governance is not None else None,
            "session": self.describe(),
        }

    def stats(self) -> dict[str, Any]:
        s = self.agent.stats
        return {
            "iterations": s.iterations,
            "toolCalls": s.tool_calls,
            "toolFailures": s.tool_failures,
            "promptTokens": s.prompt_tokens,
            "completionTokens": s.completion_tokens,
            "approvals": s.approvals,
            "denials": s.denials,
            "trimmed": s.trimmed,
            "changedFiles": self.changed_files,
        }

    def context_stats(self) -> dict[str, Any]:
        """上下文用量（P2-17）：只读、无副作用，直接透传 Agent 的快照。

        不在这里另算一遍 —— 预算口径的真相只有 Agent 有（token 还是字符），
        两处各算一份迟早会漂移，界面就会显示一个和裁剪行为对不上的数字。
        """
        return self.agent.context_stats()

    def audit_report(self, recent: int = 40) -> dict[str, Any]:
        path: Path = self.agent.config.audit_path
        passed, detail = verify_chain(path)
        entries: list[dict[str, Any]] = []
        if path.exists():
            import json

            lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            for line in lines[-recent:]:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return {"passed": passed, "detail": detail, "path": str(path), "entries": entries}

    # ------------------------------------------------------------------ 诊断与自愈（M20）
    def _diagnostic_audit(self, limit: int) -> dict[str, Any]:
        """审计摘要：整条链校验 + 事件计数 +（可选）最近 N 条原文。

        与 `audit_report()` 的区别：这里额外给 `count` / `byEvent` / `lastTs`，
        且路径与说明先过脱敏 —— 诊断包会离开进程。审计条目本身只有元数据
        （ADR-006），但其中的绝对路径仍要换成 `~`。
        """
        path: Path = self.agent.config.audit_path
        passed, detail = verify_chain(path)
        entries: list[dict[str, Any]] = []
        total = 0
        by_event: dict[str, int] = {}
        last_ts = ""
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    total += 1
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    name = str(entry.get("event") or "")
                    if name:
                        by_event[name] = by_event.get(name, 0) + 1
                    last_ts = str(entry.get("ts") or last_ts)
                    if limit > 0:
                        entries.append(entry)
        if limit > 0:
            entries = entries[-limit:]
        return {
            "passed": passed,
            "detail": scrub_text(detail),
            "path": safe_path(path),
            "count": total,
            "byEvent": dict(sorted(by_event.items())),
            "lastTs": last_ts,
            "entries": entries,
        }

    def _diagnostic_subsystems(self) -> dict[str, Any]:
        """各子系统的只读状态快照。全部复用既有方法，不在这里重算。"""
        cfg = self.agent.config
        return {
            "index": self.index_status(),
            "lsp": self.lsp_status(),
            "mcp": self.mcp_status(),
            "update": self.update_view(),
            "terminal": {"enabled": bool(cfg.terminal_enabled)},
            "debug": {"enabled": bool(cfg.debug_enabled)},
            "extensions": {"enabled": bool(cfg.extensions_enabled)},
            "scheduler": {"enabled": self.scheduler is not None},
            "tasks": {"enabled": self.tasks is not None},
            "memory": {"enabled": self.memory is not None},
        }

    def diagnostics_overview(self) -> dict[str, Any]:
        """`GET /api/diagnostics`：只读概览。不写审计、不落盘、不外发。"""
        cfg = self.agent.config
        if not bool(getattr(cfg, "diagnostics_enabled", True)):
            return {
                "enabled": False,
                "available": False,
                "reason": "诊断功能已关闭（VIBE_DIAGNOSTICS=0）",
            }
        describe = self.describe()
        audit = self._diagnostic_audit(limit=0)
        audit.pop("entries", None)
        return {
            "enabled": True,
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "app": app_info(),
            "health": {"ready": True},
            "session": {
                "sessionId": str(describe.get("sessionId") or ""),
                "workspace": safe_path(describe.get("workspace")),
                "model": scrub_text(str(describe.get("model") or "")),
                "baseUrl": safe_url(str(describe.get("baseUrl") or "")),
                "state": str(describe.get("state") or ""),
                "auditPath": safe_path(describe.get("auditPath")),
            },
            "config": safe_config(cfg),
            "subsystems": self._diagnostic_subsystems(),
            "audit": audit,
            "timing": {"enabled": TIMING.enabled, "spans": TIMING.snapshot()},
            "logs": LOGS.snapshot(int(cfg.diagnostics_log_chars)),
        }

    def diagnostics_bundle(self) -> dict[str, Any]:
        """`POST /api/diagnostics/export`：回一份脱敏诊断包。

        **只回 JSON，不落盘** —— 界面用 Blob 触发浏览器下载。服务端不新增
        任何写盘路径，也不会把包发往任何远端。
        """
        cfg = self.agent.config
        if not bool(getattr(cfg, "diagnostics_enabled", True)):
            raise ValueError("诊断功能已关闭（VIBE_DIAGNOSTICS=0）")
        overview = self.diagnostics_overview()
        audit = self._diagnostic_audit(limit=int(cfg.diagnostics_audit_entries))
        audit["entries"] = [scrub_obj(entry) for entry in audit.get("entries") or []]
        bundle = dict(overview)
        bundle["audit"] = audit
        bundle["logs"] = LOGS.snapshot(int(cfg.diagnostics_log_chars))
        text = json.dumps(bundle, ensure_ascii=False, sort_keys=True, default=str)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        # 审计只记「导出了多少段/多少字符」，不记包里任何内容（ADR-006）。
        self.agent.audit.record(
            "diagnostics.export",
            sections=len(bundle),
            chars=len(text),
            audit_entries=len(audit["entries"]),
            log_lines=len(bundle["logs"].get("lines") or []),
        )
        return {
            "ok": True,
            "format": "json",
            "filename": f"vibe-diagnostics-{stamp}.json",
            "bytes": len(text.encode("utf-8")),
            "bundle": bundle,
        }

    def diagnostics_selfcheck(self) -> dict[str, Any]:
        """`POST /api/diagnostics/selfcheck`：用户点击才跑的一轮主动探测。"""
        cfg = self.agent.config
        if not bool(getattr(cfg, "diagnostics_enabled", True)):
            raise ValueError("诊断功能已关闭（VIBE_DIAGNOSTICS=0）")
        started = time.perf_counter()
        checks: list[dict[str, Any]] = []

        def add(cid: str, label: str, status: str, detail: str) -> None:
            checks.append(
                {
                    "id": cid,
                    "label": label,
                    "status": status,
                    "detail": scrub_text(detail),
                }
            )

        # 1) 模型服务可达性：复用既有探测口径，不另写一套。
        from ..llm.openai_compat import probe_endpoint

        try:
            ok, detail = probe_endpoint(
                cfg.base_url,
                cfg.api_key,
                timeout=min(5, max(1, cfg.request_timeout)),
            )
            add("model", "模型服务", "pass" if ok else "fail", detail)
        except Exception as exc:  # noqa: BLE001 — 自检自身绝不能抛
            add("model", "模型服务", "fail", f"{type(exc).__name__}: {exc}")

        # 2) 工作区可读
        workspace = cfg.workspace
        try:
            readable = workspace.is_dir() and os.access(workspace, os.R_OK)
        except OSError:
            readable = False
        add("workspace", "工作区可读", "pass" if readable else "fail", str(workspace))

        # 3) 状态目录可写：写一个探针文件后立即删，验证审计/会话库能落盘。
        probe = workspace / ".vibe"
        try:
            probe.mkdir(parents=True, exist_ok=True)
            token = probe / f".diag-probe-{os.getpid()}"
            token.write_text("ok", encoding="utf-8")
            token.unlink(missing_ok=True)
            add("state_dir", "状态目录可写", "pass", str(probe))
        except OSError as exc:
            add("state_dir", "状态目录可写", "fail", f"{probe}：{exc}")

        # 4) 审计链
        passed, detail = verify_chain(cfg.audit_path)
        add("audit", "审计链完整", "pass" if passed else "fail", detail)

        # 5) 会话库
        if self.store is None:
            add("session_db", "会话库", "skip", "会话持久化未启用（VIBE_SESSION_PERSIST=0）")
        elif self.store.recovered:
            add(
                "session_db",
                "会话库",
                "warn",
                "上次打开时库损坏，已自动重建（旧会话不可恢复）",
            )
        else:
            add("session_db", "会话库", "pass", "可正常读写")

        # 6) git（warn 不 fail：不是 git 仓库照样能用）
        if (workspace / ".git").exists():
            add("git", "Git 仓库", "pass", "已检测到 .git")
        else:
            add(
                "git",
                "Git 仓库",
                "warn",
                "不是 git 仓库（不影响使用，但没有 diff / 提交能力）",
            )

        # 7) 语言服务器
        try:
            lsp = self.lsp_status()
            mode = str(lsp.get("mode") or cfg.lsp_mode)
            if mode == "off":
                add("lsp", "语言服务器", "skip", "LSP 已关闭（VIBE_LSP=off）")
            elif lsp.get("available"):
                running = lsp.get("running") or []
                add("lsp", "语言服务器", "pass", f"{len(running)} 个实例在运行")
            else:
                add(
                    "lsp",
                    "语言服务器",
                    "warn",
                    str(lsp.get("reason") or "未探测到可用的语言服务器"),
                )
        except Exception as exc:  # noqa: BLE001
            add("lsp", "语言服务器", "warn", f"{type(exc).__name__}: {exc}")

        # 8) 索引监听（只报状态，不在自检里重建）
        try:
            index = self.index_status()
            if not cfg.index_watch:
                add("index", "索引监听", "skip", "文件监听已关闭（VIBE_INDEX_WATCH=0）")
            elif index.get("watching"):
                add(
                    "index",
                    "索引监听",
                    "pass",
                    f"{index.get('files', 0)} 个文件已建索引",
                )
            else:
                add(
                    "index",
                    "索引监听",
                    "warn",
                    "监听线程未运行，可在「一键修复」里重启",
                )
        except Exception as exc:  # noqa: BLE001
            add("index", "索引监听", "warn", f"{type(exc).__name__}: {exc}")

        # 9) MCP
        try:
            mcp = self.mcp_status()
            if not mcp.get("enabled"):
                add("mcp", "MCP 客户端", "skip", "MCP 未启用（VIBE_MCP=1 开启）")
            elif mcp.get("configError"):
                add("mcp", "MCP 客户端", "fail", str(mcp.get("configError")))
            else:
                servers = mcp.get("servers") or []
                down = [s for s in servers if not s.get("available")]
                add(
                    "mcp",
                    "MCP 客户端",
                    "warn" if down else "pass",
                    f"{len(servers)} 个 server，{len(down)} 个不可用",
                )
        except Exception as exc:  # noqa: BLE001
            add("mcp", "MCP 客户端", "warn", f"{type(exc).__name__}: {exc}")

        ms = int((time.perf_counter() - started) * 1000)
        passed_n = sum(1 for c in checks if c["status"] == "pass")
        warned = sum(1 for c in checks if c["status"] == "warn")
        failed = sum(1 for c in checks if c["status"] == "fail")
        skipped = sum(1 for c in checks if c["status"] == "skip")
        self.agent.audit.record(
            "diagnostics.selfcheck",
            checks=len(checks),
            passed=passed_n,
            warned=warned,
            failed=failed,
            ms=ms,
        )
        return {
            "ok": True,
            "ms": ms,
            "checks": checks,
            "passed": passed_n,
            "warned": warned,
            "failed": failed,
            "skipped": skipped,
        }

    def diagnostics_repair(self) -> dict[str, Any]:
        """`POST /api/diagnostics/repair`：白名单自愈。

        只调用**既有安全动作**：清 LSP 不可用标记、重载 MCP、原地重启索引
        监听、复验审计链、报告会话库自愈标记。不 kill/重启进程、不执行外部
        命令、不写工作区源码。每个动作独立成败，互不阻断。
        """
        cfg = self.agent.config
        if not bool(getattr(cfg, "diagnostics_enabled", True)):
            raise ValueError("诊断功能已关闭（VIBE_DIAGNOSTICS=0）")
        started = time.perf_counter()
        actions: list[dict[str, Any]] = []

        def add(aid: str, label: str, ok: bool, detail: str) -> None:
            actions.append(
                {
                    "id": aid,
                    "label": label,
                    "ok": bool(ok),
                    "detail": scrub_text(detail),
                }
            )

        # 1) LSP：只清「不可用」标记并重新探测，不 spawn 也不 kill。
        if cfg.lsp_mode == "off":
            add("lsp.reset", "重置语言服务器", True, "LSP 已关闭，跳过")
        else:
            try:
                manager = get_manager()
                manager.reset_availability()
                status = manager.status(cfg)
                running = status.get("running") or []
                add(
                    "lsp.reset",
                    "重置语言服务器",
                    True,
                    f"已清空不可用标记；{len(running)} 个实例在运行",
                )
            except Exception as exc:  # noqa: BLE001
                add("lsp.reset", "重置语言服务器", False, f"{type(exc).__name__}: {exc}")

        # 2) MCP：复用既有 reload，不新写。
        if not cfg.mcp_enabled:
            add("mcp.reload", "重载 MCP 配置", True, "MCP 未启用，跳过")
        else:
            try:
                status = self.mcp_reload()
                add(
                    "mcp.reload",
                    "重载 MCP 配置",
                    True,
                    f"{len(status.get('servers') or [])} 个 server",
                )
            except Exception as exc:  # noqa: BLE001
                add("mcp.reload", "重载 MCP 配置", False, f"{type(exc).__name__}: {exc}")

        # 3) 索引监听：线程死了才原地重启（复用已建索引）。
        watcher = self.watcher
        if watcher is None:
            add("index.restart", "重启索引监听", True, "索引监听未启用，跳过")
        else:
            try:
                if watcher.status().get("watching"):
                    add("index.restart", "重启索引监听", True, "监听线程正常，无需重启")
                else:
                    watcher.restart()
                    add("index.restart", "重启索引监听", True, "监听线程已重启")
            except Exception as exc:  # noqa: BLE001
                add("index.restart", "重启索引监听", False, f"{type(exc).__name__}: {exc}")

        # 4) 审计链复验（只读）
        passed, detail = verify_chain(cfg.audit_path)
        add("audit.reverify", "复验审计链", passed, detail)

        # 5) 会话库：只报自愈标记，不重建、不删数据。
        if self.store is None:
            add("store.reopen", "会话库状态", True, "会话持久化未启用，跳过")
        elif self.store.recovered:
            add(
                "store.reopen",
                "会话库状态",
                True,
                "上次打开时库损坏，已自动重建（旧会话不可恢复）",
            )
        else:
            add("store.reopen", "会话库状态", True, "会话库正常")

        ms = int((time.perf_counter() - started) * 1000)
        ok_count = sum(1 for a in actions if a["ok"])
        self.agent.audit.record(
            "diagnostics.repair",
            actions=len(actions),
            ok=ok_count,
            failed=len(actions) - ok_count,
            ms=ms,
        )
        return {"ok": ok_count == len(actions), "ms": ms, "actions": actions}

    def diffs(self) -> list[dict[str, Any]]:
        """本会话累计产生的 diff，按文件归并。"""
        return [
            {
                "path": change.path,
                "diff": change.diff,
                "added": change.added,
                "removed": change.removed,
                "created": change.created,
            }
            for change in self.agent.ctx.changes_by_file()
        ]

    # ------------------------------------------------------------------ 本地代码审查（M35-E / R2）
    # 引擎在 agent_core/review.py（R1），这里只做三件事：取改动、读文件内容、
    # 缓存结果。判决纪律（规则定下限、模型不能单独放行）全在引擎里，本层不放宽。
    # 意见与代码片段绝不进审计：复用既有 review.run，只记计数（ADR-006）。

    def _review_source(self, source: Any) -> str:
        value = str(source or "session").strip().lower()
        if value not in ("session", "git"):
            raise ValueError("source 必须是 session 或 git")
        return value

    def _review_paths(self, paths: Any) -> list[str]:
        """可选的收窄路径：逐个过 PathGuard，越界 / 敏感路径直接拒绝。"""
        if paths is None:
            return []
        if isinstance(paths, str):
            paths = [p for p in paths.split(",") if p.strip()]
        if not isinstance(paths, list):
            raise ValueError("paths 必须是字符串数组")
        rels: list[str] = []
        for raw in paths:
            target = self.agent.paths.check_read(str(raw))
            rels.append(self.agent.paths.relative(target))
        return rels

    def _review_diff(self, source: str) -> tuple[str, bool, str]:
        """取指定源的 diff 文本，返回 (diff, available, reason)。只读、无副作用。"""
        if is_remote_workspace(self.agent.config):
            raise ValueError("本地代码审查只支持本机工作区，远端工作区暂不支持")
        if source == "git":
            data = gitinfo.diff(self.agent.config.workspace, ref="HEAD")
            if not data.get("available"):
                return "", False, str(data.get("reason") or "不是 git 仓库")
            return str(data.get("diff") or ""), True, ""
        # 会话源：改动记录是 difflib 格式（没有 diff --git 分段头），
        # 补上分段头再交给引擎；删除记录是纯「-」行，补全删除头。
        parts: list[str] = []
        for change in self.agent.ctx.changes_by_file():
            rel = change.path
            body = (change.diff or "").strip("\n")
            header = f"diff --git a/{rel} b/{rel}"
            if not body:
                if change.created:
                    parts.append(
                        f"{header}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}"
                    )
                continue
            lines = body.splitlines()
            if any(line.startswith("--- ") for line in lines):
                parts.append(f"{header}\n{body}")
            elif all(line.startswith("-") for line in lines):
                parts.append(
                    f"{header}\ndeleted file mode 100644\n--- a/{rel}\n+++ /dev/null\n"
                    f"@@ -1,{len(lines)} +0,0 @@\n{body}"
                )
            else:
                parts.append(f"{header}\n{body}")
        return "\n".join(parts), True, ""

    def _review_contents(self, files: list) -> dict[str, str]:
        """读改动涉及文件的「改动后」全文（语法检查与模型上下文用）。

        读不到 / 超大的文件如实跳过 —— 引擎会退回仅凭 diff 判断，不假装读到了。
        """
        contents: dict[str, str] = {}
        for item in files:
            if item.is_deleted or item.is_binary:
                continue
            try:
                target = self.agent.paths.check_read(item.path)
                if not target.is_file() or target.stat().st_size > 2_000_000:
                    continue
                contents[item.path] = target.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError, SandboxViolation):
                continue
        return contents

    def _review_begin(self) -> None:
        """与 Agent 任务互斥；同一时刻也只允许一场审查。"""
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法发起审查，请等任务结束或先中断")
        if not self._review_run_lock.acquire(blocking=False):
            raise BusyError("已有审查正在进行，请等它结束")

    def _review_entry(self, source: str, diff_sha: str) -> dict[str, Any]:
        """取该源的缓存条目；diffSha 对不上就丢弃旧意见（文件变了结论必须重算）。"""
        with self._lock:
            entry = self._review_cache.get(source)
            if entry is not None and entry.get("diffSha") != diff_sha:
                self._review_cache.pop(source, None)
                entry = None
            if entry is None:
                entry = {"diffSha": diff_sha, "rules": None, "model": None}
                self._review_cache[source] = entry
            return entry

    def _review_prepare(
        self, source: Any, paths: Any
    ) -> tuple[str, str, list, dict[str, str]]:
        """两个 POST 端点的公共准备：校验 → 取 diff → 收窄 → 读内容。"""
        src = self._review_source(source)
        wanted = self._review_paths(paths)
        diff_text, available, reason = self._review_diff(src)
        if not available:
            raise ValueError(f"无法获取改动：{reason}")
        files = parse_diff(diff_text)
        if wanted:
            allowed = {normalize_path(p) for p in wanted}
            files = [item for item in files if normalize_path(item.path) in allowed]
        return src, digest(diff_text), files, self._review_contents(files)

    def review_state(self, source: Any = "session") -> dict[str, Any]:
        """`GET /api/review`：只回缓存与当前 diff 指纹，不触发任何检查。"""
        src = self._review_source(source)
        diff_text, available, reason = self._review_diff(src)
        diff_sha = digest(diff_text) if available else ""
        files = parse_diff(diff_text) if available else []
        entry = self._review_entry(src, diff_sha) if available else {}
        return {
            "enabled": True,
            "source": src,
            "available": available,
            "reason": reason,
            "diffSha": diff_sha,
            "files": len(files),
            "paths": [item.path for item in files],
            "rules": entry.get("rules"),
            "model": entry.get("model"),
        }

    def review_rules(self, source: Any = "session", paths: Any = None) -> dict[str, Any]:
        """`POST /api/review/rules`：只跑确定性规则，不调模型。"""
        self._review_begin()
        started = time.perf_counter()
        try:
            src, diff_sha, files, contents = self._review_prepare(source, paths)
            findings = run_rules(files, contents=contents)
            ms = int((time.perf_counter() - started) * 1000)
            payload = {
                "diffSha": diff_sha,
                "files": len(files),
                "paths": [item.path for item in files],
                "findings": [item.to_dict() for item in findings],
                "ms": ms,
            }
            with self._lock:
                self._review_entry(src, diff_sha)["rules"] = payload
            self.agent.audit.record(
                "review.run",
                files=len(files),
                issues=len(findings),
                severity_high=sum(
                    1 for item in findings if item.severity in ("critical", "major")
                ),
                ms=ms,
            )
            return {"source": src, **payload}
        finally:
            self._review_run_lock.release()

    def review_model(self, source: Any = "session", paths: Any = None) -> dict[str, Any]:
        """`POST /api/review/model`：规则 + 模型判断，归并出最终结论。

        模型调用不带对话历史、不注册工具；调用失败时退回规则结论并标「需人工」。
        意见只留本机，审计只记计数（ADR-006）。
        """
        self._review_begin()
        started = time.perf_counter()
        try:
            src, diff_sha, files, contents = self._review_prepare(source, paths)
            rule_findings = run_rules(files, contents=contents)
            materials = build_materials(
                files,
                contents=contents,
                max_files=max(1, int(self.agent.config.review_max_files)),
            )
            if files:
                # 行号上限以「改动后文件」为准：有全文用全文行数，
                # 没有全文就用 diff 覆盖到的最大行号。
                line_limits: dict[str, int] = {}
                for item in files:
                    text = contents.get(item.path)
                    if text is not None:
                        line_limits[item.path] = len(text.splitlines())
                    else:
                        ends = [end for _start, end in item.hunks]
                        ends.extend(line.line for line in item.added)
                        line_limits[item.path] = max(ends, default=0)
                messages = build_review_messages(materials, rule_findings)
                try:
                    response = self.agent.client.chat(messages, temperature=0.0)
                    model = parse_model_output(
                        response.content or "",
                        allowed_paths=materials.reviewed_paths,
                        line_limits=line_limits,
                    )
                except LLMError as exc:
                    model = ModelReview(error=f"模型调用失败：{exc}")
            else:
                model = ModelReview(
                    verdict="approve", confidence=1.0, summary="没有可审查的改动。"
                )
            verdict = reconcile_verdict(rule_findings, model, truncated=materials.truncated)
            ms = int((time.perf_counter() - started) * 1000)
            rules_payload = {
                "diffSha": diff_sha,
                "files": len(files),
                "paths": [item.path for item in files],
                "findings": [item.to_dict() for item in rule_findings],
                "ms": ms,
            }
            model_payload = {
                "diffSha": diff_sha,
                **verdict.to_dict(),
                "modelError": model.error,
                "dropped": model.dropped,
                "reviewedPaths": list(materials.reviewed_paths),
                "ms": ms,
            }
            with self._lock:
                entry = self._review_entry(src, diff_sha)
                entry["rules"] = rules_payload
                entry["model"] = model_payload
            self.agent.audit.record(
                "review.run",
                files=len(materials.reviewed_paths),
                issues=len(verdict.findings),
                severity_high=sum(
                    1 for item in verdict.findings if item.severity in ("critical", "major")
                ),
                ms=ms,
            )
            return {
                "source": src,
                "diffSha": diff_sha,
                "rules": rules_payload,
                "model": model_payload,
            }
        finally:
            self._review_run_lock.release()

    # ------------------------------------------------------------------ 记忆（P2-15）
    def list_memories(self, scope: str | None = None) -> dict[str, Any]:
        """`GET /api/memories`：当前用户级记忆库的只读视图。

        ``scope``（M35-E4）非空时只回该作用域；作用域是隔离边界，
        ``user`` 为用户手工维护、``agent`` 为模型经审批提议写入、
        ``project`` 为当前工作区专属（按工作区路径短哈希隔离）。
        """
        store = self.memory
        if store is None:
            return {"enabled": False, "count": 0, "maxItems": 0, "items": []}
        wanted = str(scope or "").strip().lower() or None
        items = store.list(scope=wanted)
        return {
            "enabled": True,
            "count": store.count(),
            "maxItems": store.max_items,
            "scopes": ["user", "agent", "project"],
            "scope": wanted,
            "items": [record.to_dict() for record in items],
        }

    def add_memory(
        self, text: str, tags: Any = None, scope: str = "user"
    ) -> dict[str, Any]:
        """`POST /api/memories`：用户本人新增一条记忆。

        「用户本人动作」（ADR-011 同范式）：不走审批浮层、不写工作区源码，
        但记审计（只记 scope/长度/指纹，不记正文，ADR-006）。模型侧的写入
        必须走 `remember` 工具的审批闸门（Risk.REVIEW），两条路径分开。
        ``scope="project"`` 表示只在当前工作区可见。
        """
        store = self.memory
        if store is None:
            raise ValueError("记忆功能未启用（VIBE_MEMORY=0）")
        if isinstance(tags, str):
            tags = [tags]
        if tags is not None and not isinstance(tags, list):
            raise ValueError("tags 必须是字符串数组")
        wanted = str(scope or "user").strip().lower()
        record = store.add(
            text, tags=tags, scope=wanted, source_digest=digest(str(text))
        )
        self.agent.audit.record(
            "memory.add",
            scope=record.scope,
            chars=len(record.text),
            digest=digest(record.text),
        )
        return {"ok": True, "item": record.to_dict(), "count": store.count()}

    def delete_memory(self, mem_id: int) -> dict[str, Any]:
        """`POST /api/memories/delete`：用户本人删除一条记忆。

        「即时生效」：`store.remove()` 同步提交事务，下一次注入立即看不到它。
        审计只记 id 与是否真的删掉（不记正文，ADR-006）。
        """
        store = self.memory
        if store is None:
            raise ValueError("记忆功能未启用（VIBE_MEMORY=0）")
        removed = store.remove(int(mem_id))
        self.agent.audit.record(
            "memory.delete", id=int(mem_id), removed=bool(removed)
        )
        return {"ok": True, "removed": removed, "count": store.count()}

    def update_memory(
        self,
        mem_id: int,
        *,
        text: Any = None,
        tags: Any = None,
        scope: Any = None,
    ) -> dict[str, Any]:
        """`POST /api/memories/update`：用户本人编辑一条记忆（M35-E4）。

        「用户本人动作」（ADR-011 同范式）：不走审批浮层、不写工作区源码；
        作用域只接受 user/agent/project（由存储层校验）。审计只记元数据。
        """
        store = self.memory
        if store is None:
            raise ValueError("记忆功能未启用（VIBE_MEMORY=0）")
        if tags is not None and isinstance(tags, str):
            tags = [tags]
        if tags is not None and not isinstance(tags, list):
            raise ValueError("tags 必须是字符串数组")
        record = store.update(int(mem_id), text=text, tags=tags, scope=scope)
        if record is None:
            return {"ok": False, "reason": "记忆不存在或已被删除", "count": store.count()}
        self.agent.audit.record(
            "memory.update",
            id=record.id,
            scope=record.scope,
            chars=len(record.text),
            digest=digest(record.text),
        )
        return {"ok": True, "item": record.to_dict(), "count": store.count()}

    def memory_settings(self) -> dict[str, Any]:
        """`GET /api/memories/settings`：三个开关的当前值（M35-E4 + Qoder 式面板）。

        口径与其它设置一致：已落盘设置 > 配置默认；对应环境变量设过即锁死，
        界面只能看到 `*EnvLocked:true`。
        """
        from .settings import load_settings

        saved = load_settings()
        cfg = self.agent.config

        def _pick(key: str, env: str, default: bool) -> bool:
            raw = (os.environ.get(env) or "").strip()
            if raw:
                return raw.lower() in ("1", "true", "yes", "on")
            val = saved.get(key)
            return default if val is None else bool(val)

        return {
            "enabled": self.memory is not None,
            "autoWrite": _pick(
                "memory_auto_write", "VIBE_MEMORY_AUTO_WRITE", cfg.memory_auto_write
            ),
            "globalEnabled": _pick(
                "memory_global_enabled",
                "VIBE_MEMORY_GLOBAL",
                cfg.memory_global_enabled,
            ),
            "projectEnabled": _pick(
                "memory_project_enabled",
                "VIBE_MEMORY_PROJECT",
                cfg.memory_project_enabled,
            ),
            "envLocked": bool(
                (os.environ.get("VIBE_MEMORY_AUTO_WRITE") or "").strip()
            ),
            "globalEnvLocked": bool(
                (os.environ.get("VIBE_MEMORY_GLOBAL") or "").strip()
            ),
            "projectEnvLocked": bool(
                (os.environ.get("VIBE_MEMORY_PROJECT") or "").strip()
            ),
            "scopes": ["user", "agent", "project"],
        }

    def set_memory_settings(
        self,
        *,
        auto_write: Any = None,
        global_enabled: Any = None,
        project_enabled: Any = None,
    ) -> dict[str, Any]:
        """`POST /api/memories/settings`：切换自动写入 / 全局记忆 / 项目记忆。

        只改显式传入（非 None）的字段；每个开关由对应环境变量独立锁定。
        自动写入只控制 `remember` 工具注册；项目记忆关 → `remember` 拒绝写入
        且 project/agent 记忆不注入；全局记忆关 → user 记忆不注入。
        界面手工增改删始终可用。
        """
        updates: dict[str, bool] = {}
        for key, env, value in (
            ("memory_auto_write", "VIBE_MEMORY_AUTO_WRITE", auto_write),
            ("memory_global_enabled", "VIBE_MEMORY_GLOBAL", global_enabled),
            ("memory_project_enabled", "VIBE_MEMORY_PROJECT", project_enabled),
        ):
            if value is None:
                continue
            if not isinstance(value, bool):
                raise ValueError(f"{key} 必须是布尔值")
            if (os.environ.get(env) or "").strip():
                raise ValueError(f"{key} 由环境变量 {env} 锁定，无法在界面修改")
            updates[key] = value
        if not updates:
            raise ValueError("没有需要修改的设置项")
        from .settings import save_settings

        save_settings(updates)
        self.agent.config = replace(self.agent.config, **updates)
        # remember 门控读的是 ToolContext 快照 —— 热同步。
        ctx = getattr(self.agent, "ctx", None)
        if ctx is not None and "memory_project_enabled" in updates:
            ctx.memory_project_enabled = updates["memory_project_enabled"]
        self.agent.audit.record(
            "memory.settings",
            **{
                {
                    "memory_auto_write": "auto_write",
                    "memory_global_enabled": "global_enabled",
                    "memory_project_enabled": "project_enabled",
                }[key]: value
                for key, value in updates.items()
            },
        )
        return {"ok": True, **self.memory_settings()}

    def memory_overview(self) -> dict[str, Any]:
        """`GET /api/memories/overview`：Qoder 式卡片概览（跨工作区只读聚合）。

        返回 `{enabled, settings, global:{count,updatedAt},
        projects:[{key,name,count,updatedAt}]}`。面板据此渲染
        「全局记忆」一张卡 + 每个工作区一张「项目记忆」卡。
        """
        settings = self.memory_settings()
        if self.memory is None:
            return {
                **settings,
                "global": {"count": 0, "updatedAt": ""},
                "projects": [],
            }
        summary = self.memory.group_summary()
        return {**settings, **summary}

    def memory_entries(self, project_key: str | None) -> dict[str, Any]:
        """`GET /api/memories/entries`：展开卡片看条目（管理面，跨工作区）。

        `project_key=None` → 全局记忆（scope='user'）；否则 → 该工作区的
        project / agent 条目。与注入/search 的隔离口径不同：这里是给用户
        管理用的，必须能看到所有项目的卡。
        """
        if self.memory is None:
            raise ValueError("记忆功能未启用（VIBE_MEMORY=0）")
        records = self.memory.admin_list(project_key)
        return {
            "project": "" if project_key is None else str(project_key),
            "items": [record.to_dict() for record in records],
        }

    # ------------------------------------------------------- 对话固化为 Skill（M36-A）
    def _skills_root(self):
        """技能落点绝对路径（相对工作区，默认 `.vibe/skills`，与 loader 同一口径）。"""
        from pathlib import Path

        return Path(self.agent.config.workspace) / self.agent.config.skills_dir

    def skill_draft(self) -> dict[str, Any]:
        """`POST /api/skills/draft`：把当前会话整段蒸馏成 SKILL.md 草稿（不落盘）。

        「用户本人动作」：不走审批浮层、不写工作区源码，只调一次模型做提炼。
        审计只记轮数与长度指纹，正文不入审计（ADR-006）。
        """
        from ..skill.capture import build_distill_prompt, parse_skill_draft

        messages = getattr(self.agent, "messages", None) or []
        turns = [
            f"{'用户' if m.get('role') == 'user' else '助手'}：{m.get('content')}"
            for m in messages
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
        ]
        if not turns:
            raise ValueError("当前会话没有可固化的内容")
        client = getattr(self.agent, "client", None)
        if client is None:
            raise ValueError("模型客户端未就绪，无法生成 Skill 草稿")
        transcript = "\n\n".join(turns)
        prompt = build_distill_prompt(transcript)
        response = client.chat(
            [{"role": "user", "content": prompt}], temperature=0.0
        )
        draft = parse_skill_draft(clean_completion_text(response.content or ""))
        if not draft["body"]:
            raise ValueError("模型未能生成可用的技能正文，请重试或手动编辑")
        self.agent.audit.record(
            "skill.draft", turns=len(turns), chars=len(transcript),
            digest=digest(draft["body"]),
        )
        return {"ok": True, "draft": draft}

    def skill_save(
        self, name: str, description: str, body: str, *, overwrite: bool = False
    ) -> dict[str, Any]:
        """`POST /api/skills/save`：把编辑定稿的 SKILL.md 写入技能目录。

        只写文件，**不改 `skills_enabled`**（启用与否交给用户在设置里开关）。
        """
        from ..skill.capture import save_skill_file

        item = save_skill_file(
            self._skills_root(), name, description, body, overwrite=bool(overwrite)
        )
        self.agent.audit.record(
            "skill.save", name=item["name"], slug=item["slug"],
            bytes=item["bytes"], digest=digest(str(body)),
        )
        return {"ok": True, "item": item}

    def skill_list(self) -> dict[str, Any]:
        """`GET /api/skills`：列出技能目录下的 SKILL.md（独立于启用态，便于管理）。"""
        from ..skill.capture import list_skill_files

        cfg = self.agent.config
        return {
            "skills": list_skill_files(self._skills_root()),
            "skillsEnabled": bool(cfg.skills_enabled),
            "dir": str(cfg.skills_dir),
        }

    def skill_delete(self, name: str) -> dict[str, Any]:
        """`POST /api/skills/delete`：按名删除一个已固化技能。"""
        from ..skill.capture import delete_skill_file

        removed = delete_skill_file(self._skills_root(), str(name or ""))
        self.agent.audit.record("skill.delete", name=str(name or ""), removed=bool(removed))
        return {"ok": True, "removed": bool(removed)}

    def reload_skills(self) -> None:
        """按当前配置重扫技能目录，热更新 `agent.skills`（启用开关切换后调用）。

        与 `_load_skills` 同一纪律：`skills_enabled=False` 时返回空，提示词逐字节不变。
        """
        from ..loop import Agent

        self.agent.skills, self.agent._skill_warnings = Agent._load_skills(
            self.agent.config
        )

    # ------------------------------------------------------- 办公生态连接器（M35-F）
    def connector_state(self) -> dict[str, Any]:
        """连接器只读状态：是否启用、是否已配置、webhook 主机名。

        **绝不回全 URL** —— webhook 里带着机器人 token，回显等于把密钥送到
        每一个能看到设置面板的地方。主机名足够让用户确认「配的是哪家」。
        """
        cfg = self.agent.config
        if not cfg.connector_enabled:
            return {"enabled": False, "webhookSet": False, "webhookHost": ""}
        from .settings import (
            effective_connector_provider,
            effective_connector_webhook,
            load_settings,
        )

        settings = load_settings()
        webhook = effective_connector_webhook(settings)
        from ..connector import webhook_host

        return {
            "enabled": True,
            "webhookSet": bool(webhook),
            "webhookHost": webhook_host(webhook) if webhook else "",
            "provider": effective_connector_provider(settings),
            # 环境变量优先级最高；界面据此置灰，写入由 server 返回 400。
            "providerLocked": bool(
                str(os.environ.get("VIBE_CONNECTOR_PROVIDER") or "").strip()
            ),
        }

    def connector_notify(
        self,
        kind: str,
        title: str,
        link: str = "",
        fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """发一条通知（M35-F）。失败绝不抛穿，也绝不影响主流程。

        门控关 → 不 import 发送层、不发网络请求；未配置 webhook → 同样零外联。
        审计只记 kind / ok / reason / chars / host digest，不记 URL 原文与正文。
        """
        cfg = self.agent.config
        if not cfg.connector_enabled:
            return {"ok": False, "disabled": True}
        from .settings import (
            effective_connector_provider,
            effective_connector_webhook,
            load_settings,
        )

        settings = load_settings()
        webhook = effective_connector_webhook(settings)
        if not webhook:
            return {"ok": False, "configured": False}
        provider = effective_connector_provider(settings)
        from ..connector import build_text, send_text, webhook_host

        try:
            text = build_text(
                kind, title, link, fields, max_chars=cfg.connector_max_chars
            )
        except ValueError:
            return {"ok": False, "reason": "bad-kind"}
        ok, reason = send_text(
            webhook, text, timeout=cfg.connector_timeout, provider=provider
        )
        self.agent.audit.record(
            "connector.notify",
            kind=str(kind),
            ok=bool(ok),
            reason=str(reason),
            chars=len(text),
            host=digest(webhook_host(webhook)),
        )
        return {"ok": bool(ok), "reason": str(reason)}

    def connector_test(self) -> dict[str, Any]:
        """`POST /api/connector/test`：发一条测试通知。门控由调用方先行判定。"""
        return self.connector_notify(
            "test", "连接器测试通知", fields={"status": "ok"}
        )

    # ------------------------------------------------------------------ 计划（P2-12）
    def plan_toggle(self, step_id: str, status: str) -> dict[str, Any]:
        """人工标注某一步的状态（G7）：「用户本人动作」，不审批、不写盘，但记审计。

        运行中**不** 409 —— 只是改内存里的一个状态，不与写盘路径争用；
        Agent 跑着时手动更正某一步，恰恰是这个功能最有用的时刻（见 protocol.py）。
        """
        status = (status or "").strip().lower()
        if status not in PLAN_STATUSES:
            raise ValueError(
                f"status 非法：{status!r}。可选值：{'/'.join(PLAN_STATUSES)}"
            )
        step_id = (step_id or "").strip()
        if not step_id:
            raise ValueError("缺少 id 参数")
        with self._lock:
            snapshot = self.agent.set_plan_step(step_id, status)
        if snapshot is None:
            raise ValueError(f"计划中没有 id={step_id!r} 的步骤")
        # 审计只记元数据（ADR-006）：id 是短标识、状态是枚举、条数是计数
        self.agent.audit.record(
            "plan.toggle",
            id=step_id,
            status=status,
            steps_count=len(snapshot["steps"]),
            revision=snapshot["revision"],
        )
        spec = self._spec_plan_summary()
        payload = {
            "runId": self.run_id,
            "steps": snapshot["steps"],
            "revision": snapshot["revision"],
        }
        # 只有开启且存在已确认 spec 时才出现这个键：关闭态 payload 逐字节不变。
        if spec is not None:
            payload["spec"] = spec
        self.bus.publish(P.event(P.RUN_PLAN, **payload))
        result = {
            "ok": True,
            "id": step_id,
            "status": status,
            "steps": snapshot["steps"],
            "revision": snapshot["revision"],
        }
        if spec is not None:
            result["spec"] = spec
        return result

    # ------------------------------------------------------------------ 测试树（K/P2-14）
    def tests_tree(self, refresh: bool = False) -> dict[str, Any]:
        """`GET /api/tests`：收集用例（树）。缺省用缓存，`refresh=1` 强制重收。

        收集要起一次子进程（`pytest --collect-only`），面板刷新时不该每次都付这份
        成本；缓存只在显式刷新时失效 —— 没有 TTL 这种会「莫名变旧」的隐式状态。
        未配置 `test_command` 时 runner 直接返回 `configured=false`（不起子进程）。
        """
        cfg = self.agent.config
        with self._tests_lock:
            if refresh or self._tests_cache is None:
                self._tests_cache = collect_tests(
                    command=cfg.test_command,
                    collect_args=cfg.test_collect_args,
                    workspace=cfg.workspace,
                    guard=self.agent.commands,
                )
            return self._tests_cache.to_dict()

    def tests_run(self, node_ids: list[str]) -> dict[str, Any]:
        """`POST /api/tests/run`：跑指定用例（空 = 全部），结果走 SSE。

        运行中**允许**（不与写盘争用，Agent 跑着时也能点）；但**同一时刻只跑一批**
        —— 两个 pytest 在同一个工作区里并发跑会互相踩 junit 报告与临时文件。
        前端回传的 node id 必须落在已收集的集合里：它是 argv 的一部分，
        放任意字符串进来等于给 pytest 传任意开关（argv 注入）。
        """
        cfg = self.agent.config
        if not (cfg.test_command or "").strip():
            raise ValueError("未配置测试命令（可通过 VIBE_TEST_COMMAND 或 VIBE.md 的 test: 行设置）")

        tree = self.tests_tree()
        known = {case["nodeId"] for case in tree.get("cases", [])}
        requested: list[str] = []
        for raw in node_ids or []:
            node = str(raw).strip()
            if not node:
                continue
            if node not in known:
                raise ValueError(f"未知用例：{node}")
            requested.append(node)

        if not self._tests_run_lock.acquire(blocking=False):
            raise BusyError("已有测试正在运行，请等它结束再点")
        try:
            self._tests_seq += 1
            run_id = f"test_{self._tests_seq}"
            thread = threading.Thread(
                target=self._run_tests, args=(run_id, requested), daemon=True
            )
            self._tests_thread = thread
            thread.start()
        except Exception:  # noqa: BLE001 — 起线程失败不能把锁留在手里
            self._tests_run_lock.release()
            raise
        return {"runId": run_id}

    def _run_tests(self, run_id: str, node_ids: list[str]) -> None:
        """后台跑一批测试：事件 + 审计 + 最近结果，最后**务必**释放运行锁。"""
        cfg = self.agent.config
        try:
            self.bus.publish(
                P.event(
                    P.TEST_STARTED,
                    runId=run_id,
                    total=len(node_ids),
                    nodeIds=list(node_ids),
                )
            )
            try:
                result = run_tests(
                    command=cfg.test_command,
                    node_ids=node_ids,
                    workspace=cfg.workspace,
                    guard=self.agent.commands,
                )
            except Exception as exc:  # noqa: BLE001 — 跑测试的意外不该掀掉会话
                result = {
                    "configured": True, "results": [],
                    "total": 0, "passed": 0, "failed": 0, "skipped": 0,
                    "ms": 0, "exitCode": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                }

            failures = [
                {
                    "nodeId": item["nodeId"],
                    "file": item["failureFile"],
                    "line": item["failureLine"],
                    "head": item["messageHead"],
                }
                for item in result["results"]
                if item["status"] in ("failed", "error")
            ]
            first = failures[0] if failures else {}
            # 审计只记计数与首个失败的位置（路径/行号属元数据，ADR-006）；
            # 失败正文（messageHead）只留本机。
            self.agent.audit.record(
                "test.run",
                scope="subset" if node_ids else "all",
                requested=len(node_ids) if node_ids else int(result["total"]),
                passed=int(result["passed"]),
                failed=int(result["failed"]),
                skipped=int(result["skipped"]),
                ms=int(result["ms"]),
                file=str(first.get("file") or ""),
                line=int(first.get("line") or 0),
            )
            with self._lock:
                self._tests_last = {
                    "runId": run_id,
                    "nodeIds": list(node_ids),
                    "result": {**result, "failures": failures},
                }
            self.bus.publish(
                P.event(
                    P.TEST_FINISHED,
                    runId=run_id,
                    total=int(result["total"]),
                    passed=int(result["passed"]),
                    failed=int(result["failed"]),
                    skipped=int(result["skipped"]),
                    ms=int(result["ms"]),
                    failures=failures,
                    error=result.get("error", ""),
                )
            )
        finally:
            self._tests_run_lock.release()

    def tests_last(self) -> dict[str, Any]:
        """`GET /api/tests/last`：最近一次跑测试的结果（内存态，不落盘）。"""
        configured = bool((self.agent.config.test_command or "").strip())
        with self._lock:
            last = copy.deepcopy(self._tests_last)
        if last is None:
            return {"configured": configured, "runId": "", "result": None}
        return {"configured": configured, **last}

    # ------------------------------------------------------------------ 检查点（B1）
    def checkpoints(self) -> list[dict[str, Any]]:
        """检查点列表（摘要，不含正文）。"""
        return [cp.to_api() for cp in self.agent.checkpoints.list_checkpoints()]

    def restore_checkpoint(self, checkpoint_id: str) -> dict[str, Any]:
        """一键回滚到指定检查点。运行中拒绝；失败信息面向用户。"""
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法回滚，请等任务结束或先中断")
        from ..checkpoint import CheckpointError

        try:
            report = self.agent.checkpoints.restore(checkpoint_id)
        except CheckpointError as exc:
            raise ValueError(str(exc)) from exc  # server 层转 400
        note = f"已回滚到检查点 {checkpoint_id}：{report.summary()}。"
        if report.redo_id:
            note += f"回滚本身已留检查点（{report.redo_id}），可再次回滚撤销。"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "id": checkpoint_id,
            "restored": report.restored,
            "deleted": report.deleted,
            "unchanged": len(report.unchanged),
            "redoId": report.redo_id,
            "notice": note,
        }

    def rollback(self, user_seq: Any) -> dict[str, Any]:
        """逐条回退（P3）：「回到这条提问被发送之前」。

        三件事一起做：**本地/远端文件**回到这一轮之前、**对话**删掉这条提问及其
        之后的全部消息、然后重建 Agent。顺序刻意是「先校验 → 再写文件 → 再删消息」：
        任何一步失败都不会出现「文件回了一半、对话已经没了」的中间态。

        `user_seq` 是消息表的 seq（界面从 `GET /api/sessions/{id}/messages` 拿），
        检查点 manifest 里的 `userSeq` 是同一套编号 —— 两边靠它对齐。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法回退，请等任务结束或先中断")
        if self.store is None:
            raise ValueError("会话未持久化，无法逐条回退")
        try:
            seq = int(user_seq)
        except (TypeError, ValueError) as exc:
            raise ValueError("userSeq 必须是整数") from exc
        if seq <= 0:
            raise ValueError("userSeq 必须是正整数")

        sid = self.config.session_id
        messages = self.store.get_messages(sid, with_seq=True)
        target = next((m for m in messages if m.get("seq") == seq), None)
        if target is None:
            raise ValueError("这条提问已不存在（可能刚被回退过，请刷新页面）")
        if target.get("role") != "user":
            raise ValueError("只能回退到用户提问之前（该消息不是用户消息）")
        # 剩余消息必须先成组校验：孤立 tool 消息会让上游直接拒绝整个序列；
        # 一旦截断完才发现，对话已经删了 —— 所以校验必须在任何写入之前。
        remaining = [m for m in messages if m["seq"] < seq]
        for m in remaining:
            m.pop("seq", None)  # seq 只服务界面，不能跟着消息发给模型
        error = validate_message_group(remaining)
        if error:
            raise ValueError(f"回退后消息不成组，已中止：{error}")

        # ① 本地文件：manifest.userSeq 与这条提问**精确相等**的 kind=run 检查点。
        # 没有 = 本轮没改过文件（或检查点已被淘汰），对话照常回退。
        checkpoints = [
            cp for cp in self.agent.checkpoints.list_checkpoints() if cp.kind == "run"
        ]
        local = next((cp for cp in checkpoints if cp.user_seq == seq), None)
        restored: list[str] = []
        deleted: list[str] = []
        unchanged = 0
        redo_id = ""
        summary = ""
        checkpoint_id = ""
        if local is not None:
            from ..checkpoint import CheckpointError

            try:
                report = self.agent.checkpoints.restore(local.id)
            except CheckpointError as exc:
                # 文件回退失败即整体中止：此刻消息一条都没删，用户可以直接重试
                raise ValueError(f"文件回退失败，未做任何改动：{exc}") from exc
            restored = list(report.restored)
            deleted = list(report.deleted)
            unchanged = len(report.unchanged)
            redo_id = report.redo_id
            summary = report.summary()
            checkpoint_id = local.id

        # ② 远端轮次恢复（P4）：同一轮用同一个检查点 id，见 remote 通路。
        remote = self._rollback_remote(checkpoint_id, seq)
        restored.extend(remote.get("restored") or [])
        deleted.extend(remote.get("deleted") or [])

        # ③ 会话截断。对话不可恢复 —— 先把条数与首末 seq 写进审计再删。
        removed = self.store.truncate_from(sid, seq)
        if removed:
            self.agent.audit.record(
                "rollback.truncate",
                count=removed,
                first_seq=seq,
                last_seq=int(messages[-1]["seq"]) if messages else seq,
                checkpoint_id=checkpoint_id,
                restored=len(restored),
                deleted=len(deleted),
            )

        # ④ 重建 Agent：与「恢复历史会话」同一套，Agent.messages 与库重新对齐
        after = self.store.get_messages(sid)
        self.resume(after, session_id=sid)

        if local is None:
            expired = any(cp.user_seq > seq for cp in checkpoints)
            note = f"已回退对话（删除 {removed} 条消息）。"
            note += (
                "没有找到本轮的检查点：本轮可能没有文件改动，"
                "或该轮检查点已被淘汰（仅保留最近 10 轮）。"
                if expired
                else "本轮没有文件改动，只回退了对话。"
            )
        else:
            note = f"已回退到这条提问之前：{summary}；删除 {removed} 条消息（不可恢复）。"
            if redo_id:
                note += f"文件回退可撤销（检查点 {redo_id}）。"
        # 远端与本地合成一句话：用户只点了一次「回退」，不该看到两套结论。
        r_restored = len(remote.get("restored") or [])
        r_deleted = len(remote.get("deleted") or [])
        if r_restored or r_deleted:
            note += f" 远端：恢复 {r_restored} 个、删除 {r_deleted} 个文件。"
        r_skipped = len(remote.get("skipped") or [])
        if r_skipped:
            note += f" 远端跳过 {r_skipped} 个文件（未强行覆盖）。"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "userSeq": seq,
            "restored": restored,
            "deleted": deleted,
            "unchanged": unchanged,
            "redoId": redo_id,
            "checkpointId": checkpoint_id,
            "truncated": removed,
            # 界面按这份重铺（带 seq，可再次点击回退）
            "messages": self.store.get_messages(sid, with_seq=True),
            "remote": remote,
            "notice": note,
        }

    def _rollback_remote(self, checkpoint_id: str, user_seq: int) -> dict[str, Any]:
        """远端轮次文件回退（P4）：远端未启用 / 本轮没有远端改动时原样返回空。

        真正的远端恢复由 remote 工作区的轮次 manifest 驱动（见
        `tools/remote.py::restore_turn`）；这里只做「有就调、没有就当空」的合成，
        保证本地与远端是**一条 UX**。
        """
        empty: dict[str, Any] = {
            "restored": [],
            "deleted": [],
            "skipped": [],
            "connection": "",
            "redoId": "",
        }
        if not checkpoint_id:
            return empty
        impl = self._remote_rollback_impl
        try:
            result = impl(checkpoint_id, user_seq)
        except Exception as exc:  # noqa: BLE001 — 远端失败不吞掉本地回退，但要如实报告
            empty["skipped"] = [{"path": "", "reason": f"远端回退失败：{exc}"}]
            return empty
        # 本地与远端可能撞名（两边的 src/app.py），加 remote:<连接>: 前缀区分
        conn = str(result.get("connection") or "")
        merged: dict[str, Any] = {**empty, **result}
        if conn:
            merged["restored"] = [f"remote:{conn}:{p}" for p in result.get("restored") or []]
            merged["deleted"] = [f"remote:{conn}:{p}" for p in result.get("deleted") or []]
        return merged

    def _remote_rollback_impl(
        self, checkpoint_id: str, user_seq: int
    ) -> dict[str, Any]:
        """`POST /api/rollback` 的远端臂：没有远端留底就当这一轮没碰过远端。"""
        empty: dict[str, Any] = {
            "restored": [],
            "deleted": [],
            "skipped": [],
            "connection": "",
            "redoId": "",
        }
        if not self.agent.config.remote_enabled:
            return empty
        # 先探测是否存在这一轮的 manifest：没有就安静返回空，
        # 不能把「本轮没改远端」误报成「远端回退失败」。
        if locate_remote_turn(self.agent.ctx, checkpoint_id) is None:
            return empty
        return restore_turn(self.agent.ctx, checkpoint_id)

    # ------------------------------------------------------------------ Git（B3/B4/B5）
    # 全部是「用户本人在 Git 面板上点」的动作（ADR-028：Git 写操作 = 用户本人
    # 动作），与 Agent 通道彻底隔离：不给 Agent 加任何 git 写工具，也不进审批
    # 浮层。固定 argv + shell=False + scrub_env 的纪律由 gitinfo 统一保证。
    # 破坏性动作（discard）强制前置检查点，误丢的工作可从检查点面板找回。
    def _git_root(self) -> Path:
        return self.agent.config.workspace

    def _git_guard_idle(self, action: str) -> None:
        """Git 写操作与编辑面同口径：任务执行中一律 409，避免与 Agent 写盘争用。"""
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError(f"任务执行中，无法{action}，请等任务结束或先中断")

    def _git_rel_paths(self, raw_paths: Any) -> list[str]:
        """把前端给的相对路径逐个过 PathGuard 写校验。

        越界 / 敏感 / `.vibe` 内一律抛 `SandboxViolation`（调用方转 400）——
        与 `check_write` 同一口径，杜绝「借 git 动作绕过写保护」。
        """
        if raw_paths is None:
            return []
        if not isinstance(raw_paths, list):
            raise ValueError("paths 必须是数组")
        paths = self.agent.paths
        out: list[str] = []
        for raw in raw_paths:
            text = str(raw or "").strip()
            if not text:
                continue
            out.append(paths.relative(paths.check_write(text)))
        return out

    @staticmethod
    def _git_paths_digest(rels: list[str]) -> str:
        # 批量路径只上传「条数 + 指纹」（ADR-006）：路径本身可能含业务名词。
        return digest("\n".join(sorted(rels)))

    def git_stage(self, paths: Any = None, all: bool = False) -> dict[str, Any]:
        self._git_guard_idle("暂存改动")
        rels = self._git_rel_paths(paths)
        result = gitinfo.stage(self._git_root(), rels, all=bool(all))
        self.agent.audit.record(
            "git.stage", count=len(rels), paths_digest=self._git_paths_digest(rels)
        )
        return result

    def git_unstage(self, paths: Any = None, all: bool = False) -> dict[str, Any]:
        self._git_guard_idle("取消暂存")
        rels = self._git_rel_paths(paths)
        result = gitinfo.unstage(self._git_root(), rels, all=bool(all))
        self.agent.audit.record(
            "git.unstage", count=len(rels), paths_digest=self._git_paths_digest(rels)
        )
        return result

    def git_discard(self, paths: Any = None) -> dict[str, Any]:
        """放弃改动（破坏性）：**先落检查点再执行**（B5）。

        检查点快照失败必须让本次 discard 失败 —— 「不能回滚的破坏性动作宁可不
        发生」（与审批闸门 / 检查点写入同一失效安全哲学）。
        """
        self._git_guard_idle("放弃改动")
        rels = self._git_rel_paths(paths)
        if not rels:
            raise ValueError("paths 不能为空")

        paths_guard = self.agent.paths
        self.agent.checkpoints.begin()
        for rel in rels:
            self.agent.ctx.snapshot_before(paths_guard.check_write(rel), rel)
        result = gitinfo.discard(self._git_root(), rels)
        info = self.agent.checkpoints.commit(prompt_digest=self._git_paths_digest(rels))
        checkpoint_id = info.id if info is not None else ""
        self.agent.audit.record(
            "git.discard",
            count=len(rels),
            paths_digest=self._git_paths_digest(rels),
            checkpoint_id=checkpoint_id,
        )
        if result.get("ok"):
            note = f"已放弃 {len(rels)} 个文件的改动（检查点 {checkpoint_id or '无'}，可回滚）"
            self._record_notice(note)
            self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {**result, "checkpointId": checkpoint_id}

    def git_commit(self, message: str) -> dict[str, Any]:
        self._git_guard_idle("提交")
        text = str(message or "")
        if not text.strip():
            raise ValueError("提交信息不能为空")
        # message 是用户手打的，可能在描述里复述敏感细节 —— 本地存原文、上传只留指纹
        result = gitinfo.commit(self._git_root(), text)
        self.agent.audit.record(
            "git.commit", message=text, oid=str(result.get("oid") or "")
        )
        return result

    def git_push(self) -> dict[str, Any]:
        self._git_guard_idle("推送")
        root = self._git_root()
        state = gitinfo.status(root)
        result = gitinfo.push(root)
        # 远端错误文本（stderr 首行）可能引述带凭据的远端 URL —— 与 web 工具同口径，
        # 本地存原文、上传只留指纹（ADR-006）。
        self.agent.audit.record(
            "git.push",
            remote=str(state.get("upstream") or ""),
            branch=str(state.get("branch") or ""),
            ok=bool(result.get("ok")),
            reason=str(result.get("reason") or ""),
        )
        return result

    def git_pull(self) -> dict[str, Any]:
        self._git_guard_idle("拉取")
        root = self._git_root()
        state = gitinfo.status(root)
        result = gitinfo.pull_ff(root)
        self.agent.audit.record(
            "git.pull",
            remote=str(state.get("upstream") or ""),
            branch=str(state.get("branch") or ""),
            ok=bool(result.get("ok")),
            reason=str(result.get("reason") or ""),
        )
        return result

    def git_branch(self, name: str, action: str) -> dict[str, Any]:
        self._git_guard_idle("切换分支")
        text = str(name or "").strip()
        act = str(action or "").strip().lower()
        if act == "create":
            result = gitinfo.branch_create(self._git_root(), text)
        elif act == "switch":
            result = gitinfo.branch_switch(self._git_root(), text)
        else:
            raise ValueError("action 只能是 create 或 switch")
        self.agent.audit.record("git.branch", name=text, action=act)
        return result

    # ---------------------------------------------------------- Git 只读：冲突 / 历史 / 详情（M21）
    def git_conflict_detail(self, path: str) -> dict[str, Any]:
        """读一个冲突文件的三方内容与块结构。只读，不写审计、不落盘。"""
        text = str(path or "").strip()
        if not text:
            raise ValueError("path 不能为空")
        paths = self.agent.paths
        rel = paths.relative(paths.check_read(text))
        root = self._git_root()
        if rel not in gitinfo.unmerged(root):
            raise ValueError(f"{rel} 当前不在冲突状态")
        return gitinfo.conflict_detail(
            root, rel, max_chars=self.agent.config.git_conflict_chars
        )

    def git_history(
        self,
        limit: Any = None,
        skip: Any = 0,
        path: Any = None,
        ref: Any = "HEAD",
    ) -> dict[str, Any]:
        """提交列表。只读；limit 默认取 config，并夹在 1..500。"""
        try:
            size = (
                int(limit)
                if limit not in (None, "")
                else self.agent.config.git_history_limit
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("limit 必须是整数") from exc
        try:
            start = int(skip or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("skip 必须是整数") from exc
        if start < 0:
            raise ValueError("skip 不能为负数")

        rel: str | None = None
        if path not in (None, ""):
            paths = self.agent.paths
            rel = paths.relative(paths.check_read(str(path)))
        revision = str(ref or "HEAD").strip() or "HEAD"
        if not gitinfo.valid_revision(revision):
            raise ValueError(f"修订号非法：{revision!r}")
        return gitinfo.history(
            self._git_root(), limit=size, skip=start, path=rel, ref=revision
        )

    def git_show(self, ref: Any) -> dict[str, Any]:
        """单次提交详情。只读；补丁按 config.git_commit_chars 截断。"""
        revision = str(ref or "").strip() or "HEAD"
        if not gitinfo.valid_revision(revision):
            raise ValueError(f"修订号非法：{revision!r}")
        return gitinfo.show(
            self._git_root(), revision, max_chars=self.agent.config.git_commit_chars
        )

    # ---------------------------------------------------------- Git 只读：历史深挖（M22）
    def git_blame(self, path: Any, ref: Any = "HEAD") -> dict[str, Any]:
        """整文件逐行归属。只读；输出按 config.git_blame_chars 截断。"""
        text = str(path or "").strip()
        if not text:
            raise ValueError("path 不能为空")
        paths = self.agent.paths
        rel = paths.relative(paths.check_read(text))
        revision = str(ref or "HEAD").strip() or "HEAD"
        if not gitinfo.valid_revision(revision):
            raise ValueError(f"修订号非法：{revision!r}")
        return gitinfo.blame(
            self._git_root(),
            rel,
            ref=revision,
            max_chars=self.agent.config.git_blame_chars,
        )

    def git_file_history(
        self,
        path: Any,
        limit: Any = None,
        skip: Any = 0,
        ref: Any = "HEAD",
    ) -> dict[str, Any]:
        """单文件提交历史（追改名）。只读；limit 默认取 config，并夹在 1..500。"""
        text = str(path or "").strip()
        if not text:
            raise ValueError("path 不能为空")
        paths = self.agent.paths
        rel = paths.relative(paths.check_read(text))
        try:
            size = (
                int(limit)
                if limit not in (None, "")
                else self.agent.config.git_history_limit
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("limit 必须是整数") from exc
        try:
            start = int(skip or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("skip 必须是整数") from exc
        if start < 0:
            raise ValueError("skip 不能为负数")
        revision = str(ref or "HEAD").strip() or "HEAD"
        if not gitinfo.valid_revision(revision):
            raise ValueError(f"修订号非法：{revision!r}")
        return gitinfo.file_history(
            self._git_root(), rel, limit=size, skip=start, ref=revision
        )

    def git_compare(self, base: Any, head: Any) -> dict[str, Any]:
        """任意两个修订之间的差异。只读；补丁按 config.git_compare_chars 截断。"""
        base_ref = str(base or "").strip()
        head_ref = str(head or "").strip()
        if not base_ref or not head_ref:
            raise ValueError("base 与 head 都不能为空")
        for label, ref in (("base", base_ref), ("head", head_ref)):
            if not gitinfo.valid_revision(ref):
                raise ValueError(f"{label} 修订号非法：{ref!r}")
        return gitinfo.compare(
            self._git_root(),
            base_ref,
            head_ref,
            max_chars=self.agent.config.git_compare_chars,
        )

    def git_graph(self, limit: Any = None, ref: Any = "HEAD") -> dict[str, Any]:
        """分支拓扑文本图。只读；limit 默认取 config，并夹在 1..500。"""
        try:
            size = (
                int(limit)
                if limit not in (None, "")
                else self.agent.config.git_history_limit
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("limit 必须是整数") from exc
        revision = str(ref or "HEAD").strip() or "HEAD"
        if not gitinfo.valid_revision(revision):
            raise ValueError(f"修订号非法：{revision!r}")
        return gitinfo.graph(self._git_root(), limit=size, ref=revision)

    def _git_conflict_abs(self, path: Any) -> tuple[str, Path]:
        """冲突写路径的统一前置：写校验 + 必须仍在冲突清单里。"""
        text = str(path or "").strip()
        if not text:
            raise ValueError("path 不能为空")
        paths = self.agent.paths
        abs_path = paths.check_write(text)
        rel = paths.relative(abs_path)
        if rel not in gitinfo.unmerged(self._git_root()):
            raise ValueError(f"{rel} 当前不在冲突状态")
        return rel, abs_path

    def git_conflict_resolve(self, path: Any, choices: Any) -> dict[str, Any]:
        """逐块重组冲突并暂存。

        安全边界（ADR-050）：只处理冲突文件；服务端重新读取工作区标记后重组，
        **绝不接收前端回传的正文**；覆盖前由事务快照落检查点，失败可回滚。
        """
        self._git_guard_idle("解决冲突")
        rel, abs_path = self._git_conflict_abs(path)
        root = self._git_root()
        detail = gitinfo.conflict_detail(
            root, rel, max_chars=self.agent.config.git_conflict_chars
        )
        if not detail.get("available"):
            return detail
        if not detail.get("solvable"):
            raise ValueError(detail.get("reason") or "该冲突无法自动解决")

        try:
            with abs_path.open("r", encoding="utf-8", newline="") as handle:
                original = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"读取冲突文件失败：{exc}") from exc

        resolved = gitinfo.resolve_conflict_text(original, choices)
        if not resolved.get("ok"):
            raise ValueError(resolved.get("reason") or "冲突重组失败")
        # EditTransaction 的正文域统一用 \n（TextDoc.load 会把 CRLF 归一化，
        # render() 再按原文件风格还原）。这里必须先把重组结果归一到 \n，
        # 否则 Windows 的 CRLF 会被 render 再替换一次，落成 \r\r\n。
        new_text = str(resolved.get("text") or "")
        new_text = new_text.replace("\r\n", "\n").replace("\r", "\n")
        counts = resolved.get("counts") or {}
        block_total = int(resolved.get("blocks") or 0)
        path_digest = self._git_paths_digest([rel])

        checkpoint_id = ""
        txn = EditTransaction(paths=self.agent.paths, snapshot=self.agent.ctx.snapshot_before)
        txn.add_overwrite(abs_path, new_text, overwrite=True)
        try:
            report = txn.commit()
        except TransactionError as exc:
            self.agent.audit.record(
                "git.conflict.resolve",
                path_digest=path_digest,
                blocks=block_total,
                ours=int(counts.get("ours") or 0),
                theirs=int(counts.get("theirs") or 0),
                both=int(counts.get("both") or 0),
                checkpoint_id="",
                ok=False,
            )
            raise ValueError(f"写入冲突文件失败：{exc}") from exc

        info = self.agent.checkpoints.commit(prompt_digest=path_digest)
        checkpoint_id = info.id if info is not None else ""
        for plan in report.changed:
            if plan.rel_path != rel:
                continue
            self.agent.ctx.record_change(
                path=plan.rel_path, diff=plan.diff, added=plan.added, removed=plan.removed
            )

        staged = gitinfo.stage(root, [rel])
        ok = bool(staged.get("ok"))
        self.agent.audit.record(
            "git.conflict.resolve",
            path_digest=path_digest,
            blocks=block_total,
            ours=int(counts.get("ours") or 0),
            theirs=int(counts.get("theirs") or 0),
            both=int(counts.get("both") or 0),
            checkpoint_id=checkpoint_id,
            ok=ok,
        )
        if not ok:
            return {
                "available": True,
                "ok": False,
                "reason": f"文件已写入，但暂存失败：{staged.get('reason') or '未知原因'}",
                "checkpointId": checkpoint_id,
                "blocks": block_total,
                "counts": counts,
            }

        note = (
            f"已解决 {rel} 的 {block_total} 处冲突并暂存"
            f"（检查点 {checkpoint_id or '无'}，可回滚）"
        )
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "available": True,
            "ok": True,
            "checkpointId": checkpoint_id,
            "blocks": block_total,
            "counts": counts,
        }

    def git_conflict_stage(self, path: Any) -> dict[str, Any]:
        """手动解决后「标记已解决」：仍有冲突标记就拒绝，不替用户猜着删。"""
        self._git_guard_idle("标记已解决")
        rel, abs_path = self._git_conflict_abs(path)
        try:
            with abs_path.open("r", encoding="utf-8", newline="") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"读取冲突文件失败：{exc}") from exc

        markers = gitinfo.markers_left(text)
        path_digest = self._git_paths_digest([rel])
        if markers:
            self.agent.audit.record(
                "git.conflict.stage",
                path_digest=path_digest,
                markers=markers,
                ok=False,
            )
            return {
                "available": True,
                "ok": False,
                "reason": f"文件里还有 {markers} 处冲突标记，请先解决后再标记",
                "markers": markers,
            }

        result = gitinfo.stage(self._git_root(), [rel])
        self.agent.audit.record(
            "git.conflict.stage",
            path_digest=path_digest,
            markers=0,
            ok=bool(result.get("ok")),
        )
        if result.get("ok"):
            note = f"已标记 {rel} 为已解决并暂存"
            self._record_notice(note)
            self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {**result, "markers": 0}

    # ------------------------------------------------------------------ 编辑面（D）
    def _ensure_write_enabled(self) -> None:
        if not self.agent.config.allow_write:
            raise ValueError("写入被禁用（allow_write=false）")

    def complete(
        self,
        path: str,
        prefix: str,
        suffix: str = "",
        max_tokens: int | None = None,
        block: bool = False,
    ) -> dict[str, Any]:
        """内联补全（D5）：直接调模型，**不进 Agent 循环、不动消息历史、不写盘**。

        路径前置校验与「界面能打开的文件」同一口径（`check_read`）—— 越权/敏感
        文件在这里就被拒，补全绝不会把读不到的正文喂给模型。

        与改写/保存不同，这里**不设运行中 409**：补全只产文本，不与 Agent 的写盘
        路径争用，任务跑着时给用户补全反而是想要的行为。

        增强（D3+）三件事：

        - **上下文窗口截断**：只把光标附近 `completion_prefix_chars` /
          `completion_suffix_chars` 个字符喂给模型，大文件不再整份上送（行对齐）。
        - **token 上限回退**：调用方没给 `max_tokens` 时用 `cfg.completion_max_tokens`，
          `VIBE_COMPLETION_MAX_TOKENS` 因此真正生效。
        - **请求去重缓存**：相同（路径 + 截断后上下文 + 上限 + FIM 开关）在 TTL 内
          直接复用，不重复调模型；缓存只在内存、随会话消亡，绝不落盘。

        ``block`` 只在 ``completion_enhanced`` 开启时生效（M35-E1）：走 chat 提示
        让模型续写最多 ``completion_block_lines`` 行；关闭时该参数被忽略，
        请求与返回值与改造前完全一致。
        """
        cfg = self.agent.config
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_read(path)  # 越权 → SandboxViolation → 403
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")

        rel = paths.relative(abs_path)
        # 截断：只把光标附近上下文发出去（前端也会先截一道，这里是权威口径）
        prefix, suffix, truncated = window_completion_context(
            prefix,
            suffix,
            prefix_chars=cfg.completion_prefix_chars,
            suffix_chars=cfg.completion_suffix_chars,
        )
        limit = max_tokens if (max_tokens and max_tokens > 0) else cfg.completion_max_tokens
        enhance_block = bool(block) and cfg.completion_enhanced
        block_lines = cfg.completion_block_lines if enhance_block else 0

        key = _completion_cache_key(
            rel,
            prefix,
            suffix,
            limit,
            cfg.fim_enabled,
            mode=f"block:{block_lines}" if enhance_block else "",
        )
        cached = self._completion_cache_get(key)
        if cached is not None:
            return cached

        client = self.agent.client
        if enhance_block:
            # 块补全固定走 chat 提示：FIM 端点没有「多行续写」这种指令形态。
            response = client.chat(
                [
                    {
                        "role": "user",
                        "content": build_completion_prompt(prefix, suffix, block_lines),
                    }
                ],
                temperature=0.0,
            )
            text, backend = clean_completion_text(response.content or ""), "chat"
            text = _clip_completion_lines(text, block_lines)
        else:
            complete_fn = getattr(client, "complete", None)
            if callable(complete_fn):
                text, backend = complete_fn(prefix, suffix, limit, fim=cfg.fim_enabled)
            else:
                # 客户端没有 complete（治理网关等）：退化为一次 chat，行为一致
                response = client.chat(
                    [{"role": "user", "content": build_completion_prompt(prefix, suffix)}],
                    temperature=0.0,
                )
                text, backend = clean_completion_text(response.content or ""), "chat"

        self.agent.audit.record(
            "edit.complete",
            path=rel,
            prefix_digest=digest(prefix),
            suffix_digest=digest(suffix),
            chars=len(text),
            backend=backend,
            # 补全正文不入审计（ADR-006）：只留指纹与长度
        )
        payload: dict[str, Any] = {
            "text": text,
            "backend": backend,
            "path": rel,
            "chars": len(text),
            "truncated": truncated,
            "cached": False,
        }
        if enhance_block:
            payload["mode"] = "block"
            payload["lines"] = (text.count("\n") + 1) if text else 0
        self._completion_cache_put(key, payload)
        return payload

    def _completion_cache_get(self, key: str) -> dict[str, Any] | None:
        """取缓存；过期视为未命中。命中标记 `cached=true`（只进响应、不进审计）。"""
        with self._lock:
            hit = self._completions.get(key)
        if hit is None or time.monotonic() - hit[0] > COMPLETION_CACHE_TTL:
            return None
        payload = dict(hit[1])
        payload["cached"] = True
        return payload

    def _completion_cache_put(self, key: str, payload: dict[str, Any]) -> None:
        """写缓存并在超出上限时淘汰最旧条目（补全不必 LRU 那么精细）。"""
        with self._lock:
            self._completions[key] = (time.monotonic(), dict(payload))
            while len(self._completions) > COMPLETION_CACHE_MAX:
                oldest = min(self._completions, key=lambda k: self._completions[k][0])
                self._completions.pop(oldest, None)

    def invalidate_completion_cache(self) -> None:
        """清空补全去重缓存。换模型 / 改补全参数后调用，避免给出过期补全。"""
        with self._lock:
            self._completions.clear()

    def rewrite(
        self,
        path: str,
        start_line: int,
        end_line: int,
        instruction: str,
    ) -> dict[str, Any]:
        """行内改写（D8 第一步）：按指令改写选区，**只算不落盘**。

        返回 hunk 列表 + 一个 token；真正的落盘在 `rewrite_apply`，且必须带回这个
        token —— 服务端按 token 取**自己缓存**的改写结果，前端回传的 new_text 一律
        不被信任（否则伪造整段内容就能绕过 hunk 的「逐块勾选」语义）。
        """
        instruction = (instruction or "").strip()
        if not instruction:
            raise ValueError("改写指令为空")
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")

        doc = TextDoc.load(abs_path)
        lines = doc.text.split("\n")
        start, end = self._line_range(start_line, end_line, len(lines))
        old_selection = "\n".join(lines[start:end])
        if not old_selection.strip():
            raise ValueError("选区为空，没有可改写的内容")
        if len(old_selection) > MAX_REWRITE_CHARS:
            raise ValueError(
                f"选区过大（{len(old_selection)} 字符，上限 {MAX_REWRITE_CHARS}），请缩小后重试"
            )

        before = "\n".join(lines[max(0, start - REWRITE_CONTEXT_LINES) : start])
        after = "\n".join(lines[end : end + REWRITE_CONTEXT_LINES])
        prompt = build_rewrite_prompt(instruction, old_selection, before=before, after=after)
        response = self.agent.client.chat(
            [{"role": "user", "content": prompt}], temperature=0.0
        )
        new_selection = clean_completion_text(response.content or "")
        new_selection = new_selection.replace("\r\n", "\n").replace("\r", "\n")

        hunks: list[Hunk] = [] if new_selection == old_selection else split_hunks(old_selection, new_selection)
        token = uuid.uuid4().hex[:16]
        rel = paths.relative(abs_path)
        with self._lock:
            self._rewrites[token] = {
                "abs": abs_path,
                "path": rel,
                "start": start,
                "end": end,
                "old_text": doc.text,
                "old_selection": old_selection,
                "hunks": hunks,
            }
        self.agent.audit.record(
            "edit.rewrite.preview",
            path=rel,
            start=start + 1,
            end=end,
            hunks=len(hunks),
            selection_digest=digest(old_selection),
            chars=len(new_selection),
        )
        return {
            "token": token,
            "path": rel,
            "startLine": start + 1,
            "endLine": end,
            "hunks": [hunk.to_api() for hunk in hunks],
            "noChange": not hunks,
        }

    def rewrite_apply(self, token: str, accepted: list[int]) -> dict[str, Any]:
        """行内改写（D8 第二步）：按勾选的 hunk 子集落盘。

        这是「用户本人动作」，因此**不走审批浮层**（ADR-011），但仍受两条边界约束：
        运行中拒绝（409）、落盘前收检查点并写审计。写盘复用 `plan_overwrite` ——
        「勾掉一半」与「整份替换」共享同一套落盘引擎，不新增写盘路径（ADR-004）。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法应用改写，请等任务结束或先中断")
            draft = self._rewrites.get(token)
        if draft is None:
            raise ValueError("改写草稿已失效，请重新生成")

        abs_path: Path = draft["abs"]
        rel: str = draft["path"]
        paths = self.agent.paths
        paths.check_write(rel)  # 切换工作区后 token 失效，这里再兜一层
        if not abs_path.is_file():
            raise StaleFileError("目标文件已不存在，改写已失效")

        current = TextDoc.load(abs_path)
        if current.text != draft["old_text"]:
            raise StaleFileError("文件已被改动，改写已失效，请重新打开后再试")

        accepted_set = {int(i) for i in (accepted or [])}
        new_selection = apply_hunks(draft["old_selection"], draft["hunks"], accepted_set)
        lines = current.text.split("\n")
        merged = lines[: draft["start"]] + new_selection.split("\n") + lines[draft["end"] :]
        new_text = "\n".join(merged)

        applied = len([h for h in draft["hunks"] if h.index in accepted_set])
        if new_text == current.text:
            with self._lock:
                self._rewrites.pop(token, None)
            note = "未选中任何 hunk，文件未改动"
            self._record_notice(note)
            return {"ok": True, "changed": False, "path": rel, "applied": 0, "notice": note}

        plan = plan_overwrite(abs_path, new_text, rel_path=rel)
        self.agent.ctx.snapshot_before(abs_path, rel)
        commit_plan(plan)
        self.agent.ctx.record_change(
            path=rel, diff=plan.diff, added=plan.added, removed=plan.removed
        )
        with self._lock:
            self._rewrites.pop(token, None)
        self.agent.audit.record(
            "edit.rewrite.apply",
            path=rel,
            strategy="hunk-subset",
            applied=applied,
            total=len(draft["hunks"]),
            added=plan.added,
            removed=plan.removed,
        )
        note = f"已应用改写：{rel}（{applied}/{len(draft['hunks'])} 个 hunk，+{plan.added}/-{plan.removed}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": True,
            "path": rel,
            "applied": applied,
            "total": len(draft["hunks"]),
            "added": plan.added,
            "removed": plan.removed,
            "notice": note,
        }

    def save(self, path: str, content: str, expected_digest: str = "") -> dict[str, Any]:
        """编辑模式「保存」（D11）：乐观锁 + 检查点 + 补丁 + 审计。

        `expected_digest` 是文件**打开时**的指纹。磁盘已被改（Agent 落盘、外部
        编辑器、另一次保存）则不匹配 → `StaleFileError`（409），逼用户重载，
        绝不静默覆盖 —— 这正是「编辑面不能污染 Agent 改动」的落点。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法保存，请等任务结束或先中断")
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)

        if expected_digest and file_digest(abs_path) != expected_digest:
            raise StaleFileError(
                "文件已被改动（可能来自 Agent 或外部编辑器），请重新加载后再保存"
            )

        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        plan = plan_overwrite(abs_path, normalized, rel_path=rel)
        if not plan.changed:
            return {
                "ok": True,
                "changed": False,
                "path": rel,
                "digest": file_digest(abs_path),
                "notice": "内容与磁盘一致，无需保存",
            }

        self.agent.ctx.snapshot_before(abs_path, rel)
        commit_plan(plan)
        self.agent.ctx.record_change(
            path=rel, diff=plan.diff, added=plan.added, removed=plan.removed
        )
        self.agent.audit.record(
            "edit.save",
            path=rel,
            strategy="overwrite",
            added=plan.added,
            removed=plan.removed,
            chars=len(normalized),
        )
        note = f"已保存 {rel}（+{plan.added}/-{plan.removed}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": True,
            "path": rel,
            "added": plan.added,
            "removed": plan.removed,
            "digest": file_digest(abs_path),
            "notice": note,
        }

    # ------------------------------------------------------------ 资源管理器文件操作
    def fs_create(self, path: str, kind: str = "file") -> dict[str, Any]:
        """新建文件 / 文件夹（用户本人动作，ADR-011）：检查点 + 审计。

        `path` 是工作区相对路径。父目录必须已经存在 —— 不在界面背后替用户
        递归造一整串目录，免得一个手滑多出一层不该有的目录。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法新建，请等任务结束或先中断")
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("path 不能为空")
        kind = "dir" if str(kind).strip().lower() in ("dir", "folder", "directory") else "file"
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(raw)
        rel = paths.relative(abs_path)
        if abs_path.exists():
            raise ValueError(f"{rel} 已存在")
        if not abs_path.parent.is_dir():
            raise ValueError(f"{rel} 的上级目录不存在")

        self.agent.checkpoints.begin()
        # 先快照（此时文件还不存在，existed=False），回滚才能把新建的删掉。
        self.agent.ctx.snapshot_before(abs_path, rel)
        if kind == "dir":
            abs_path.mkdir()
        else:
            with abs_path.open("x", encoding="utf-8"):
                pass
        info = self.agent.checkpoints.commit(prompt_digest=f"fs.create:{rel}")
        checkpoint_id = info.id if info is not None else ""
        if kind == "file":
            self.agent.ctx.record_change(
                path=rel, diff="", added=0, removed=0, created=True
            )
        self.agent.audit.record("fs.create", path=rel, kind=kind)
        note = f"已新建{'文件夹' if kind == 'dir' else '文件'} {rel}"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {"ok": True, "path": rel, "kind": kind, "checkpointId": checkpoint_id}

    def fs_delete(self, path: str) -> dict[str, Any]:
        """删除文件 / 文件夹（文件夹递归）：**先快照再删**，回滚能拿回内容。

        先收集并校验子树里每个文件（`check_write` 会拦下逃逸符号链接和敏感
        文件），任何一个被拒都整体放弃 —— 不做「删一半」的破坏性动作。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法删除，请等任务结束或先中断")
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("不能删除工作区根目录")
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(raw)
        if abs_path == paths.root.resolve():
            raise ValueError("不能删除工作区根目录")
        if not abs_path.exists():
            raise ValueError(f"{paths.relative(abs_path)} 不存在")
        rel = paths.relative(abs_path)
        is_dir = abs_path.is_dir()

        def _removal(file_abs: Path) -> tuple[str, int]:
            """删除前把正文压成一段「全删」diff；读不了就只记 0 行。"""
            try:
                text = file_abs.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return "", 0
            lines = text.splitlines()
            if len(text) > 200_000:
                return "", len(lines)
            return "\n".join("-" + line for line in lines), len(lines)

        targets: list[tuple[Path, str, str, int]] = []
        if is_dir:
            for child in sorted(abs_path.rglob("*")):
                if not child.is_file():
                    continue
                child_abs = paths.check_write(child)
                child_rel = paths.relative(child_abs)
                diff, removed = _removal(child_abs)
                targets.append((child_abs, child_rel, diff, removed))
        else:
            diff, removed = _removal(abs_path)
            targets.append((abs_path, rel, diff, removed))

        self.agent.checkpoints.begin()
        for file_abs, file_rel, _diff, _removed in targets:
            self.agent.ctx.snapshot_before(file_abs, file_rel)
        if is_dir:
            shutil.rmtree(abs_path)
        else:
            abs_path.unlink()
        info = self.agent.checkpoints.commit(prompt_digest=f"fs.delete:{rel}")
        checkpoint_id = info.id if info is not None else ""
        for _file_abs, file_rel, diff, removed in targets:
            if diff or removed:
                self.agent.ctx.record_change(
                    path=file_rel, diff=diff, added=0, removed=removed
                )
        self.agent.audit.record(
            "fs.delete", path=rel, kind="dir" if is_dir else "file", recursive=is_dir
        )
        note = (
            f"已删除{'文件夹' if is_dir else '文件'} {rel}"
            f"（检查点 {checkpoint_id or '无'}，可回滚）"
        )
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "path": rel,
            "kind": "dir" if is_dir else "file",
            "files": len(targets),
            "checkpointId": checkpoint_id,
        }

    # ------------------------------------------------------------------ 全局搜索替换（M23）
    # 搜索与预览只读、不写审计；应用是「用户本人动作」（ADR-011），
    # 服务端重读工作区重算（ADR-052），一次事务 + 一个检查点落盘。
    def search_text(
        self,
        query: Any,
        glob: Any = "",
        regex: Any = False,
        case_sensitive: Any = False,
        context: Any = 2,
        limit: Any = None,
    ) -> dict[str, Any]:
        """`GET /api/search`：跨文件检索，结果按文件分组。只读。"""
        cfg = self.agent.config
        try:
            size = int(limit) if limit not in (None, "") else cfg.search_max_results
        except (TypeError, ValueError) as exc:
            raise ValueError("limit 必须是整数") from exc
        size = max(1, min(size, 2_000))
        try:
            context_lines = (
                int(context) if context not in (None, "") else cfg.search_context_lines
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("context 必须是整数") from exc
        context_lines = max(0, min(context_lines, 5))
        if self._is_remote_workspace():
            # 远端工作区：同一端点透明换臂（ADR-053）。界面不判断本机/远端。
            from ..remote.search import search_workspace

            result = search_workspace(
                self.remote_sessions().require_workspace(),
                str(query or ""),
                glob=str(glob or ""),
                regex=bool(regex),
                case_sensitive=bool(case_sensitive),
                context_lines=context_lines,
                max_results=size,
            )
        else:
            result = search_core.search_text(
                self.agent.paths.root_resolved,
                str(query or ""),
                glob=str(glob or ""),
                regex=bool(regex),
                case_sensitive=bool(case_sensitive),
                context_lines=context_lines,
                max_results=size,
            )
        if not result.get("ok"):
            raise ValueError(result.get("reason") or "搜索失败")
        return result

    def _search_files(self, files: Any) -> list[str]:
        """校验替换文件清单：非空、去重、不超上限。

        远端工作区必须用**远端的 guard** 校验：本机 `paths` 指向的是锚点目录，
        拿它校验会让 `../` 在锚点里「合法通过」，与远端根毫无关系。
        """
        if not isinstance(files, list):
            raise ValueError("files 必须是数组")
        remote = self._is_remote_workspace()
        workspace = self.remote_sessions().require_workspace() if remote else None
        rels: list[str] = []
        seen: set[str] = set()
        for raw in files:
            text = str(raw or "").strip()
            if not text:
                continue
            if remote and workspace is not None:
                rel = workspace.guard.relative(workspace.guard.check_write(text))
            else:
                rel = self.agent.paths.relative(self.agent.paths.check_write(text))
            if rel in seen:
                continue
            seen.add(rel)
            rels.append(rel)
        if not rels:
            raise ValueError("files 不能为空")
        limit = int(self.agent.config.replace_max_files)
        if len(rels) > limit:
            raise ValueError(
                f"一次最多替换 {limit} 个文件（收到 {len(rels)} 个），请缩小范围后重试"
            )
        return rels

    def search_replace_preview(
        self,
        query: Any,
        replacement: Any,
        files: Any,
        regex: Any = False,
        case_sensitive: Any = False,
    ) -> dict[str, Any]:
        """`POST /api/search/replace/preview`：逐文件算 diff，**不落盘**。"""
        rels = self._search_files(files)
        previews: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total_hits = 0
        if self._is_remote_workspace():
            from ..remote.search import plan_remote_replace

            workspace = self.remote_sessions().require_workspace()
            for rel in rels:
                plan = plan_remote_replace(
                    workspace,
                    rel,
                    str(query or ""),
                    str(replacement or ""),
                    regex=bool(regex),
                    case_sensitive=bool(case_sensitive),
                )
                if not plan.get("ok"):
                    errors.append(
                        {
                            "path": rel,
                            "reason": str(plan.get("reason") or "替换预检失败"),
                        }
                    )
                    continue
                total_hits += int(plan["hits"])
                previews.append(
                    {
                        "path": rel,
                        "hits": int(plan["hits"]),
                        "expectedHits": int(plan["hits"]),
                        "added": int(plan["added"]),
                        "removed": int(plan["removed"]),
                        "diff": str(plan["diff"]),
                    }
                )
            return {
                "ok": not errors,
                "files": previews,
                "totalHits": total_hits,
                "errors": errors,
                "connection": workspace.conn.name,
            }
        root = self.agent.paths.root_resolved
        for rel in rels:
            plan = search_core.plan_replace(
                root,
                rel,
                str(query or ""),
                str(replacement or ""),
                regex=bool(regex),
                case_sensitive=bool(case_sensitive),
            )
            if not plan.get("ok"):
                errors.append({"path": rel, "reason": str(plan.get("reason") or "替换预检失败")})
                continue
            total_hits += int(plan["hits"])
            previews.append(
                {
                    "path": rel,
                    "hits": int(plan["hits"]),
                    "expectedHits": int(plan["hits"]),
                    "added": int(plan["added"]),
                    "removed": int(plan["removed"]),
                    "diff": str(plan["diff"]),
                }
            )
        return {
            "ok": not errors,
            "files": previews,
            "totalHits": total_hits,
            "errors": errors,
        }

    def search_replace_apply(
        self,
        query: Any,
        replacement: Any,
        files: Any,
        expected_hits: Any,
        regex: Any = False,
        case_sensitive: Any = False,
    ) -> dict[str, Any]:
        """`POST /api/search/replace`：重算并核对命中数，单事务落盘。"""
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法批量替换，请等任务结束或先中断")
        self._ensure_write_enabled()
        if not isinstance(expected_hits, Mapping):
            raise ValueError("expectedHits 必须是对象：{相对路径: 命中数}")
        rels = self._search_files(files)
        if self._is_remote_workspace():
            return self._remote_search_replace_apply(
                query,
                replacement,
                rels,
                expected_hits,
                bool(regex),
                bool(case_sensitive),
            )
        root = self.agent.paths.root_resolved
        paths = self.agent.paths

        prepared: list[tuple[str, Path, dict[str, Any]]] = []
        for rel in rels:
            raw_expected = expected_hits.get(rel)
            if raw_expected is None:
                raise ValueError(f"缺少 {rel} 的期望命中数，请重新预览")
            try:
                expected = int(raw_expected)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{rel} 的期望命中数必须是整数") from exc
            abs_path = paths.check_write(rel)
            plan = search_core.plan_replace(
                root,
                rel,
                str(query or ""),
                str(replacement or ""),
                regex=bool(regex),
                case_sensitive=bool(case_sensitive),
            )
            if not plan.get("ok"):
                raise ValueError(f"{rel}：{plan.get('reason') or '替换预检失败'}")
            if int(plan["hits"]) != expected:
                raise StaleFileError(
                    f"{rel} 命中数与预览不一致（预览 {expected}，当前 {plan['hits']}），"
                    "文件可能已被改动，请重新搜索后再替换"
                )
            prepared.append((rel, abs_path, plan))

        hits_by_rel = {rel: int(plan["hits"]) for rel, _abs, plan in prepared}
        txn = EditTransaction(
            paths=paths,
            snapshot=self.agent.ctx.snapshot_before,
            max_files=int(self.agent.config.replace_max_files),
        )
        for _rel, abs_path, plan in prepared:
            txn.add_overwrite(abs_path, str(plan["newText"]), overwrite=True)
        try:
            report = txn.commit()
        except TransactionError as exc:
            raise ValueError(f"批量替换失败：{exc}") from exc

        info = self.agent.checkpoints.commit(
            prompt_digest=self._git_paths_digest([rel for rel, _abs, _plan in prepared])
        )
        checkpoint_id = info.id if info is not None else ""

        files_out: list[dict[str, Any]] = []
        added_total = removed_total = 0
        for plan in report.changed:
            self.agent.ctx.record_change(
                path=plan.rel_path, diff=plan.diff, added=plan.added, removed=plan.removed
            )
            self.agent.audit.record(
                "edit.save",
                path=plan.rel_path,
                strategy="replace",
                hits=hits_by_rel.get(plan.rel_path, 0),
                added=plan.added,
                removed=plan.removed,
                chars=len(plan.new_text),
            )
            files_out.append(
                {
                    "path": plan.rel_path,
                    "hits": hits_by_rel.get(plan.rel_path, 0),
                    "added": plan.added,
                    "removed": plan.removed,
                }
            )
            added_total += plan.added
            removed_total += plan.removed

        note = f"已批量替换 {len(files_out)} 个文件（+{added_total}/-{removed_total}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": len(files_out),
            "files": files_out,
            "checkpointId": checkpoint_id,
            "added": added_total,
            "removed": removed_total,
            "notice": note,
        }

    def _remote_search_replace_apply(
        self,
        query: Any,
        replacement: Any,
        rels: list[str],
        expected_hits: Mapping[Any, Any],
        regex: bool,
        case_sensitive: bool,
    ) -> dict[str, Any]:
        """远端批量替换：全量预检 → 逐文件留底写入 → 失败时内存回滚。

        远端没有检查点，所以回滚不是「撤销事务」，而是把预检时读到的旧字节
        原样写回；恢复失败的文件如实列进错误里，绝不假装成功。
        """
        from ..remote.errors import RemoteError
        from ..remote.search import plan_remote_replace

        sessions = self.remote_sessions()
        workspace = sessions.require_workspace()
        conn = workspace.conn
        if not conn.allow_write:
            raise AgentError(
                f"连接 {conn.name} 是只读的（allow_write=off），已拒绝写入。\n"
                "  如需修改该设备上的代码，请先在「远程」面板里为它打开可写。"
            )

        prepared: list[dict[str, Any]] = []
        for rel in rels:
            raw_expected = expected_hits.get(rel)
            if raw_expected is None:
                raise ValueError(f"缺少 {rel} 的期望命中数，请重新预览")
            try:
                expected = int(raw_expected)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{rel} 的期望命中数必须是整数") from exc
            plan = plan_remote_replace(
                workspace,
                rel,
                str(query or ""),
                str(replacement or ""),
                regex=regex,
                case_sensitive=case_sensitive,
            )
            if not plan.get("ok"):
                raise ValueError(f"{rel}：{plan.get('reason') or '替换预检失败'}")
            if int(plan["hits"]) != expected:
                raise StaleFileError(
                    f"{rel} 命中数与预览不一致（预览 {expected}，当前 {plan['hits']}），"
                    "远端文件可能已被改动，请重新搜索后再替换"
                )
            prepared.append(plan)

        written: list[dict[str, Any]] = []
        for index, plan in enumerate(prepared):
            rel = str(plan["path"])
            snapshot: Path | None = None
            try:
                snapshot = _backup_before_write(
                    self.agent.ctx, conn, rel, plan["oldBytes"]
                )
                info = workspace.write(
                    rel,
                    str(plan["newText"]),
                    newline=str(plan["newline"]),
                    encoding=str(plan["encoding"]),
                    had_bom=bool(plan["had_bom"]),
                    trailing_newline=bool(plan["trailingNewline"]),
                )
                fresh = workspace.read(rel, max_bytes=MAX_SCAN_BYTES)
                digest = hashlib.sha256(fresh.data).hexdigest()[:16]
            except Exception as exc:  # noqa: BLE001 — 失败必须带恢复结果上报
                restored, failed = self._rollback_remote_replace(
                    workspace, prepared, index
                )
                raise RemoteError(
                    f"远端批量替换在 {rel} 处失败：{exc}\n"
                    f"  已恢复：{', '.join(restored) or '（无）'}\n"
                    f"  未恢复：{', '.join(failed) or '（无）'}"
                ) from exc
            byte_count = int(info.get("bytes") or len(fresh.data))
            sessions.note_change(
                ChangeEntry(
                    rel_path=rel,
                    connection=conn.name,
                    abs_path=workspace.guard.check_read(rel),
                    action="save",
                    bytes=byte_count,
                    sha256=digest,
                    added=int(plan["added"]),
                    removed=int(plan["removed"]),
                    backed_up=snapshot is not None,
                    backup_path=str(snapshot or ""),
                )
            )
            self._remote_file_audit(
                "save",
                conn,
                rel,
                bytes=byte_count,
                sha256=digest,
                added=int(plan["added"]),
                removed=int(plan["removed"]),
                backed_up=snapshot is not None,
            )
            self.bus.publish(
                P.event(
                    P.REMOTE_EDIT,
                    connection=conn.name,
                    path=rel,
                    action="save",
                    added=int(plan["added"]),
                    removed=int(plan["removed"]),
                    strategy="replace",
                    sha256=digest,
                    diff=str(plan["diff"]),
                )
            )
            written.append(
                {
                    "path": rel,
                    "hits": int(plan["hits"]),
                    "added": int(plan["added"]),
                    "removed": int(plan["removed"]),
                }
            )

        added_total = sum(item["added"] for item in written)
        removed_total = sum(item["removed"] for item in written)
        note = (
            f"已批量替换远端 {len(written)} 个文件（+{added_total}/-{removed_total}）；"
            "改动前副本已留在本机，远端不支持检查点回滚"
        )
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        self._publish_remote_state()
        return {
            "ok": True,
            "changed": len(written),
            "files": written,
            "checkpointId": "",
            "checkpoint": False,
            "backedUp": True,
            "connection": conn.name,
            "added": added_total,
            "removed": removed_total,
            "notice": note,
        }

    def _rollback_remote_replace(
        self,
        workspace: Any,
        prepared: list[dict[str, Any]],
        upto: int,
    ) -> tuple[list[str], list[str]]:
        """把 [0..upto] 的文件写回预检时的旧字节，返回 `(已恢复, 未恢复)`。"""
        restored: list[str] = []
        failed: list[str] = []
        for plan in prepared[: upto + 1]:
            rel = str(plan["path"])
            try:
                workspace.transport.write_bytes(
                    workspace.guard.check_write(rel), plan["oldBytes"]
                )
                restored.append(rel)
            except Exception:  # noqa: BLE001 — 恢复失败要如实列出，不能中断上报
                failed.append(rel)
        return restored, failed

    # ------------------------------------------------------------------ MCP（L）
    def mcp_status(self) -> dict[str, Any]:
        """`GET /api/mcp/status`：是否启用 + 每个 server 的可用性与工具清单。

        只读、永不抛。未启用时如实回 `enabled:false` 且不碰任何进程。
        """
        manager = get_mcp_manager()
        payload = manager.status()
        return {
            "enabled": bool(getattr(self.agent.config, "mcp_enabled", False)),
            "configPath": str(self.agent.config.mcp_config_path),
            "servers": payload.get("servers") or [],
            "configError": payload.get("configError") or "",
        }

    def mcp_reload(self) -> dict[str, Any]:
        """`POST /api/mcp/reload`：重读 servers 配置（用户本人动作，ADR-011 同范式）。

        **不落盘**（无检查点、无 409）：只重起外部进程、重建工具清单。
        先摘掉旧的 `mcp__*` 工具并关掉全部实例，再按新配置重新并入 ——
        因而「删掉一个 server」也会真的从工具清单里消失。
        重连过程中的 `mcp.server_start` 事件即这条动作的审计留痕。
        """
        config = self.agent.config
        manager = get_mcp_manager()
        for name in [
            n for n in self.registry.names() if n.startswith(MCP_NAME_PREFIX)
        ]:
            self.registry.unregister(name)
        manager.detach_all()

        servers = _mcp_registration(config)
        if servers:
            merge_mcp(self.registry, servers, audit=self.agent.audit, manager=manager)
        return self.mcp_status()

    def web_reload(self) -> None:
        """联网开关热切换（M7）：按当前 config 摘掉 / 并入 web 工具。

        `apply_settings` 保存 webEnabled 时调用 —— 关→摘除、开→并入，
        与 `mcp_reload` 同一范式（区别：web 工具是内置 spec，无外部进程）。
        同时把 `agent.ctx.config` 换成新 Config 对象：其余 web 字段
        （host 名单 / 超时 / 上限 / allow_private）不增删工具，工具执行时
        从 `ctx.config` 读 —— 引用一换即热生效，无需重建会话。

        工具面纪律不变：web 工具恒 REVIEW、不进只读面、结果 wrap_untrusted
        （见 tools/web.py 文档），本方法只做清单增删，不改任何行为面。
        """
        config = self.agent.config
        self.agent.ctx.config = config
        for name in ("web_search", "web_fetch"):
            if name in self.registry.names():
                self.registry.unregister(name)
        if config.web_enabled:
            self.registry.register(WEB_SEARCH_SPEC)
            self.registry.register(WEB_FETCH_SPEC)

    def _mcp_write_guard(self) -> None:
        """MCP 管理写入的前置闸门：未启用 400、执行中 409、治理面接管 400。

        与 ``apply_settings`` 同一纪律：**先过闸门再落盘**，绝不留下
        「文件改了、运行时没改」的错位。MCP 未启用时也拒绝写入 —— 否则用户会
        配好一堆 server 却发现一个都不生效（``_mcp_registration`` 直接返回 None）。

        治理面只在**真的接管运行时**（模型请求经云端网关）时才拒绝写入 ——
        与模型配置同一判据（``is_config_locked``）。治理面从不托管 MCP 目录，
        禁云 / 降级时本机文件就是唯一真源，此时挡住保存只会让用户改不了。
        """
        if not getattr(self.agent.config, "mcp_enabled", False):
            raise ValueError("MCP 未启用（VIBE_MCP）；请先在设置里开启后再管理 server")
        if self.state != P.STATE_IDLE:
            raise BusyError("任务执行中，无法修改 MCP server 配置，请先中断或等任务结束")
        if self.governance is not None and is_config_locked(self.governance):
            raise ValueError("治理面已接管，界面不支持修改 MCP server 配置")

    def _mcp_load_existing(self) -> dict[str, Any]:
        """读取既有 servers（按 name 建索引）。坏配置抛 ``ValueError``，绝不覆盖。"""
        try:
            return {s.name: s for s in load_mcp_servers(self.agent.config.mcp_config_path)}
        except McpClientError as exc:
            raise ValueError(f"MCP 配置文件无法读取，已拒绝写入：{exc}") from exc

    def mcp_upsert_server(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/mcp/servers`：新增 / 替换一个 server 配置（用户本人动作，ADR-011）。

        只**写配置文件**、不拼命令：argv 仍只来自受信配置文件（ADR-015）。单条
        先经 ``_to_server()`` 校验，非法即 400 且整份不写（不做部分写入）。成功后
        记 ``mcp.server_added`` 并自动 reload —— 新 server 的 `mcp__*` 工具即刻可查。
        """
        self._mcp_write_guard()
        item = body.get("server")
        if not isinstance(item, dict):
            raise ValueError("缺少 server 对象")
        parsed = _parse_mcp_server(str(item.get("name") or "").strip(), item)
        if parsed is None:
            raise ValueError("server 配置非法：name 不能为空，stdio 需要 command，http 需要 url")

        existing = self._mcp_load_existing()
        existing[parsed.name] = parsed
        save_mcp_servers(existing.values(), self.agent.config.mcp_config_path)
        self.agent.audit.record(
            "mcp.server_added",
            server=parsed.name,
            transport=parsed.transport,
            argc=len(parsed.args),
        )
        return self.mcp_reload()

    def mcp_delete_server(self, name: str) -> dict[str, Any]:
        """`POST /api/mcp/servers/remove`：从配置里移除一个 server（用户本人动作）。

        不存在即 400；存在则写回配置文件、关掉实例并 reload —— 该 server 的
        `mcp__*` 工具随之从 registry 消失。只记 ``mcp.server_removed`` 元数据。
        """
        self._mcp_write_guard()
        server_name = str(name or "").strip()
        if not server_name:
            raise ValueError("缺少 name")
        existing = self._mcp_load_existing()
        removed = existing.pop(server_name, None)
        if removed is None:
            raise ValueError(f"server 不存在：{server_name}")
        save_mcp_servers(existing.values(), self.agent.config.mcp_config_path)
        self.agent.audit.record(
            "mcp.server_removed",
            server=server_name,
            transport=removed.transport,
            argc=len(removed.args),
        )
        # reload 内部 detach_all() 会连该 server 的实例一并关掉，并从清单摘除工具。
        return self.mcp_reload()

    def mcp_test_server(self, name: str) -> dict[str, Any]:
        """`POST /api/mcp/test`：起一次该 server 并列工具（复用 manager 惰性启动）。

        与 ``list_tools`` 同路径：首次调用即 spawn + 握手；失败**不抛**，如实回
        `{ok:false, error}` 供界面就地提示。这次动作的审计由 ``mcp.server_start``
        覆盖（manager 里记账），无需新事件。
        """
        server_name = str(name or "").strip()
        if not server_name:
            raise ValueError("缺少 name")
        manager = get_mcp_manager()
        try:
            tools = manager.list_tools(server_name)
        except McpClientError as exc:
            return {"ok": False, "name": server_name, "error": str(exc), "tools": []}
        return {
            "ok": True,
            "name": server_name,
            "count": len(tools),
            "tools": [
                f"{MCP_NAME_PREFIX}{server_name}__{str(t.get('name') or '')}"
                for t in tools
            ],
        }

    # ------------------------------------------------------------------ 多模态图片（N/P1-10）
    def upload_image(
        self, name: str, data: str, media_type: str = ""
    ) -> dict[str, Any]:
        """`POST /api/upload-image`：把前端贴/选的图片落进 host 侧 `.vibe/images/`。

        「用户本人动作」：前端把图片 base64 发来，后端**按魔数**判真类型（不信
        文件名与后缀），落到 `PathGuard` 保护的 `.vibe/images/<uuid>.<ext>`，再返回
        一个 `image` 引用。正文（base64）**只留本机** —— 审计只记字节数、扩展名与
        摘要（ADR-006）。`vision_mode=off` 时明确拒绝（界面会提示原因）。
        """
        cfg = self.agent.config
        if cfg.vision_mode == "off":
            raise ValueError(
                "图片输入未开启（VIBE_VISION=off）；如需据图改代码请先显式开启"
            )

        raw = str(data or "").strip()
        if not raw:
            raise ValueError("图片数据为空")
        # 允许直接传 data URL；即使带了前缀，真类型仍以魔数为准，绝不信前缀。
        if raw.startswith("data:"):
            _, _, raw = raw.partition(",")

        try:
            blob = base64.b64decode(raw)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"图片不是合法的 base64 数据：{exc}") from exc

        limit = max(1, int(cfg.vision_max_image_bytes))
        if len(blob) > limit:
            raise ValueError(
                f"图片过大（{len(blob)} 字节，上限 {limit}）；请压缩后重试，"
                "或调大 VIBE_VISION_MAX_BYTES"
            )

        identified = identify_image(blob)
        if identified is None:
            raise ValueError("不是受支持的图片格式（仅 png / jpg / webp / gif）")
        ext, _mime = identified

        dest_dir = cfg.workspace / ".vibe" / "images"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{uuid.uuid4().hex}{ext}"
            dest.write_bytes(blob)
        except OSError as exc:
            raise ValueError(f"图片落盘失败：{exc}") from exc

        rel = self.agent.paths.relative(dest)
        # 指纹取落盘文件的**原始字节**（sha256 前 16 位，与 file_digest 同一口径）
        fingerprint = file_digest(dest)
        # 审计只记元数据（ADR-006）：字节数、扩展名、内容摘要；**图片正文不出本机**。
        self.agent.audit.record(
            "image.upload", bytes=len(blob), ext=ext, digest=fingerprint
        )
        return {
            "ref": {"type": "image", "value": rel},
            "bytes": len(blob),
            "ext": ext,
            "digest": fingerprint,
        }

    #: 普通附件上限。再大的二进制应该由用户自己放进工作区，用 `@` 引用。
    UPLOAD_MAX_BYTES = 20 * 1024 * 1024

    def upload_file(self, name: str, data: str) -> dict[str, Any]:
        """`POST /api/upload-file`：把前端选的普通文件落进 `.vibe/uploads/`。

        与 `upload_image` 同属「用户本人动作」：不走审批、不写工作区源码，只把
        附件落到 host 侧并记元数据（ADR-006），返回一个 `file` 引用，交给现有
        `@` 引用通道注入上下文 —— 不新开数据通路。
        """
        raw = str(data or "").strip()
        if not raw:
            raise ValueError("文件数据为空")
        if raw.startswith("data:"):
            _, _, raw = raw.partition(",")

        try:
            blob = base64.b64decode(raw)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"文件不是合法的 base64 数据：{exc}") from exc

        if not blob:
            raise ValueError("文件数据为空")

        if len(blob) > self.UPLOAD_MAX_BYTES:
            raise ValueError(
                f"文件过大（{len(blob)} 字节，上限 {self.UPLOAD_MAX_BYTES}）；"
                "请压缩后重试，或直接放进工作区再用 @ 引用"
            )

        # 附件最终是作为**文本**注入上下文的（走既有 `file` 引用），二进制塞进去
        # 只会变成一堆替换符。图片走多模态通道，其余二进制请用户放进工作区。
        if b"\x00" in blob[:8192]:
            raise ValueError(
                "二进制文件暂不支持作为附件；请放进工作区后用 @ 或工具读取。"
                "图片请开启 VIBE_VISION 后从图片通道上传"
            )

        # 只留文件名与安全字符：拒绝路径分隔符、Windows 保留字符与点开头。
        safe = "".join(
            ch for ch in Path(str(name or "")).name if ch.isalnum() or ch in "._-"
        )[:80].strip("._") or "upload.bin"

        dest_dir = self.agent.config.workspace / ".vibe" / "uploads"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / safe
            stem, suffix, index = dest.stem, dest.suffix, 1
            while dest.exists():
                dest = dest_dir / f"{stem}-{index}{suffix}"
                index += 1
            dest.write_bytes(blob)
        except OSError as exc:
            raise ValueError(f"文件落盘失败：{exc}") from exc

        rel = self.agent.paths.relative(dest)
        fingerprint = file_digest(dest)
        # 审计只记元数据：字节数、扩展名、内容摘要；附件正文不出本机。
        self.agent.audit.record(
            "file.upload", bytes=len(blob), ext=dest.suffix.lower(), digest=fingerprint
        )
        return {
            "ref": {"type": "file", "value": rel},
            "name": dest.name,
            "bytes": len(blob),
            "digest": fingerprint,
        }

    # ------------------------------------------------------------------ 浏览器预览 / 网页自检（O/P1-11）
    def visual_check(
        self,
        url: str,
        width: int = 1280,
        height: int = 800,
        image: str = "",
        baseline: str = "",
        set_baseline: bool = False,
    ) -> dict[str, Any]:
        """`POST /api/visual/check`：把一张屏幕截图与基线比对（「用户本人动作」范式）。

        截图由**壳**提供（Electron 的 `vibe:capture-page` 离屏截图）；host 这一层
        只负责：解码 PNG、与 `.vibe/visual/<hash>.png` 基线做**粗粒度**差异、
        必要时覆盖基线。浏览器直开时前端拿不到截图，于是不带 `image` 调用 ——
        这里如实回 `{available: false, reason}`，**不是 500**（与 LSP/MCP 同范式）。

        绝不写工作区源码：基线只落 host 侧的 `.vibe/visual/`（模型经 PathGuard
        写不进该目录）。审计只记 URL 摘要、尺寸、差异千分比与是否缺基线
        （ADR-006：**不记截图内容**）。
        """
        cfg = self.agent.config
        started = time.monotonic()
        raw_url = str(url or "").strip()
        if not raw_url:
            raise ValueError("缺少 url")
        w = max(1, min(int(width or 1280), 8000))
        h = max(1, min(int(height or 800), 8000))

        raw_image = str(image or "").strip()
        if raw_image.startswith("data:"):
            _, _, raw_image = raw_image.partition(",")
        if not raw_image:
            return {
                "available": False,
                "ok": False,
                "reason": (
                    "当前环境没有屏幕捕获能力（浏览器直开请用桌面端；"
                    "Electron 壳提供离屏截图桥）"
                ),
            }

        try:
            blob = base64.b64decode(raw_image)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"截图不是合法的 base64 数据：{exc}") from exc
        if not visual.is_png(blob):
            raise ValueError("截图不是 PNG 数据")
        limit = visual.DEFAULT_MAX_SCREENSHOT_BYTES
        if len(blob) > limit:
            raise ValueError(f"截图过大（{len(blob)} 字节，上限 {limit}）")

        # 基线键 = URL + 尺寸 + 可选命名。同一页面同一尺寸共用一条基线；
        # 换设备宽度会落到另一条键上（否则手机/桌面截图会互相判为「变了」）。
        key = hashlib.sha256(
            f"{raw_url}|{w}x{h}|{baseline or ''}".encode("utf-8", "replace")
        ).hexdigest()[:16]
        base_dir = cfg.workspace / ".vibe" / "visual"
        base_path = base_dir / f"{key}.png"
        current_digest = hashlib.sha256(blob).hexdigest()[:16]

        def _audit(diff_permille: int, missing: bool) -> None:
            self.agent.audit.record(
                "visual.check",
                url_digest=digest(raw_url),
                width=w,
                height=h,
                diff_ratio=diff_permille,
                baseline_missing=missing,
                ms=int((time.monotonic() - started) * 1000),
            )

        # 「设为基线」：把当前截图写成新基线，差异比恒为 0。
        if set_baseline:
            try:
                base_dir.mkdir(parents=True, exist_ok=True)
                base_path.write_bytes(blob)
            except OSError as exc:
                raise ValueError(f"写入基线失败：{exc}") from exc
            _audit(0, False)
            return {
                "available": True,
                "ok": True,
                "saved": True,
                "baselineMissing": False,
                "diffRatio": 0.0,
                "changedBlocks": 0,
                "totalBlocks": 0,
                "diffImageDigest": current_digest,
            }

        # 没有基线：如实回 baselineMissing，让界面引导「设为基线」（不是错误）。
        if not base_path.is_file():
            _audit(0, True)
            return {
                "available": True,
                "ok": True,
                "baselineMissing": True,
                "diffRatio": 0.0,
                "changedBlocks": 0,
                "totalBlocks": 0,
                "diffImageDigest": current_digest,
            }

        try:
            baseline_bytes = base_path.read_bytes()
        except OSError as exc:
            raise ValueError(f"读取基线失败：{exc}") from exc

        try:
            ratio, changed, total = visual.diff_ratio(blob, baseline_bytes)
        except ValueError as exc:
            # 基线/当前图解析不了：如实回原因，不假装比过了，更不 500。
            return {
                "available": True,
                "ok": False,
                "reason": f"无法比对（{exc}）",
                "baselineMissing": False,
                "diffRatio": 0.0,
                "diffImageDigest": current_digest,
            }

        _audit(int(round(ratio * 1000)), False)
        return {
            "available": True,
            "ok": True,
            "baselineMissing": False,
            "diffRatio": ratio,
            "changedBlocks": changed,
            "totalBlocks": total,
            "diffImageDigest": current_digest,
            "ms": int((time.monotonic() - started) * 1000),
        }

    # ------------------------------------------------------------------ 交互式终端（M/P1-7）
    def term_open(self, cols: int = 80, rows: int = 24) -> dict[str, Any]:
        """`POST /api/term/open`：起一个交互式终端（「用户本人动作」，ADR-011 范式）。

        不走审批浮层（是用户自己敲的命令），但**记审计**（`term.open`，只记 argc /
        argv 指纹 / 尺寸，见 ADR-006）；Agent 想交互仍只能提需求，由用户执行 ——
        Agent 通道未被打通。`VIBE_TERM=0` 时明确拒绝（界面也会隐藏入口）。
        """
        cfg = self.agent.config
        if not cfg.terminal_enabled:
            raise ValueError("交互式终端已被配置关闭（VIBE_TERM=0）")
        cols = max(1, min(int(cols), 1000))
        rows = max(1, min(int(rows), 1000))

        manager = get_terminal_manager()
        manager.set_max_sessions(cfg.terminal_max_sessions)
        # 终端跟随工作区所在的设备：本机模式起本地 shell；远程工作区（M13）
        # `@remote/<连接>/<子目录>` 起 `ssh -tt`；清单驱动的远端项目工作区（M11 §7）
        # 起 `ssh -tt` 落在该连接的 root。三者共同保证不会有「文件在远端、终端在本机」
        # 这种最容易误伤的对错配。
        label = ""
        kind = "local"
        connection = ""
        argv = default_shell_argv(cfg.terminal_shell)
        if cfg.remote_enabled and str(getattr(cfg, "remote_workspace", "") or ""):
            sessions = self.remote_sessions()
            if sessions.active() is None:
                # 连不上时给出**具体原因**（公钥/指纹/网络），而不是让用户对着
                # 「终端起不来」猜；这里也绝不静默回退本机 shell。
                raise ValueError(self._remote_error or "远程工作区尚未连上，无法启动远程终端")
            try:
                argv, connection = remote_terminal_argv(
                    sessions, str(cfg.remote_workspace)
                )
            except (RemoteConfigError, RemoteError) as exc:
                raise ValueError(str(exc)) from None
            kind = "remote"
            label = connection
        elif cfg.remote_enabled:
            # 清单驱动的远端项目工作区（M11 §7）：目录里只有 `.vibe/remote.json`，
            # 代码全在设备上。终端必须跟过去，否则用户会在一个空的本机目录里敲命令。
            try:
                manifest = manifest_terminal_argv(cfg)
            except (RemoteConfigError, RemoteError) as exc:
                raise ValueError(str(exc)) from None
            if manifest is not None:
                argv, connection = manifest
                kind = "remote"
                label = connection
        started = time.monotonic()
        try:
            session = manager.open(
                argv=argv,
                cwd=str(cfg.workspace),
                env=self._terminal_env(),
                cols=cols,
                rows=rows,
                on_data=self._term_data,
                on_exit=self._term_exit,
                label=label,
                kind=kind,
                connection=connection,
                # ssh 要等握手 + 远端登录，比本地 shell 慢得多；宽限期短了会把
                # 一条好伪终端误判成「哑终端」直接降级。
                probe_seconds=REMOTE_TERM_PROBE_SECONDS if kind == "remote" else None,
            )
        except TerminalError as exc:
            raise ValueError(str(exc)) from None

        with self._lock:
            self._term_ids.add(session.id)
        # 审计只记元数据（ADR-006）：termId 是短标识、argc 是计数、
        # argv_digest 是命令指纹；**命令正文只留本机**（不进审计记录）。
        self.agent.audit.record(
            "term.open",
            termId=session.id,
            argc=len(argv),
            argv_digest=digest(" ".join(argv)),
            cols=cols,
            rows=rows,
            mode=session.mode,
            remote=connection,
            ms=int((time.monotonic() - started) * 1000),
        )
        return {
            "termId": session.id,
            "mode": session.mode,
            "shell": session.label or shell_label(argv),
            "kind": kind,
            "connection": connection,
            "cols": cols,
            "rows": rows,
            "pid": session.pid,
            "fallbackReason": manager.fallback_reason,
        }

    def term_list(self) -> dict[str, Any]:
        """`GET /api/term`：列出活着的终端会话（界面刷新后据此恢复标签页）。

        只回元数据（id / mode / shell / 尺寸 / 空闲秒数），**不含任何终端输出**
        —— 回滚缓冲只在浏览器里，服务端从来没有过正文（ADR-006）。
        """
        cfg = self.agent.config
        if not cfg.terminal_enabled:
            return {"enabled": False, "maxSessions": 0, "sessions": []}
        status = get_terminal_manager().status()
        return {
            "enabled": True,
            "maxSessions": int(status.get("maxSessions") or 0),
            "idleSeconds": int(status.get("idleSeconds") or 0),
            "fallbackReason": str(status.get("fallbackReason") or ""),
            "sessions": list(status.get("sessions") or []),
        }

    def term_input(self, term_id: str, data: str) -> dict[str, Any]:
        """`POST /api/term/input`：把按键/粘贴内容写进终端。

        **不记审计**：逐次键入会爆量（计划 M8 明确只在 open/close 记）。
        """
        raw = str(data or "")
        if raw == "":
            return {"ok": True, "chars": 0}
        manager = get_terminal_manager()
        try:
            manager.write(term_id, raw.encode("utf-8", errors="replace"))
        except TerminalError as exc:
            raise ValueError(str(exc)) from None
        return {"ok": True, "chars": len(raw)}

    def term_resize(self, term_id: str, cols: int, rows: int) -> dict[str, Any]:
        """`POST /api/term/resize`：容器尺寸变化时重设窗口，交互程序据此重排。"""
        manager = get_terminal_manager()
        try:
            manager.resize(term_id, int(cols), int(rows))
        except TerminalError as exc:
            raise ValueError(str(exc)) from None
        return {"ok": True, "cols": int(cols), "rows": int(rows)}

    def term_close(self, term_id: str) -> dict[str, Any]:
        """`POST /api/term/close`：关闭终端并收掉子进程树（记审计 `term.close`）。"""
        manager = get_terminal_manager()
        try:
            result = manager.close(term_id)
        except TerminalError as exc:
            raise ValueError(str(exc)) from None
        with self._lock:
            self._term_ids.discard(term_id)
        self.agent.audit.record(
            "term.close",
            termId=term_id,
            argc=0,
            argv_digest="",
            cols=0,
            rows=0,
            mode=str(result.get("mode") or ""),
            exit_code=int(result.get("exitCode") or 0),
            ms=int(result.get("ms") or 0),
        )
        # 前端据此收起终端视图（显式关闭与进程自退走同一条事件）。
        self.bus.publish(
            P.event(
                P.TERM_EXIT,
                termId=term_id,
                exitCode=int(result.get("exitCode") or 0),
            )
        )
        return {"ok": True, **result}

    # ---- 上下文源扩展（M35-E2）：终端输出快照 -----------------------------
    def term_snapshot_put(self, term_id: str, data: str) -> dict[str, Any]:
        """`POST /api/refs/term-snapshot`：把界面持有的终端输出段推上来。

        服务端从不常驻终端正文（ADR-006，回滚缓冲只在浏览器），所以 `term`
        ref 不能靠 term id 在服务端取内容 —— 必须由界面显式推送「用户选中的
        那一段」。这里只保留最多 8 条短期快照，随会话消亡，不落盘、不进审计。
        """
        cfg = self.agent.config
        if not cfg.terminal_enabled:
            raise ValueError("交互式终端已被配置关闭（VIBE_TERM=0）")
        term_id = str(term_id or "").strip()
        text = str(data or "")
        if not term_id:
            raise ValueError("缺少 termId")
        if not text.strip():
            raise ValueError("终端快照为空")
        alive = {
            str(item.get("id") or "")
            for item in (get_terminal_manager().status().get("sessions") or [])
            if isinstance(item, dict)
        }
        if term_id not in alive:
            raise ValueError("终端会话不存在或已结束，请重新选择")
        # 单条快照硬上限：20k 字符（远小于上下文预算，解析时还会再按剩余预算截断）。
        text = text[-20_000:]
        token = uuid.uuid4().hex[:12]
        with self._lock:
            while len(self._term_snapshots) >= 8:
                self._term_snapshots.pop(next(iter(self._term_snapshots)))
            self._term_snapshots[token] = {"label": f"{term_id}（最近输出）", "text": text}
        return {"token": token, "chars": len(text), "termId": term_id}

    def term_snapshot_get(self, token: str) -> tuple[str, str]:
        """refs 解析器：按 token 取终端快照；失效即明确报错（不返回空内容）。"""
        with self._lock:
            entry = self._term_snapshots.get(str(token or ""))
        if entry is None:
            raise ValueError("终端快照已失效，请重新选择终端输出")
        return str(entry.get("label") or "终端"), str(entry.get("text") or "")

    # ------------------------------------------------------------------ 调试器（M17 / ADR-044）
    def debug_manager(self) -> Any:
        """惰性建 / 复用 `DebugManager`。未启用时 fail-closed（400）。

        **关着时连模块都不导入**：`VIBE_DEBUG=0` 时不加载 `agent_core.debug`，
        没有管理器、没有 thread、没有子进程，与未实现前逐字节一致。
        """
        if not getattr(self.agent.config, "debug_enabled", False):
            raise ValueError("调试未启用（VIBE_DEBUG）；请先在设置里开启调试器")
        manager = self._debug
        if manager is None:
            from ..debug import DebugManager

            cfg = self.agent.config
            manager = DebugManager(
                audit=self.agent.audit,
                workspace=cfg.workspace,
                config_path=cfg.debug_config_path,
                adapter_override=cfg.debug_adapter,
                timeout=cfg.debug_request_timeout,
                max_breakpoints=cfg.debug_max_breakpoints,
                watch_max=cfg.debug_watch_max,
                memory_max_bytes=cfg.debug_memory_max_bytes,
                threads_max=cfg.debug_threads_max,
                remote_enabled=cfg.debug_remote_enabled,
                remote_hosts=cfg.debug_remote_hosts,
                on_state=self._on_debug_state,
                on_output=self._on_debug_output,
            )
            self._debug = manager
        return manager

    def _on_debug_state(self, payload: dict[str, Any]) -> None:
        """调试状态变化 → `debug.state`（只带元数据，ADR-006）。"""
        self.bus.publish(P.event(P.DEBUG_STATE, **payload))

    def _on_debug_output(self, payload: dict[str, Any]) -> None:
        """调试适配器输出 → `debug.output`（正文只回本机界面，不进审计）。"""
        self.bus.publish(P.event(P.DEBUG_OUTPUT, **payload))

    @staticmethod
    def _debug_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
        """把 `DebugError` 收敛成 `ValueError`（→ 400，界面显示人话原因）。"""
        from ..debug import DebugError

        try:
            return fn(*args, **kwargs)
        except DebugError as exc:
            raise ValueError(str(exc)) from None

    def _debug_guard_start(self) -> None:
        """开始调试的前置闸门（C6）：执行中拒绝，避免「一边改文件一边被停住」。

        调试会话已经在跑时由 manager 拒绝（单活动会话），这里只挡 `run.*`。
        """
        if self.state != P.STATE_IDLE:
            raise BusyError("任务执行中，无法开始调试，请先中断或等任务结束")

    def debug_state(self) -> dict[str, Any]:
        """`GET /api/debug/state`：是否启用 + 当前会话/断点/launch 配置快照。"""
        manager = self.debug_manager()
        payload = manager.state()
        payload["enabled"] = True
        return payload

    def debug_adapters(self) -> dict[str, Any]:
        """`GET /api/debug/adapters`：适配器探测结论（没装也如实回原因）。"""
        payload = self.debug_manager().adapters()
        payload["enabled"] = True
        return payload

    def debug_start(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/start`：launch 一个程序并命中断点。"""
        manager = self.debug_manager()
        self._debug_guard_start()
        args = body.get("args") or []
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ValueError("args 需为字符串数组")
        env_keys = body.get("envKeys") or []
        if not isinstance(env_keys, list):
            raise ValueError("envKeys 需为数组")
        return self._debug_call(
            manager.start,
            mode="launch",
            program=str(body.get("program") or "").strip(),
            args=[str(item) for item in args],
            cwd=str(body.get("cwd") or "").strip(),
            env_keys=[str(item) for item in env_keys],
            language=str(body.get("language") or "").strip().lower(),
        )

    def debug_attach(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/attach`：attach 到已在运行的调试端口（只本机）。"""
        manager = self.debug_manager()
        self._debug_guard_start()
        try:
            port = int(body.get("port") or 0)
        except (TypeError, ValueError):
            raise ValueError("port 需为整数") from None
        return self._debug_call(
            manager.attach,
            port=port,
            host=str(body.get("host") or "127.0.0.1").strip(),
            language=str(body.get("language") or "python").strip().lower(),
            cwd=str(body.get("cwd") or "").strip(),
        )

    def debug_stop(self) -> dict[str, Any]:
        """`POST /api/debug/stop`：停会话并回收两棵进程树。"""
        return self._debug_call(self.debug_manager().stop, "user")

    def debug_set_breakpoints(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/breakpoints`：替换某文件的断点集合并落盘。"""
        manager = self.debug_manager()
        items = body.get("breakpoints") or []
        if not isinstance(items, list):
            raise ValueError("breakpoints 需为数组")
        return self._debug_call(
            manager.set_breakpoints, str(body.get("file") or "").strip(), items
        )

    def debug_action(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/action`：continue / next / stepIn / stepOut / pause。"""
        manager = self.debug_manager()
        try:
            thread_id = int(body.get("threadId") or 0)
        except (TypeError, ValueError):
            raise ValueError("threadId 需为整数") from None
        return self._debug_call(
            manager.action, str(body.get("action") or "").strip(), thread_id
        )

    def debug_threads(self) -> dict[str, Any]:
        return self._debug_call(self.debug_manager().threads)

    def debug_stack(self, thread_id: int, start: int = 0, levels: int = 20) -> dict[str, Any]:
        return self._debug_call(
            self.debug_manager().stack, thread_id, start=int(start), levels=int(levels)
        )

    def debug_scopes(self, frame_id: int) -> dict[str, Any]:
        return self._debug_call(self.debug_manager().scopes, frame_id)

    def debug_variables(
        self, variables_reference: int, start: int = 0, count: int = 100
    ) -> dict[str, Any]:
        return self._debug_call(
            self.debug_manager().variables,
            variables_reference,
            start=int(start),
            count=int(count),
        )

    def debug_evaluate(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/evaluate`：调试控制台求值（结果只走端点响应）。"""
        manager = self.debug_manager()
        try:
            frame_id = int(body.get("frameId") or 0)
        except (TypeError, ValueError):
            raise ValueError("frameId 需为整数") from None
        return self._debug_call(
            manager.evaluate, str(body.get("expression") or ""), frame_id
        )

    def debug_set_watch(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/watch`：整份替换监视表达式（只落表达式）。"""
        items = body.get("expressions")
        if items is None:
            items = body.get("watchExpressions")
        return self._debug_call(self.debug_manager().set_watch, items)

    def debug_evaluate_watch(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/watch/evaluate`：逐条重算（结果只走端点响应）。"""
        try:
            frame_id = int(body.get("frameId") or 0)
        except (TypeError, ValueError):
            raise ValueError("frameId 需为整数") from None
        return self._debug_call(self.debug_manager().evaluate_watch, frame_id)

    def debug_memory(self, memory_reference: str, offset: int = 0, count: int = 256) -> dict[str, Any]:
        """`GET /api/debug/memory`：只读内存 hex（只走端点响应）。"""
        return self._debug_call(
            self.debug_manager().memory,
            memory_reference,
            offset=int(offset),
            count=int(count),
        )

    def debug_config_get(self) -> dict[str, Any]:
        """`GET /api/debug/config`：launch 配置 + 断点（env 只回键名）。"""
        return self.debug_manager().config_get()

    def debug_config_put(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/debug/config`：整份校验通过才落盘（宿主直写）。"""
        self._debug_guard_start()
        return self._debug_call(self.debug_manager().config_put, body)

    # ------------------------------------------------------------------ 扩展目录（M17 / ADR-045）
    def extensions_manager(self) -> Any:
        """惰性建 / 复用 `ExtensionManager`。未启用时 fail-closed（400）。

        **关着时连模块都不导入**：`VIBE_EXTENSIONS=0` 时不加载清单、不读书签、
        无端点、无页签，与未实现前逐字节一致。
        """
        if not getattr(self.agent.config, "extensions_enabled", False):
            raise ValueError("扩展目录未启用（VIBE_EXTENSIONS）；请先在设置里开启")
        manager = self._extensions
        if manager is None:
            from ..extensions import ExtensionCatalog, ExtensionManager, ExtensionState

            cfg = self.agent.config
            manager = ExtensionManager(
                catalog=ExtensionCatalog(
                    path=cfg.extensions_catalog,
                    max_entries=cfg.extensions_max_entries,
                ),
                state=ExtensionState(cfg.extensions_state_path),
                audit=self.agent.audit,
                mcp_config_path=cfg.mcp_config_path,
                mcp_enabled=bool(getattr(cfg, "mcp_enabled", False)),
                # 装完立即重载：`mcp__<server>__<tool>` 即刻出现在工具清单里。
                reload=self.mcp_reload,
            )
            self._extensions = manager
        return manager

    def extensions_list(self) -> dict[str, Any]:
        """`GET /api/extensions`：目录 + 已装 + 指纹核对（永不抛）。"""
        payload = self.extensions_manager().list()
        payload["enabled"] = True
        return payload

    def extension_install(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/extensions/install`：装成 MCP server 并重载。"""
        entry_id = str(body.get("id") or "").strip()
        if not entry_id:
            raise ValueError("缺少 id")
        return self.extensions_manager().install(entry_id)

    def extension_remove(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/extensions/remove`：移除配置与台账条目。"""
        entry_id = str(body.get("id") or "").strip()
        if not entry_id:
            raise ValueError("缺少 id")
        return self.extensions_manager().remove(entry_id)

    def extension_toggle(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/extensions/toggle`：逐 server 启停（不动全局 MCP 开关）。"""
        entry_id = str(body.get("id") or "").strip()
        if not entry_id:
            raise ValueError("缺少 id")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("enabled 需为布尔值")
        return self.extensions_manager().toggle(entry_id, enabled)

    # ------------------------------------------------------------------ 本地分发（M35-C）
    def distribution_service(self) -> Any:
        """惰性建 / 复用 `DistributionService`。未启用时 fail-closed（400）。

        **关着时连模块都不导入**：`VIBE_DISTRIBUTION=0` 时不读包、不读书签、
        无端点、无页签，与未实现前一致。密钥与「强制签名」策略每次调用都从
        用户级设置重读，设置面板改完立刻生效。
        """
        if not getattr(self.agent.config, "distribution_enabled", False):
            raise ValueError("本地分发未启用（VIBE_DISTRIBUTION）；请先开启")
        from .settings import distribution_settings

        policy = distribution_settings()
        service = self._distribution
        if service is None:
            from ..distribution import DistributionService

            cfg = self.agent.config
            service = DistributionService(
                workspace=cfg.workspace,
                skills_dir=cfg.skills_dir,
                mcp_config_path=cfg.mcp_config_path,
                extensions_enabled=bool(cfg.extensions_enabled),
                mcp_enabled=bool(getattr(cfg, "mcp_enabled", False)),
                signing_key=policy["key"],
                require_signed=policy["require_signed"],
                audit=self.agent.audit,
                reload=self.mcp_reload,
            )
            self._distribution = service
        else:
            service.signing_key = policy["key"]
            service.require_signed = policy["require_signed"]
        return service

    def distribution_status(self) -> dict[str, Any]:
        """`GET /api/distribution`：门控 + 默认落点 + 密钥/签名策略。"""
        service = self.distribution_service()
        from .settings import distribution_settings

        cfg = self.agent.config
        policy = distribution_settings()
        return {
            "enabled": True,
            "kinds": ["agents", "skills", "extensions"],
            "workspace": str(cfg.workspace),
            "defaultExportDir": str(service.default_export_dir()),
            "keySet": bool(policy["key"]),
            "requireSigned": bool(policy["require_signed"]),
            "extensionsEnabled": bool(cfg.extensions_enabled),
            "mcpEnabled": bool(getattr(cfg, "mcp_enabled", False)),
            "skillsEnabled": bool(cfg.skills_enabled),
        }

    def distribution_export(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/distribution/export`：导出为 `.vibepkg`。"""
        service = self.distribution_service()
        kind = str(body.get("kind") or "").strip()
        if not kind:
            raise ValueError("缺少 kind")
        ids = body.get("ids") or []
        if not isinstance(ids, list):
            raise ValueError("ids 需为数组")
        path = body.get("path")
        if path is not None and not isinstance(path, str):
            raise ValueError("path 需为字符串")
        with self._lock:
            return service.export(
                kind,
                ids=[str(item) for item in ids],
                path=path or None,
                sign=body.get("sign") is True,
                overwrite=body.get("overwrite") is True,
            )

    def distribution_inspect(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/distribution/inspect`：只校验并预览，不落盘。"""
        service = self.distribution_service()
        path = str(body.get("path") or "").strip()
        if not path:
            raise ValueError("缺少 path")
        return service.inspect(path)

    def distribution_import(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/distribution/import`：先全量校验，再一次性落盘。"""
        service = self.distribution_service()
        path = str(body.get("path") or "").strip()
        if not path:
            raise ValueError("缺少 path")
        flag = "http" if path.lower().startswith(("http://", "https://")) else "file"
        with self._lock:
            return service.import_package(
                path,
                overwrite=body.get("overwrite") is True,
                reload=body.get("reload") is True,
                origin=flag,
            )

    def distribution_index(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/distribution/index`：读取内网静态源（只 GET，不执行）。"""
        service = self.distribution_service()
        source = str(body.get("source") or "").strip()
        if not source:
            raise ValueError("缺少 source")
        return service.read_index(source)

    def distribution_install(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/distribution/install`：从内网静态源下载并安装。"""
        service = self.distribution_service()
        source = str(body.get("source") or "").strip()
        entry_id = str(body.get("id") or "").strip()
        if not source or not entry_id:
            raise ValueError("缺少 source 或 id")
        with self._lock:
            return service.install_from_index(
                source,
                entry_id,
                overwrite=body.get("overwrite") is True,
                reload=body.get("reload") is True,
            )

    def _terminal_env(self) -> dict[str, str]:
        """终端的子进程环境：**继承用户环境**（这是他自己的 shell）。

        与 Agent 的 `run_command` 不同，这里**不做凭据脱敏** —— 用户在自己的终端里
        跑 `git push` 期待的就是他配好的凭据。只补 `TERM`/`COLORTERM`，
        让交互程序按彩色输出（见计划验收）。
        """
        env = dict(os.environ)
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("COLORTERM", "truecolor")
        return env

    def _term_data(self, term_id: str, chunk: bytes) -> None:
        """读线程回调：把终端输出推成 `TERM_DATA` 事件（base64 承载原始字节）。

        与 `run.*` 事件流**分离** —— 终端输出不属于 Agent 的一轮任务，
        混进去会污染会话视图（见 protocol.py 的「终端是独立通道」）。
        """
        self.bus.publish(
            P.event(
                P.TERM_DATA,
                termId=term_id,
                data=base64.b64encode(chunk).decode("ascii"),
            )
        )

    def _term_exit(self, term_id: str, code: int | None) -> None:
        """终端进程自退（用户敲了 exit），推 `TERM_EXIT` 让界面收起视图。"""
        with self._lock:
            self._term_ids.discard(term_id)
        self.bus.publish(
            P.event(P.TERM_EXIT, termId=term_id, exitCode=int(code or 0))
        )

    # ------------------------------------------------------------------ 语言服务器（E）
    def lsp_status(self) -> dict[str, Any]:
        """`GET /api/lsp/status`：模式 + 全量探测清单 + 当前活实例。只读，永不抛。"""
        return get_manager().status(self.agent.config)

    def lsp_diagnostics(self, path: str) -> dict[str, Any]:
        """`GET /api/lsp/diagnostics`：单文件诊断（只读，不落盘）。

        语言服务器不可用时返回 `{available: false, reason}` 而不是报错 ——
        界面据此显示「LSP 不可用」并把 gutter 留空，不该让用户看到 500。
        """
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().diagnostics(self.agent.config, abs_path, rel)
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "counts": {},
                "diagnostics": [],
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "counts": result.get("counts") or {},
            "diagnostics": [
                _diagnostic_api(item) for item in (result.get("diagnostics") or [])
            ],
        }

    @staticmethod
    def _lsp_location_api(item: dict[str, Any]) -> dict[str, Any]:
        """LSP 的 0 基位置 → 前端 1 基行号（列保持 0 基 UTF-16）。"""
        return {
            "path": item.get("path") or "",
            "outside": bool(item.get("outside")),
            "line": int(item.get("line") or 0) + 1,
            "char": int(item.get("char") or 0),
            "endLine": int(item.get("endLine") or 0) + 1,
            "endChar": int(item.get("endChar") or 0),
        }

    def lsp_definition(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/definition`：跳转定义（只读）。

        `line` 对前端是 **1 基**（与 gutter、`rewrite` 的 `startLine` 一致），
        `char` 是 **0 基 UTF-16 列**（与编辑器 caret 一致）；转给 LSP 时行号减一。
        """
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().definition(
            self.agent.config, abs_path, rel, int(line) - 1, int(char)
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "locations": [],
            }
        return {
            "available": True,
            "path": rel,
            "locations": [
                self._lsp_location_api(item)
                for item in (result.get("locations") or [])
            ],
        }

    def _lsp_jump(
        self, method: str, path: str, line: int, char: int, label: str
    ) -> dict[str, Any]:
        """跳实现 / 跳类型定义的公共门面：与 `lsp_definition` 同款校验与形状。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        query = getattr(get_manager(), method)
        result = query(self.agent.config, abs_path, rel, int(line) - 1, int(char))
        if not result.get("available") or result.get("unsupported"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or f"{label}不可用",
                "total": 0,
                "truncated": False,
                "locations": [],
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "total": int(result.get("total") or 0),
            "truncated": bool(result.get("truncated")),
            "locations": [
                self._lsp_location_api(item)
                for item in (result.get("locations") or [])
            ],
        }

    def lsp_implementation(
        self, path: str, line: int, char: int
    ) -> dict[str, Any]:
        """`GET /api/lsp/implementation`：跳转到实现（M25，只读）。"""
        return self._lsp_jump("implementation", path, line, char, "跳实现")

    def lsp_type_definition(
        self, path: str, line: int, char: int
    ) -> dict[str, Any]:
        """`GET /api/lsp/type-definition`：跳转到类型定义（M25，只读）。"""
        return self._lsp_jump("type_definition", path, line, char, "跳类型定义")

    # ---- 阅读辅助（M26 / ADR-055）：只读查询 ------------------------------
    def _lsp_read(
        self, method: str, path: str, line: int, char: int, **extra: Any
    ) -> tuple[str, dict[str, Any]]:
        """阅读辅助的公共校验：路径只读、必须是普通文件；返回 `(rel, result)`。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        query = getattr(get_manager(), method)
        return rel, query(
            self.agent.config, abs_path, rel, int(line) - 1, int(char), **extra
        )

    def _lsp_read_base(
        self, rel: str, result: dict[str, Any], label: str, **empty: Any
    ) -> dict[str, Any]:
        """把不可用与成功两种形态的前缀统一，正文由各门面自己填。"""
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or f"{label}不可用",
                "total": 0,
                "truncated": False,
                **empty,
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "total": int(result.get("total") or 0),
            "truncated": bool(result.get("truncated")),
        }

    def lsp_hover(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/hover`：悬停文档（M26，只读）。"""
        rel, result = self._lsp_read("hover", path, line, char)
        payload = self._lsp_read_base(rel, result, "悬停文档", contents=[])
        if payload["available"]:
            payload["contents"] = [
                {
                    "kind": str(item.get("kind") or "plaintext"),
                    "text": str(item.get("text") or ""),
                }
                for item in (result.get("contents") or [])
                if isinstance(item, dict)
            ]
        return payload

    def lsp_signature(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/signature`：参数提示（M26，只读）。"""
        rel, result = self._lsp_read("signature_help", path, line, char)
        payload = self._lsp_read_base(
            rel,
            result,
            "参数提示",
            signatures=[],
            activeSignature=0,
            activeParameter=0,
        )
        if payload["available"]:
            payload["signatures"] = [
                {
                    "label": str(item.get("label") or ""),
                    "documentation": str(item.get("documentation") or ""),
                    "parameters": [
                        {
                            "label": str(param.get("label") or ""),
                            "documentation": str(param.get("documentation") or ""),
                        }
                        for param in (item.get("parameters") or [])
                        if isinstance(param, dict)
                    ],
                }
                for item in (result.get("signatures") or [])
                if isinstance(item, dict)
            ]
            payload["activeSignature"] = int(result.get("activeSignature") or 0)
            payload["activeParameter"] = int(result.get("activeParameter") or 0)
        return payload

    def lsp_highlight(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/highlight`：同文件同名标记（M26，只读；行号 1 基）。"""
        rel, result = self._lsp_read("document_highlights", path, line, char)
        payload = self._lsp_read_base(rel, result, "同名标记", ranges=[])
        if payload["available"]:
            payload["ranges"] = [
                {
                    "line": int(item.get("line") or 0) + 1,
                    "char": int(item.get("char") or 0),
                    "endLine": int(item.get("endLine") or 0) + 1,
                    "endChar": int(item.get("endChar") or 0),
                    "kind": str(item.get("kind") or "text"),
                }
                for item in (result.get("ranges") or [])
                if isinstance(item, dict)
            ]
        return payload

    def lsp_completion(
        self, path: str, line: int, char: int, trigger: str = ""
    ) -> dict[str, Any]:
        """`GET /api/lsp/completion`：符号补全（M28，只读；行号 1 基）。"""
        rel, result = self._lsp_read(
            "completion",
            path,
            line,
            char,
            trigger=str(trigger or ""),
            include_edits=self.agent.config.completion_enhanced,
        )
        payload = self._lsp_read_base(
            rel, result, "符号补全", items=[], isIncomplete=False
        )
        if payload["available"]:
            payload["isIncomplete"] = bool(result.get("isIncomplete"))
            items: list[dict[str, Any]] = []
            for item in result.get("items") or []:
                if not isinstance(item, dict):
                    continue
                row: dict[str, Any] = {
                    "label": str(item.get("label") or ""),
                    "kind": int(item.get("kind") or 0),
                    "detail": str(item.get("detail") or ""),
                    "documentation": str(item.get("documentation") or ""),
                    "insertText": str(item.get("insertText") or ""),
                    "sortText": str(item.get("sortText") or ""),
                    "filterText": str(item.get("filterText") or ""),
                    "deprecated": bool(item.get("deprecated")),
                    "snippet": bool(item.get("snippet")),
                }
                rng = item.get("range")
                if isinstance(rng, dict):
                    row["range"] = {
                        "line": int(rng.get("line") or 0) + 1,
                        "char": int(rng.get("char") or 0),
                        "endLine": int(rng.get("endLine") or 0) + 1,
                        "endChar": int(rng.get("endChar") or 0),
                    }
                extra = item.get("additionalEdits")
                if isinstance(extra, list) and extra:
                    row["additionalEdits"] = [
                        {
                            "line": int(edit.get("line") or 0) + 1,
                            "char": int(edit.get("char") or 0),
                            "endLine": int(edit.get("endLine") or 0) + 1,
                            "endChar": int(edit.get("endChar") or 0),
                            "newText": str(edit.get("newText") or ""),
                        }
                        for edit in extra
                        if isinstance(edit, dict)
                    ]
                items.append(row)
            payload["items"] = items
        return payload

    # ---- 代码智能（M19 / ADR-048）：只读查询 ------------------------------
    def lsp_references(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/references`：跨文件引用（只读，不落盘）。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().references(
            self.agent.config, abs_path, rel, int(line) - 1, int(char)
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "total": 0,
                "truncated": False,
                "files": [],
                "locations": [],
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "total": int(result.get("total") or 0),
            "truncated": bool(result.get("truncated")),
            "files": result.get("files") or [],
            "locations": [
                self._lsp_location_api(item)
                for item in (result.get("locations") or [])
            ],
        }

    def lsp_symbols(self, path: str) -> dict[str, Any]:
        """`GET /api/lsp/symbols`：文件大纲（只读）。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().symbols(self.agent.config, abs_path, rel)
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "total": 0,
                "truncated": False,
                "symbols": [],
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "total": int(result.get("total") or 0),
            "truncated": bool(result.get("truncated")),
            "symbols": [
                {
                    **self._lsp_location_api(item),
                    "name": item.get("name") or "",
                    "detail": item.get("detail") or "",
                    "kind": int(item.get("kind") or 0),
                    "kindLabel": item.get("kindLabel") or "符号",
                    "container": item.get("container") or "",
                    "depth": int(item.get("depth") or 0),
                }
                for item in (result.get("symbols") or [])
            ],
        }

    def lsp_workspace_symbols(self, path: str, query: str) -> dict[str, Any]:
        """`GET /api/lsp/workspace-symbols`：全仓符号搜索（M25，只读）。

        LSP 不可用或服务器未声明 `workspaceSymbolProvider` 时，本机工作区降级为
        有界本地符号扫描；远端工作区不降级（路径不在本机），如实返回不可用。
        """
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        text = (query or "").strip()
        if not text:
            return {
                "available": True,
                "path": rel,
                "language": "",
                "server": "",
                "degraded": "",
                "reason": "请输入符号名",
                "total": 0,
                "truncated": False,
                "symbols": [],
            }
        result = get_manager().workspace_symbols(
            self.agent.config, abs_path, rel, text
        )
        if result.get("available") and not result.get("unsupported"):
            return {
                "available": True,
                "path": rel,
                "language": result.get("language") or "",
                "server": result.get("server") or "",
                "degraded": "",
                "reason": "",
                "total": int(result.get("total") or 0),
                "truncated": bool(result.get("truncated")),
                "symbols": [
                    {
                        **self._lsp_location_api(item),
                        "name": item.get("name") or "",
                        "detail": "",
                        "kind": int(item.get("kind") or 0),
                        "kindLabel": item.get("kindLabel") or "符号",
                        "container": item.get("container") or "",
                        "depth": 0,
                    }
                    for item in (result.get("symbols") or [])
                ],
            }
        reason = result.get("reason") or "LSP 不可用"
        if self._is_remote_workspace():
            return {
                "available": False,
                "path": rel,
                "reason": reason,
                "degraded": "",
                "total": 0,
                "truncated": False,
                "symbols": [],
            }
        limit = max(
            1,
            min(int(getattr(self.agent.config, "lsp_symbols_max", 500) or 500), 5000),
        )
        scanned = navigation.scan_symbols(paths.root_resolved, text, limit=limit)
        symbols = [
            {
                "path": row["path"],
                "outside": False,
                "line": int(row["line"]) + 1,
                "char": int(row["column"]),
                "endLine": int(row["line"]) + 1,
                "endChar": int(row["column"]),
                "name": row["name"],
                "detail": "",
                "kind": 0,
                "kindLabel": row["kindLabel"],
                "container": "",
                "depth": 0,
            }
            for row in scanned.get("symbols") or []
        ]
        return {
            "available": True,
            "path": rel,
            "language": "",
            "server": "",
            "degraded": "local-scan",
            "reason": f"{reason}；已降级为本地符号扫描",
            "total": len(symbols),
            "truncated": bool(scanned.get("truncated")),
            "symbols": symbols,
        }

    def quick_open(self, query: str) -> dict[str, Any]:
        """`GET /api/quick-open`：工作区相对路径模糊匹配（M25，只读、本机 only）。"""
        if self._is_remote_workspace():
            return {
                "available": False,
                "reason": "远端工作区不支持快速打开（路径不在本机）",
                "files": [],
                "scanned": 0,
                "truncated": False,
            }
        limit = max(
            1,
            min(int(getattr(self.agent.config, "search_max_results", 200) or 200), 5000),
        )
        result = navigation.quick_open(
            self.agent.paths.root_resolved, query or "", limit=limit
        )
        return {"available": True, **result}

    def lsp_calls(
        self,
        path: str,
        line: int,
        char: int,
        direction: str = "in",
        depth: int | None = None,
    ) -> dict[str, Any]:
        """`GET /api/lsp/calls`：调用关系（只读）。`depth` 省略时用配置值。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().call_hierarchy(
            self.agent.config,
            abs_path,
            rel,
            int(line) - 1,
            int(char),
            direction=str(direction or "in"),
            depth=None if depth is None else int(depth),
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "root": None,
                "nodes": [],
                "edges": [],
                "truncated": False,
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "root": result.get("root"),
            "nodes": [
                {
                    **self._lsp_location_api(item),
                    "id": item.get("id") or "",
                    "name": item.get("name") or "",
                    "detail": item.get("detail") or "",
                    "kind": int(item.get("kind") or 0),
                    "kindLabel": item.get("kindLabel") or "符号",
                    "root": bool(item.get("root")),
                }
                for item in (result.get("nodes") or [])
            ],
            "edges": result.get("edges") or [],
            "truncated": bool(result.get("truncated")),
            "reason": result.get("reason") or "",
        }

    def lsp_impact(
        self, path: str, line: int, char: int, depth: int | None = None
    ) -> dict[str, Any]:
        """`GET /api/lsp/impact`：引用 + 调用者按文件聚合（只读）。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().impact(
            self.agent.config,
            abs_path,
            rel,
            int(line) - 1,
            int(char),
            depth=None if depth is None else int(depth),
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "files": [],
                "totals": {},
                "truncated": False,
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "files": result.get("files") or [],
            "totals": result.get("totals") or {},
            "truncated": bool(result.get("truncated")),
            "reason": result.get("reason") or "",
        }

    def lsp_actions(self, path: str, line: int, char: int) -> dict[str, Any]:
        """`GET /api/lsp/actions`：当前位置可用的代码操作（只读列表）。"""
        paths = self.agent.paths
        abs_path = paths.check_read(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)
        result = get_manager().code_actions(
            self.agent.config, abs_path, rel, int(line) - 1, int(char)
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "actions": [],
                "total": 0,
                "truncated": False,
            }
        return {
            "available": True,
            "path": rel,
            "language": result.get("language") or "",
            "server": result.get("server") or "",
            "actions": result.get("actions") or [],
            "total": int(result.get("total") or 0),
            "truncated": bool(result.get("truncated")),
        }

    def lsp_rename_preview(
        self, path: str, line: int, char: int, new_name: str
    ) -> dict[str, Any]:
        """`POST /api/lsp/rename/preview`（E5）：算重命名的逐文件 diff，**不落盘**。

        与 `rewrite` 同一范式：返回 `token`，落盘只能靠这个 token 取服务端缓存；
        前端回传的正文一律不被信任。落盘在 `lsp_rename_apply`。
        """
        new_name = (new_name or "").strip()
        if not new_name:
            raise ValueError("新名称不能为空")
        if len(new_name) > MAX_RENAME_NAME:
            raise ValueError(f"新名称过长（上限 {MAX_RENAME_NAME} 字符）")
        if any(ch.isspace() for ch in new_name):
            raise ValueError("新名称不能包含空白字符")

        paths = self.agent.paths
        self._ensure_write_enabled()
        # 重命名会落盘，因此按**写**口径校验起点（只读检查会放过工作区内但
        # 受保护的文件，那类文件不该出现在重命名预览里）。
        abs_path = paths.check_write(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)

        result = get_manager().rename(
            self.agent.config, abs_path, rel, int(line) - 1, int(char), new_name
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "files": [],
                "edits": 0,
            }

        files: list[dict[str, Any]] = []
        for item in result.get("edits") or []:
            target = self._rename_target(item)
            if target is not None:
                files.append(target)
        total = sum(len(item["edits"]) for item in files)

        token = uuid.uuid4().hex[:16]
        with self._lock:
            self._renames[token] = {"files": files, "nameChars": len(new_name)}
        self.agent.audit.record(
            "lsp.rename.preview",
            path=rel,
            line=int(line),
            char=int(char),
            files=len(files),
            edits=total,
            # 新名称只留指纹与长度（ADR-006），不记正文
            new_name_digest=digest(new_name),
            new_name_chars=len(new_name),
        )
        return {
            "available": True,
            "token": token,
            "path": rel,
            "edits": total,
            "noChange": not total,
            "files": [
                {
                    "path": item["rel"],
                    "diff": item["diff"],
                    "added": item["added"],
                    "removed": item["removed"],
                    "edits": len(item["edits"]),
                }
                for item in files
            ],
        }

    def lsp_rename_apply(self, token: str) -> dict[str, Any]:
        """`POST /api/lsp/rename/apply`：按 token 应用重命名（E5）。

        「用户本人动作」：不走审批浮层（ADR-011），但仍受三条边界约束 ——
        运行中 409、落盘前收检查点、写审计。**先整批校验再落盘**：任一文件
        过期就整批不动，避免「改了一半」这种最难收拾的中间态。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法应用重命名，请等任务结束或先中断")
            draft = self._renames.get(token)
        if draft is None:
            raise ValueError("重命名草稿已失效，请重新生成")

        files: list[dict[str, Any]] = draft["files"]
        paths = self.agent.paths
        prepared: list[dict[str, Any]] = []
        for item in files:
            paths.check_write(item["rel"])  # 切换工作区后 token 失效，这里再兜一层
            if not item["abs"].is_file():
                raise StaleFileError(f"{item['rel']} 已不存在，重命名已失效")
            if TextDoc.load(item["abs"]).text != item["old_text"]:
                raise StaleFileError(
                    f"{item['rel']} 已被改动，重命名已失效，请重新打开后再试"
                )
            prepared.append(item)

        touched: list[str] = []
        added_total = removed_total = 0
        # 整批落盘：走事务（P1-8），任一文件写失败即把已写文件回滚为原内容。
        txn = EditTransaction(paths=paths, snapshot=self.agent.ctx.snapshot_before)
        for item in prepared:
            txn.add_overwrite(item["abs"], item["new_text"], overwrite=True)
        try:
            report = txn.commit()
        except TransactionError as exc:
            self.agent.audit.record(
                "edit.transaction",
                files_count=len(prepared),
                changed_count=0,
                added=0,
                removed=0,
                strategy="atomic",
                rolled_back=exc.rolled_back,
            )
            raise
        by_rel = {item["rel"]: item for item in prepared}
        for plan in report.changed:
            item = by_rel[plan.rel_path]
            self.agent.ctx.record_change(
                path=plan.rel_path, diff=plan.diff, added=plan.added, removed=plan.removed
            )
            self.agent.audit.record(
                "lsp.rename.apply",
                path=plan.rel_path,
                edits=len(item["edits"]),
                added=plan.added,
                removed=plan.removed,
                strategy="lsp-rename",
            )
            touched.append(plan.rel_path)
            added_total += plan.added
            removed_total += plan.removed

        with self._lock:
            self._renames.pop(token, None)
        if not touched:
            note = "重命名没有产生实际改动"
            self._record_notice(note)
            return {"ok": True, "changed": False, "files": 0, "paths": [], "notice": note}
        note = f"已应用重命名：{len(touched)} 个文件（+{added_total}/-{removed_total}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": True,
            "files": len(touched),
            "paths": touched,
            "added": added_total,
            "removed": removed_total,
            "notice": note,
        }

    # ---- 代码智能（M19 / ADR-048）：安全重构 ------------------------------
    def lsp_action_preview(
        self, path: str, line: int, char: int, action_id: str
    ) -> dict[str, Any]:
        """`POST /api/lsp/actions/preview`：算代码操作的逐文件 diff，**不落盘**。

        安全边界（ADR-048）：只接受带 `edit` 的操作；服务端 `command` 一律不执行。
        纯命令操作在列表里已被标为不可应用，这里再兜一层，避免前端绕过。
        """
        action_id = (action_id or "").strip()
        if not action_id:
            raise ValueError("缺少 actionId 参数")
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)

        result = get_manager().code_actions(
            self.agent.config, abs_path, rel, int(line) - 1, int(char), with_edit=True
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "files": [],
                "edits": 0,
            }
        action = next(
            (
                item
                for item in (result.get("actions") or [])
                if item.get("id") == action_id
            ),
            None,
        )
        if action is None:
            # 服务器重算后列表变了（例如诊断刷新）：不做模糊匹配，直接要求重取
            raise ValueError("代码操作已失效，请重新获取")
        if action.get("disabled"):
            raise ValueError(action.get("reason") or "该操作当前不可用")
        if not action.get("hasEdit"):
            raise ValueError(action.get("reason") or "该操作没有可应用的文本编辑")

        files: list[dict[str, Any]] = []
        for item in _workspace_edit_files(action.get("edit")):
            target = self._rename_target(item)
            if target is not None:
                files.append(target)
        total = sum(len(item["edits"]) for item in files)
        title = str(action.get("title") or "")

        token = uuid.uuid4().hex[:16]
        with self._lock:
            self._actions[token] = {"files": files}
        self.agent.audit.record(
            "lsp.action.preview",
            path=rel,
            line=int(line),
            char=int(char),
            files=len(files),
            edits=total,
            # 操作标题来自语言服务器（外部文本），只留指纹与长度（ADR-006）
            action_digest=digest(title),
            action_chars=len(title),
        )
        response: dict[str, Any] = {
            "available": True,
            "token": token,
            "path": rel,
            "edits": total,
            "noChange": not total,
            "files": [
                {
                    "path": item["rel"],
                    "diff": item["diff"],
                    "added": item["added"],
                    "removed": item["removed"],
                    "edits": len(item["edits"]),
                }
                for item in files
            ],
        }
        if action.get("commandIgnored"):
            response["notice"] = "已忽略服务端命令，只应用文本编辑"
        return response

    def lsp_action_apply(self, token: str) -> dict[str, Any]:
        """`POST /api/lsp/actions/apply`：按 token 应用代码操作（M19）。

        与 `lsp_rename_apply` **结构同构**，但不抽公共函数：治理面要求
        `audit.record(...)` 的事件名是字面量，传变量会被判成「无调用点的死规则」。
        两条写路径共享同一套边界：运行中 409、整批校验、事务回滚、逐文件审计。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法应用代码操作，请等任务结束或先中断")
            draft = self._actions.get(token)
        if draft is None:
            raise ValueError("代码操作草稿已失效，请重新生成")

        files: list[dict[str, Any]] = draft["files"]
        paths = self.agent.paths
        prepared: list[dict[str, Any]] = []
        for item in files:
            paths.check_write(item["rel"])
            if not item["abs"].is_file():
                raise StaleFileError(f"{item['rel']} 已不存在，代码操作已失效")
            if TextDoc.load(item["abs"]).text != item["old_text"]:
                raise StaleFileError(
                    f"{item['rel']} 已被改动，代码操作已失效，请重新打开后再试"
                )
            prepared.append(item)

        touched: list[str] = []
        added_total = removed_total = 0
        txn = EditTransaction(paths=paths, snapshot=self.agent.ctx.snapshot_before)
        for item in prepared:
            txn.add_overwrite(item["abs"], item["new_text"], overwrite=True)
        try:
            report = txn.commit()
        except TransactionError as exc:
            self.agent.audit.record(
                "edit.transaction",
                files_count=len(prepared),
                changed_count=0,
                added=0,
                removed=0,
                strategy="atomic",
                rolled_back=exc.rolled_back,
            )
            raise
        by_rel = {item["rel"]: item for item in prepared}
        for plan in report.changed:
            item = by_rel[plan.rel_path]
            self.agent.ctx.record_change(
                path=plan.rel_path, diff=plan.diff, added=plan.added, removed=plan.removed
            )
            self.agent.audit.record(
                "lsp.action.apply",
                path=plan.rel_path,
                edits=len(item["edits"]),
                added=plan.added,
                removed=plan.removed,
                strategy="lsp-code-action",
            )
            touched.append(plan.rel_path)
            added_total += plan.added
            removed_total += plan.removed

        with self._lock:
            self._actions.pop(token, None)
        if not touched:
            note = "代码操作没有产生实际改动"
            self._record_notice(note)
            return {"ok": True, "changed": False, "files": 0, "paths": [], "notice": note}
        note = f"已应用代码操作：{len(touched)} 个文件（+{added_total}/-{removed_total}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": True,
            "files": len(touched),
            "paths": touched,
            "added": added_total,
            "removed": removed_total,
            "notice": note,
        }

    # ---- 补全增强（M35-E1）：附带编辑的显式预览与应用 --------------------
    def completion_edits_preview(
        self, path: str, line: int, char: int, label: str
    ) -> dict[str, Any]:
        """`POST /api/complete/edits/preview`：算 `additionalTextEdits` 的 diff。

        只算不落盘。候选必须由「重新请求一次 LSP 补全 + label 精确匹配」得到 ——
        前端回传的编辑内容一律不被信任，token 才是唯一凭据（与重命名同一纪律）。
        """
        label = (label or "").strip()
        if not label:
            raise ValueError("缺少 label 参数")
        paths = self.agent.paths
        self._ensure_write_enabled()
        abs_path = paths.check_write(path)
        if not abs_path.is_file():
            raise ValueError(f"{paths.relative(abs_path)} 不存在或不是普通文件")
        rel = paths.relative(abs_path)

        result = get_manager().completion(
            self.agent.config,
            abs_path,
            rel,
            int(line) - 1,
            int(char),
            include_edits=True,
        )
        if not result.get("available"):
            return {
                "available": False,
                "path": rel,
                "reason": result.get("reason") or "LSP 不可用",
                "files": [],
                "edits": 0,
            }
        candidate = next(
            (
                item
                for item in (result.get("items") or [])
                if item.get("label") == label
            ),
            None,
        )
        if candidate is None:
            raise ValueError("补全候选已失效，请重新触发补全")
        edits = [
            {
                "startLine": int(edit.get("line") or 0),
                "startChar": int(edit.get("char") or 0),
                "endLine": int(edit.get("endLine") or 0),
                "endChar": int(edit.get("endChar") or 0),
                "newText": str(edit.get("newText") or ""),
            }
            for edit in (candidate.get("additionalEdits") or [])
            if isinstance(edit, dict)
        ]
        base = {"available": True, "path": rel, "edits": len(edits)}
        if not edits:
            return {**base, "token": "", "noChange": True, "files": []}

        doc = TextDoc.load(abs_path)
        new_text = _apply_lsp_edits(doc.text, edits)
        if new_text is None:
            raise ValueError("语言服务器返回的附带编辑存在重叠，已拒绝应用")
        if new_text == doc.text:
            return {**base, "token": "", "noChange": True, "files": []}

        plan = plan_overwrite(abs_path, new_text, rel_path=rel)
        files = [
            {
                "abs": abs_path,
                "rel": rel,
                "old_text": doc.text,
                "new_text": new_text,
                "diff": plan.diff,
                "added": plan.added,
                "removed": plan.removed,
                "edits": edits,
            }
        ]
        token = uuid.uuid4().hex[:16]
        with self._lock:
            self._completion_edits[token] = {"files": files}
        self.agent.audit.record(
            "edit.completion.preview",
            path=rel,
            line=int(line),
            char=int(char),
            edits=len(edits),
            files=1,
        )
        return {
            **base,
            "token": token,
            "noChange": False,
            "files": [
                {
                    "path": item["rel"],
                    "diff": item["diff"],
                    "added": item["added"],
                    "removed": item["removed"],
                    "edits": len(item["edits"]),
                }
                for item in files
            ],
        }

    def completion_edits_apply(self, token: str) -> dict[str, Any]:
        """`POST /api/complete/edits/apply`：按 token 应用附带编辑（M35-E1）。

        与 `lsp_action_apply` 结构同构：运行中 409、整批校验、事务回滚、
        检查点可撤销。事件名写字面量（治理面要求）。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法应用补全附带编辑，请等任务结束或先中断")
            draft = self._completion_edits.get(token)
        if draft is None:
            raise ValueError("补全附带编辑草稿已失效，请重新触发补全")
        files: list[dict[str, Any]] = draft["files"]
        paths = self.agent.paths
        for item in files:
            paths.check_write(item["rel"])
            if not item["abs"].is_file():
                raise StaleFileError(f"{item['rel']} 已不存在，补全附带编辑已失效")
            if TextDoc.load(item["abs"]).text != item["old_text"]:
                raise StaleFileError(
                    f"{item['rel']} 已被改动，补全附带编辑已失效，请重新触发补全"
                )

        txn = EditTransaction(paths=paths, snapshot=self.agent.ctx.snapshot_before)
        for item in files:
            txn.add_overwrite(item["abs"], item["new_text"], overwrite=True)
        try:
            report = txn.commit()
        except TransactionError as exc:
            self.agent.audit.record(
                "edit.transaction",
                files_count=len(files),
                changed_count=0,
                added=0,
                removed=0,
                strategy="atomic",
                rolled_back=exc.rolled_back,
            )
            raise
        by_rel = {item["rel"]: item for item in files}
        touched: list[str] = []
        added_total = removed_total = 0
        for plan in report.changed:
            item = by_rel[plan.rel_path]
            self.agent.ctx.record_change(
                path=plan.rel_path, diff=plan.diff, added=plan.added, removed=plan.removed
            )
            touched.append(plan.rel_path)
            added_total += plan.added
            removed_total += plan.removed

        with self._lock:
            self._completion_edits.pop(token, None)
        self.agent.audit.record(
            "edit.completion.apply",
            files=len(touched),
            added=added_total,
            removed=removed_total,
            ok=True,
        )
        if not touched:
            note = "补全附带编辑没有产生实际改动"
            self._record_notice(note)
            return {"ok": True, "changed": False, "files": 0, "paths": [], "notice": note}
        note = f"已应用补全附带编辑：{len(touched)} 个文件（+{added_total}/-{removed_total}）"
        self._record_notice(note)
        self.bus.publish(P.event(P.RUN_NOTICE, runId=self.run_id, text=note))
        return {
            "ok": True,
            "changed": True,
            "files": len(touched),
            "paths": touched,
            "added": added_total,
            "removed": removed_total,
            "notice": note,
        }

    def _rename_target(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """把一个 uri 的 edits 归一成「读旧文 → 算新文 → 出 diff」的落盘素材。

        工作区外的文件（`outside`）与不产生实际改动的文件直接跳过 ——
        前者越权，后者会污染预览列表。
        """
        path = _uri_to_path(str(item.get("uri") or ""))
        if path is None or not path.is_file():
            return None
        paths = self.agent.paths
        try:
            paths.check_write(path)
        except SandboxViolation:
            return None
        rel = paths.relative(path)
        edits = item.get("edits") or []
        doc = TextDoc.load(path)
        new_text = _apply_lsp_edits(doc.text, edits)
        if new_text is None or new_text == doc.text:
            return None
        plan = plan_overwrite(path, new_text, rel_path=rel)
        return {
            "abs": path,
            "rel": rel,
            "old_text": doc.text,
            "new_text": new_text,
            "diff": plan.diff,
            "added": plan.added,
            "removed": plan.removed,
            "edits": edits,
        }

    @staticmethod
    def _line_range(start_line: int, end_line: int, total: int) -> tuple[int, int]:
        """把 1 基、双端包含的行号转成 ``split("\\n")`` 的 0 基半开区间 [start, end)。"""
        start = max(1, int(start_line)) - 1
        end = int(end_line)
        if end <= start:  # 单行选区或参数颠倒：至少覆盖一行
            end = start + 1
        if start >= total:
            raise ValueError(f"起始行超出文件范围（文件共 {total} 行）")
        return start, min(end, total)

    # ------------------------------------------------------------------ 运行
    def resume(self, messages: list[dict[str, Any]], session_id: str | None = None) -> None:
        """恢复历史会话（A2）：用已持久化的消息重建 Agent。

        校验（workspace 一致、成组合法、非忙）由 server 层完成，这里只管
        重建本身。历史消息不再触发 on_message —— 它们已经落过盘。
        """
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("已有任务正在执行，不能恢复会话")
        config = self.config
        if session_id:
            # 「继续那个会话」语义：后续消息落回原会话，而不是 fork 新行。
            # Config 是 frozen dataclass，只能用 replace 换实例 —— 旧 Agent
            # 随即被丢弃，新旧配置不需要保持同步。
            config = replace(config, session_id=session_id)
        agent = Agent(
            config=config,
            registry=self.registry,
            client=self._client,
            constraints=self.governance.constraints if self.governance else None,
            hooks=_SessionHooks(self),
            approver=self._approve,
            should_stop=self._interrupt.is_set,
            initial_messages=messages,
        )
        with self._lock:
            self.config = config
            self.agent = agent
            self._answer = ""
            self._error = ""
            self._notices = [f"已恢复历史会话（{len(messages)} 条消息），可以继续对话。"]
        self.bus.publish(P.event(P.SESSION_READY, **self.describe()))

    def _remote_ref_resolver(self):
        """`@remote/...` 引用的解析器；未启用远端路由时返回 None。

        与本地引用一样在**提交线程、会话锁外**解析：远端不可达 / 目录未加入工作区
        只让这一条引用降级为提示，不阻断整条任务。连接与根的判定完全复用
        `RemoteRouter` —— 「右键加入的远端文件」与「模型用 read_file 读同一路径」
        因此走同一条路由，不存在两套口径。
        """
        router = getattr(self.agent, "remote_router", None)
        if router is None:
            return None

        def resolve(rtype: str, value: str) -> tuple[str, str]:
            hit = router.match(value)
            if hit is None:  # 只有 @remote/ 前缀才会进来，理论上不可达
                raise ToolError(f"无法解析远端引用：{value}")
            conn = router.store().get(hit.connection)
            if conn is None:
                raise ToolError(f"远端连接不存在：{hit.connection}")
            workspace = open_workspace(
                conn,
                allow_sensitive=self.agent.paths.allow_sensitive,
                denied_patterns=tuple(self.agent.paths.denied_patterns),
            )
            rel = hit.remote_rel()
            if rtype == "folder":
                entries = workspace.list_dir(rel)
                return hit.ns_path, _remote_listing_text(hit.ns_path, entries)
            result = workspace.read(rel, max_bytes=MAX_SCAN_BYTES)
            return hit.ns_path, "\n".join([_FILE_HEADER, result.text, _FILE_FOOTER])

        return resolve

    def submit(self, text: str, refs: list[dict[str, Any]] | None = None) -> str:
        """提交一个任务，立即返回 runId；实际执行在后台线程。

        `refs`（P0-A）是前端的「引用意图」列表，形如
        `[{"type": "file", "value": "src/app.py"}]`。正文由**后端**解析并前置
        到提示里 —— 前端只传意图，越权路径在前端根本碰不到（见 context/references）。

        不传 refs 时 prompt 与 text 逐字节相同，行为与今天一行不变。
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("任务内容为空")

        cfg = self.agent.config
        # 图片输入（N / P1-10）：只有显式开启（vision_mode != off）时才会解析图片；
        # off 时 `image` 引用逐条降级为提示（见 resolve_refs），消息仍是纯字符串。
        # 引用解析要读磁盘，放在锁外完成，避免占着会话锁做 IO。
        # 扩展引用（M35-E2）：只有显式开启才注入解析器；关闭时三个参数为 None，
        # 解析层按原四类白名单拒绝，行为与改造前一致。
        extended = bool(cfg.context_refs_extended)
        term_resolver = self.term_snapshot_get if extended else None
        web_fetcher = None
        if extended:
            from ..tools.web import fetch_text

            def _fetch_ref(url: str) -> tuple[str, str]:
                host = urllib.parse.urlsplit(url).hostname or ""
                try:
                    label, body, nbytes = fetch_text(
                        cfg, url, max_chars=cfg.tool_output_limit or 8_000
                    )
                except Exception as exc:  # noqa: BLE001 —— 逐条降级由解析层处理
                    self.agent.audit.record(
                        "refs.web",
                        host=digest(host),
                        bytes=0,
                        ok=False,
                        reason=type(exc).__name__,
                    )
                    raise
                self.agent.audit.record(
                    "refs.web", host=digest(host), bytes=nbytes, ok=True, reason=""
                )
                return label, body

            web_fetcher = _fetch_ref

        prompt, resolution = build_refs_prompt(
            self.agent.paths,
            text,
            refs,
            allow_images=cfg.vision_mode != "off",
            max_image_bytes=cfg.vision_max_image_bytes,
            remote_resolver=self._remote_ref_resolver(),
            extended=extended,
            term_resolver=term_resolver,
            web_fetcher=web_fetcher,
            docs_max_files=cfg.refs_docs_max_files,
        )
        # 无图片时保持纯字符串 —— 逐字节兼容（请求体与改造前完全一致）；
        # 有图片时组装成 parts 列表（先文字、后图片）。
        message: str | list[dict[str, Any]] = prompt
        if resolution.images:
            message = to_message_parts(prompt, resolution.images)

        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("已有任务正在执行，请等待完成或先中断")
            self._run_seq += 1
            run_id = f"run-{self._run_seq}"
            self._run_id = run_id
            self._state = P.STATE_RUNNING
            self._interrupt.clear()
            self._error = ""
            self._title_hint = text
            # 本轮用户消息的 seq 锚点：此刻消息还没落库（run 开始后才 append），
            # 但 seq 是 max+1 单调分配的，可以**预先**算出来；run 结束时用它给
            # 本轮检查点打标，界面就能把「这条提问」与「它改过的文件」对上。
            self._run_user_seq = 0
            if self.store is not None:
                try:
                    self._run_user_seq = self.store.max_seq(self.config.session_id) + 1
                except Exception:  # noqa: BLE001 — 打标失败只影响逐条回退，不影响任务
                    self._run_user_seq = 0
            # 每个新任务都从零开始：清掉上一轮残留的增量缓冲，否则上一轮回答
            # 末尾的片段会串进本轮首个增量（界面表现为「回答重复」）。
            reset = getattr(self.agent.hooks, "reset_deltas", None)
            if callable(reset):
                reset()
            self.bus.publish(
                P.event(P.RUN_STARTED, runId=run_id, prompt=text, userSeq=self._run_user_seq)
            )

            # 逐条引用解析失败降级为提示，不让整条任务失败
            for line in resolution.errors:
                note = f"引用未解析：{line}"
                self._record_notice(note)
                self.bus.publish(P.event(P.RUN_NOTICE, runId=run_id, text=note))

            thread = threading.Thread(
                target=self._worker, args=(run_id, message), name=f"vibe-{run_id}", daemon=True
            )
            self._thread = thread
        thread.start()
        return run_id

    def _worker(self, run_id: str, text: str | list[dict[str, Any]]) -> None:
        try:
            answer = self.agent.run(text)
        except LLMError as exc:
            self._finish_failed(run_id, str(exc), "llm")
        except AgentError as exc:
            self._finish_failed(run_id, str(exc), type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 — 绝不让工作线程静默死掉
            self._finish_failed(run_id, f"{type(exc).__name__}: {exc}", "internal")
        else:
            interrupted = self._interrupt.is_set()
            # 逐条回退（P3）：检查点已在 Agent.run 的 finally 里提交，这里用
            # 提交时预计算的用户消息 seq 给它打标 —— 界面按「这条提问」找到
            # 「它改过的文件」就靠 manifest 里的 userSeq（重启后依然有效）。
            # 打标失败只影响回退精度，绝不影响本轮任务本身。
            last_id = self.agent.checkpoints.last_id
            if last_id:
                try:
                    self.agent.checkpoints.annotate(last_id, self._run_user_seq)
                except Exception:  # noqa: BLE001 — 标注是尽力而为
                    pass
            with self._lock:
                self._state = P.STATE_IDLE
                self._answer = "" if interrupted else answer
            # 收尾补报一次用量（P2-17）：本轮的 `run.context` 都发在各轮**开头**，
            # 不补这一次的话预算条会停在上一次裁剪之前的中间态，看不出最终占用。
            self.bus.publish(
                P.event(P.RUN_CONTEXT, runId=run_id, **self.agent.context_stats())
            )
            if interrupted:
                self.bus.publish(P.event(P.RUN_INTERRUPTED, runId=run_id, answer=answer))
            else:
                self.bus.publish(
                    P.event(
                        P.RUN_FINISHED,
                        runId=run_id,
                        answer=answer,
                        stats=self.stats(),
                        changedFiles=self.changed_files,
                        checkpointId=self.agent.checkpoints.last_id,
                    )
                )
        finally:
            with self._lock:
                self._state = P.STATE_IDLE
                self._thread = None
                self._pending.clear()
                # 任务收尾 = 所有审批都已了结，草稿必须一起作废：留着的 token
                # 就是一段「内容来自模型、却没落盘、也再没人审」的悬挂读取面。
                self._drafts.clear()

    def _finish_failed(self, run_id: str, error: str, kind: str) -> None:
        with self._lock:
            self._state = P.STATE_IDLE
            self._error = error
        self.agent.audit.record("agent.run.failed", kind=kind, error=error[:300])
        self.bus.publish(P.event(P.RUN_FAILED, runId=run_id, error=error, kind=kind))

    def interrupt(self) -> bool:
        """请求中断。返回是否确实有任务被中断。

        三级生效，越靠前越快：

        1. **模型流式生成**：下一个 SSE 帧就断开连接（`consume_chat_sse` 的
           `should_stop`），不再等整段回答跑完；
        2. **等待中的审批**：立即释放为拒绝，不会让用户白等；
        3. **正在执行的工具**：外部掐不断（子进程/远端命令），跑完当前这一个；
           同一批里尚未执行的调用补一条「未执行」结果，保证消息序列自洽。

        历史始终以 assistant 收尾，因此停下后可以立刻接着对话。
        """
        with self._lock:
            if self._state == P.STATE_IDLE:
                return False
            self._interrupt.set()
            waiting = list(self._pending.values())

        for pending in waiting:
            pending.decision = "deny"
            pending.gate.set()
        self.agent.audit.record("agent.run.interrupt_requested")
        return True

    def end_session(self, reason: str) -> None:
        """结束当前这一段会话（在审计链上写一条 session.end）。

        切换工作区（W1）时用：旧工作区的链要有一个明确收尾，新会话会在
        **新工作区**的链上重新 session.start —— 两条链各自完整、互不污染。
        """
        with self._lock:
            record_session_end(
                self.agent.audit,
                reason=reason,
                iterations=self.agent.stats.iterations,
                duration_ms=int((time.time() - self._started_at) * 1000),
            )

    def reset(self) -> None:
        with self._lock:
            if self._state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法重置")
            # 重置即结束当前这一段会话，再开新的一段。
            # 注意：进程被强杀时不会有 session.end —— 这是刻意的取舍，
            # 不去做「退出钩子」那类不可靠的补偿；审计里靠 session.start 与
            # agent.run.* 仍然能把一段工作界定出来。
            self.end_session("reset")
            self.agent.reset()
            self.agent.ctx.written_files.clear()
            self.agent.ctx.applied_diffs.clear()
            self.agent.ctx.changes.clear()
            self.agent.ctx.read_files.clear()
            self.agent.stats = RunStats()
            self._notices.clear()
            self._rewrites.clear()
            self._renames.clear()
            self._actions.clear()
            self._drafts.clear()
            self._completions.clear()
            self._review_cache.clear()
            self._answer = ""
            self._error = ""
            self._run_seq = 0
            self._started_at = time.time()
            record_session_start(self.agent.audit, self.config)
        self.bus.publish(P.event(P.SESSION_READY, **self.describe()))

    # ------------------------------------------------------------------ 审批
    def collaboration_deliver(self, key):
        service = self.collaboration_service()
        if not self.agent.config.allow_write:
            raise AgentError("当前会话不允许写入工作区")
        def approve(project, manifest, target):
            preview = "\n".join(f"{task_id}/{item['name']} · {item['bytes']} bytes · {item['sha256']}" for task_id, _, item in manifest)
            request = ApprovalRequest(tool="collaboration_deliver", arguments={"projectId": key, "destination": str(target)},
                risk=Risk.REVIEW, reason="交付已经验收的协作成果", preview=ToolPreview(kind="text", body=preview, summary="创建新版本交付目录"))
            with self._collaboration_approval_lock:
                return self._approve(request) in {"approve", "approve_all"}
        return service.deliver(key, approve, self.agent.paths.check_write)

    def collaboration_preview_apply(self, key, target="", strategy="fail"):
        """预览落盘：只算「新增/相同/冲突」，不写工作区、不弹审批。"""
        return self.collaboration_service().preview_apply(key, target, strategy)

    def collaboration_apply(self, key, target="", strategy="fail"):
        """把已验收成果应用到工作区：写入前弹一次审批，审批后原子落盘。"""
        service = self.collaboration_service()
        if not self.agent.config.allow_write:
            raise AgentError("当前会话不允许写入工作区")
        def approve(project, files, destination, mode):
            preview = "\n".join(
                f"{item['name']} · {item['status']} · {item['bytes']} bytes · {item['sha256']}"
                for item in files
            )
            request = ApprovalRequest(
                tool="collaboration_apply",
                arguments={"projectId": key, "destination": str(destination), "strategy": mode},
                risk=Risk.REVIEW,
                reason="把已验收的协作成果应用到工作区",
                preview=ToolPreview(kind="text", body=preview,
                                    summary=f"写入 {len(files)} 个文件（{mode}）"),
            )
            with self._collaboration_approval_lock:
                return self._approve(request) in {"approve", "approve_all"}
        return service.apply(key, target, strategy, approve,
                             None if self._is_remote_workspace()
                             else self.agent.paths.check_write)

    def collaboration_rollback(self, key, record_id):
        """撤回一次落盘：还原备份、删除新增文件；文件被改过则拒绝。"""
        service = self.collaboration_service()
        if not self.agent.config.allow_write:
            raise AgentError("当前会话不允许写入工作区")
        def approve(project, files, destination, mode):
            preview = "\n".join(f"{item['name']} · 还原/删除" for item in files)
            request = ApprovalRequest(
                tool="collaboration_rollback",
                arguments={"projectId": key, "record": record_id, "destination": str(destination)},
                risk=Risk.REVIEW,
                reason="撤回上一次应用到工作区的协作成果",
                preview=ToolPreview(kind="text", body=preview, summary=f"撤回 {len(files)} 个文件"),
            )
            with self._collaboration_approval_lock:
                return self._approve(request) in {"approve", "approve_all"}
        return service.rollback(key, record_id, approve,
                                None if self._is_remote_workspace()
                                else self.agent.paths.check_write)

    def discussion_active(self) -> bool:
        """多智能体讨论是否正在跑（运行时关闭开关前的前置检查）。"""
        return self._discussion_thread is not None and self._discussion_thread.is_alive()

    def collaboration_active(self) -> bool:
        """是否有协作任务正在执行（运行时关闭开关前的前置检查）。"""
        service = self._collaboration
        return bool(service is not None and getattr(service, "active", None))

    def disable_collaboration(self) -> None:
        """关闭协作执行时释放服务与数据库句柄，下次开启按需重建。"""
        with self._collaboration_lock:
            if self._collaboration is not None:
                self._collaboration.close()
                self._collaboration = None

    def _apply_verify(self) -> dict:
        """应用后自动验证（C2 同一套命令与白名单，免审批但不免检）。

        落盘已经成功；验证结果只用于展示与审计，**不自动回滚** —— 回滚会
        覆盖用户随后的人工修改，代价远大于把失败暴露在界面上。
        """
        config = self.agent.config
        command = (getattr(config, "verify_command", "") or "").strip()
        if not command:
            return {"status": "skipped",
                    "reason": "未配置自动验证命令（VIBE_VERIFY_COMMAND 或 VIBE.md 的 verify: 行）"}
        try:
            analysis = self.agent.commands.ensure_allowed(command)
        except AgentError as exc:
            return {"status": "skipped", "command": command,
                    "reason": f"验证命令被安全策略拒绝（{exc}）"}
        timeout = max(1, int(getattr(config, "command_timeout", 60) or 60))
        started = time.monotonic()
        try:
            outcome = run_capture(
                config,
                analysis,
                command,
                timeout=timeout,
                audit=self.agent.audit,
            )
        except ExecTimeout:
            return {"status": "timeout", "command": command,
                    "reason": f"验证命令超过 {timeout}s 未结束",
                    "durationMs": int((time.monotonic() - started) * 1000)}
        except (OSError, RemoteError) as exc:
            return {"status": "skipped", "command": command,
                    "reason": f"验证命令启动失败（{exc}）"[:300]}
        output = ((outcome.stdout or "") + "\n" + (outcome.stderr or "")).strip()
        return {
            "status": "passed" if outcome.returncode == 0 else "failed",
            "command": command,
            "executable": analysis.executable,
            "exitCode": outcome.returncode,
            # 只留尾部：测试失败摘要通常在最末，且不让 long output 撑大记录。
            "outputTail": output[-4000:],
            "outputChars": len(output),
            "durationMs": int((time.monotonic() - started) * 1000),
            "at": time.time(),
        }

    def collaboration_service(self):
        from ..collaboration import CollaborationService
        from ..collaboration.agent import AgentRunner
        from ..collaboration.targets import target_for
        if not self.agent.config.collaboration_enabled:
            raise AgentError("协作执行未启用（可在设置面板开启，或设 VIBE_COLLABORATION=1）")
        with self._collaboration_lock:
            if self._collaboration is None:
                def approve(request):
                    # Existing approval UI has a single active card; serialize it.
                    with self._collaboration_approval_lock:
                        return self._approve(request)
                def emit(event):
                    self.bus.publish(event)
                    self.agent.audit.record("collaboration.state", project_id=event["projectId"],
                                            task_id=event["taskId"], state=event["taskState"] or event["state"])
                def activity(event):
                    # 子智能体每吐一次流式增量/工具事件就打个心跳：卡死判定按
                    # 「多久没进展」算，不能让慢模型下正常推进的任务被误杀。
                    # collaboration.call 是模型调用的起止（静默长调用不是卡死），
                    # 只给调度器用，不推给界面。
                    kind = event.get("type")
                    if self._collaboration is not None:
                        if kind == "collaboration.call":
                            self._collaboration.call_state(event.get("projectId"), event.get("taskId"),
                                                           phase=event.get("phase"),
                                                           timeout=event.get("timeout") or 0)
                        else:
                            self._collaboration.touch(event.get("projectId"), event.get("taskId"))
                    if kind != "collaboration.call":
                        self.bus.publish(event)
                self._collaboration = CollaborationService(self.agent.config.workspace,
                    AgentRunner(self.agent, approve, self._collaboration_constraints,
                                activity=activity, profiles=self._collaboration_profiles),
                    emit=emit, retries=self.agent.config.collaboration_retries,
                    verify=self._apply_verify, audit=self.agent.audit,
                    retention_days=self.agent.config.collaboration_apply_retention_days,
                    # 远端工作区只换「交付物落点」：记录、留底、审计仍写本机锚点。
                    target=target_for(self.agent.config, self.agent.config.workspace))
            return self._collaboration

    # ------------------------------------------------------------------ Spec（M35-D）
    def spec_service(self):
        """惰性构造 Spec 服务；未启用时抛错且**不导入** spec 包。"""
        if not self.agent.config.spec_enabled:
            raise AgentError("Spec 驱动开发未启用（设 VIBE_SPEC=1）")
        if self._spec_service is None:
            from ..spec import SpecService

            self._spec_service = SpecService(
                self.agent.config.workspace,
                verify=self._apply_verify,
                audit=self.agent.audit,
            )
        return self._spec_service

    def spec_status(self) -> dict:
        return {"enabled": True, **self.spec_service().status()}

    def spec_verify(self, slug: str = "") -> dict:
        return self.spec_service().verify_spec(slug.strip() or None)

    def _spec_plan_summary(self) -> dict | None:
        """计划卡附带的 spec 摘要。关闭/未落盘/台账损坏时一律 None。"""
        if not self.agent.config.spec_enabled:
            return None
        try:
            return self.spec_service().summary()
        except (AgentError, ValueError):
            return None

    def _state_plan(self) -> dict:
        """`describe()` 里的计划快照：刷新页面后计划卡要能原样恢复。

        M35-D：开启且存在已确认 spec 时才追加可选 `spec` 键；关闭态不变。
        """
        snapshot = self.agent.plan_snapshot()
        spec = self._spec_plan_summary()
        if spec is not None:
            snapshot["spec"] = spec
        return snapshot

    def collaboration_start(self, key: str):
        """`POST /api/collaborations/{id}/start`：启动协作执行。

        协作有自己的停止标记，主对话的「已请求中断」不该被继承 —— 否则用户
        在对话里按过一次停止后，后续每次协作写盘都会被 fail-safe 秒拒。
        只在会话空闲时清理，避免误清正在进行的那一轮主对话中断。
        """
        with self._lock:
            if self._state == P.STATE_IDLE:
                self._interrupt.clear()
        if self._is_remote_workspace():
            raise AgentError(
                "协作执行（调度子智能体产出成果）只在本地工作区运行；"
                "远端工作区可使用已验收成果的「应用 / 回滚」。"
            )
        return self.collaboration_service().start(key)

    def _approve(self, request: ApprovalRequest) -> str:
        """审批会合点。运行在 Agent 工作线程上，会阻塞到这个函数被唤醒。"""
        # 失效安全之一：已被请求中断
        if self._interrupt.is_set():
            # 记下「为什么拒绝」：否则审计里只留一条没有原因的 deny，
            # 事后只能靠排除法反推（协作写盘被秒拒就是这么发生的）。
            self.agent.audit.record(
                "approval.interrupted", tool=request.tool, decision="deny"
            )
            return "deny"

        # 审批**不依赖界面**：决定只经由 `_pending` + `resolve_approval`
        # （HTTP `POST /api/approval`）送达，SSE 仅负责实时推送 ——
        # 没有订阅者时 `bus.publish` 是 no-op，不影响这次等待。
        # API 客户端从 `GET /api/state` 的 `pendingApproval` 就能拿到
        # `approvalId`，所以「没人开界面」不等于「没人能审批」。
        # 真没人处理时由下面的超时兜底（fail-closed）。
        approval_id = uuid.uuid4().hex[:12]
        pending = _PendingApproval(
            id=approval_id, request=request, gate=threading.Event()
        )
        with self._lock:
            self._pending[approval_id] = pending
            # 协作执行的审批不隶属主对话 run：记下原状态，结束后原样还原。
            # 否则空闲会话会被置成 running 后再也回不来（界面一直显示「执行中」）。
            restore_state = self._state if self._state != P.STATE_AWAITING_APPROVAL else P.STATE_RUNNING
            self._state = P.STATE_AWAITING_APPROVAL

        self.bus.publish(
            P.event(
                P.RUN_APPROVAL,
                runId=self.run_id,
                approvalId=approval_id,
                tool=request.tool,
                arguments=_safe_arguments(request.arguments),
                risk=request.risk.value,
                reason=request.reason,
                preview=serialize_preview(request.preview),
                draftPaths=[f.path for f in request.draft],
            )
        )

        signaled = pending.gate.wait(timeout=self.approval_timeout)
        with self._lock:
            self._pending.pop(approval_id, None)
            if self._state == P.STATE_AWAITING_APPROVAL:
                self._state = restore_state
            # 审批已了结（放行 / 拒绝 / 超时都算）→ 草稿立即作废。
            # 放在**等待返回之后**而不是 resolve 里：超时这条路径也要清，
            # 而超时根本不经过 resolve_approval。
            self._revoke_drafts(approval_id)

        if not signaled:
            decision = "deny"
            self.agent.audit.record(
                "approval.timeout", tool=request.tool, timeout_s=self.approval_timeout
            )
        else:
            decision = pending.decision

        self.bus.publish(
            P.event(
                P.RUN_APPROVAL_RESOLVED,
                runId=self.run_id,
                approvalId=approval_id,
                decision=decision,
                timedOut=not signaled,
            )
        )
        return decision

    def resolve_approval(self, approval_id: str, decision: str) -> bool:
        """由 HTTP 线程调用：把用户的决定送达等待中的 Agent 线程。"""
        if decision not in P.DECISIONS:
            raise ValueError(f"非法的决定: {decision!r}")
        with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None:
                return False
            pending.decision = decision
            # 先作废草稿再放行：决定一旦成立，这份「未落盘的正文」就不该再被读到。
            # Agent 线程醒来后还会再作废一次（超时路径不走这里），两处都清才没有漏网。
            self._revoke_drafts(approval_id)
            pending.gate.set()
        # M35-F：审批结果通知。只带工具名与决定，不带参数、草稿或正文。
        try:
            approved = decision in ("approve", "approve_all")
            self.connector_notify(
                "approval.decided",
                "审批已通过" if approved else "审批已拒绝",
                fields={"tool": pending.request.tool, "status": decision},
            )
        except Exception:  # noqa: BLE001 —— 通知不参与主流程
            pass
        return True

    # ------------------------------------------------------- 草稿预览（P1-2）
    def preview_draft(self, approval_id: str) -> dict[str, Any]:
        """为「正在等着的这次审批」发一个草稿 token（同一审批幂等）。

        草稿正文来自 `ApprovalRequest.draft` —— 它是在**审批发起那一刻**算好的，
        与审批人眼前的 diff 描述同一个结果。这里只做登记，不重算、不读盘。

        抛异常的两类情况（服务端分别映射为 409 / 400）：
        `LookupError` —— 审批已结束（已批 / 已拒 / 已超时），草稿不再可用；
        `ValueError` —— 这次改动没有可渲染的文件。
        """
        with self._lock:
            pending = self._pending.get(approval_id)
            if pending is None:
                raise LookupError("该审批已结束（已批 / 已拒 / 已超时），草稿不再可用")
            if pending.draft_token:
                existing = self._drafts.get(pending.draft_token)
                if existing is not None:
                    return _draft_payload(existing, pending.draft_token)

            files = pending.request.draft
            if not files:
                raise ValueError("这次改动没有可预览的页面（只有网页类文件能生成草稿）")

            token = uuid.uuid4().hex[:16]
            primary = min((f.path for f in files), key=draft_rank)
            job: dict[str, Any] = {
                "approvalId": approval_id,
                "token": token,
                "primary": primary,
                # 正文按路径索引：HTML 引用的 CSS/JS 若在同一批改动里，
                # 取到的必须是**改后**的内容，否则「预览」会拿旧样式渲染新结构。
                "files": {f.path: f.text for f in files},
                "created": sorted(f.path for f in files if f.created),
            }
            self._drafts[token] = job
            pending.draft_token = token

        # 审计：只记 token 指纹与目标路径，不记正文（ADR-006）。
        # 「谁在什么时候看过一份未落盘的草稿」是需要留痕的，
        # 「草稿里写了什么」不需要 —— 那个内容本身就在审批 diff 里。
        self.agent.audit.record(
            "preview.draft",
            path=primary,
            token=digest(token),
            files=len(files),
            chars=sum(len(text) for text in job["files"].values()),
        )
        return _draft_payload(job, token)

    def draft_scope(self, token: str) -> dict[str, Any]:
        """取一份草稿的只读视图。失效（已撤销 / 从未存在）一律 `ValueError`。"""
        with self._lock:
            job = self._drafts.get(token)
            if job is None:
                return {}
            return {
                "approvalId": job["approvalId"],
                "primary": job["primary"],
                "files": dict(job["files"]),
                "created": list(job["created"]),
            }

    def _revoke_drafts(self, approval_id: str) -> None:
        """撤销某个审批名下的全部草稿 token（调用方需持有 `_lock`，或由 RLock 兜底）。"""
        stale = [
            token
            for token, job in self._drafts.items()
            if job.get("approvalId") == approval_id
        ]
        for token in stale:
            self._drafts.pop(token, None)

    # ------------------------------------------------------------------ 更新（M9）
    def _update_service(self) -> UpdateService:
        """按当前配置装配更新服务（懒建；options 变了就重建）。

        `client` 取治理面客户端（未接入则为 None → 只走本地镜像 S2）；
        `audit` 用 Agent 的审计实例，`update.*` 事件因此自动进同一条链；
        `run_active` 让下载前的 409 判定复用会话本来的「有任务在跑」语义。
        """
        options = UpdateOptions.from_config(self.agent.config)
        service = self._update
        if service is None or service.options != options:
            runtime = self.governance
            service = UpdateService(
                options,
                client=runtime.governance if runtime is not None else None,
                audit=self.agent.audit,
                run_active=lambda: self.state != P.STATE_IDLE,
            )
            self._update = service
        return service

    def update_check(self, *, auto: bool = True) -> dict[str, Any]:
        """`GET /api/update/check`：检查更新（只读、不下载）。

        发现有可装版本时补发 `update.available` + `run.notice`（与启动通知同一
        通道：都不是 Agent 的一轮任务，所以 `runId` 留空）。失败则发
        `update.failed`，让界面能显示「检查没成功」，而不是静默。
        """
        view = self._update_service().check(auto=auto)
        status = str(view.get("status") or "")
        if status == "available":
            note = (
                f"发现新版本 v{view.get('version')}（当前 v{view.get('currentVersion')}）"
                + ("，该版本为强制更新" if view.get("mandatory") else "")
            )
            self._record_notice(note)
            self.bus.publish(P.event(P.RUN_NOTICE, runId="", text=note))
            self.bus.publish(P.event(P.UPDATE_AVAILABLE, runId="", **view))
        elif status == "failed":
            self.bus.publish(
                P.event(
                    P.UPDATE_FAILED,
                    runId="",
                    reason=str(view.get("reason") or ""),
                    kind="check",
                )
            )
        return view

    def update_download(self, version: str = "") -> dict[str, Any]:
        """`POST /api/update/download`：下载安装包到 staging。

        与写盘路径同一纪律：**有任务在跑就 409**（下载会占带宽并写文件，
        与 Agent 的落盘/检查点争用没有好处）。校验通过后发 `update.staged`
        带 staging 路径 —— 壳拿它做形态校验后自己 spawn 安装器。
        """
        if self.state != P.STATE_IDLE:
            raise BusyError("任务执行中，请先中断或等结束再下载更新包")
        service = self._update_service()

        def on_progress(done: int, total: int) -> None:
            self.bus.publish(
                P.event(P.UPDATE_PROGRESS, version=version, done=done, total=total)
            )

        try:
            view = service.download(version=version, on_progress=on_progress)
        except AgentError as exc:
            kind = str(getattr(exc, "kind", "") or "network")
            self.bus.publish(P.event(P.UPDATE_FAILED, runId="", reason=str(exc), kind=kind))
            raise
        self.bus.publish(
            P.event(
                P.UPDATE_STAGED,
                version=str(view.get("version") or ""),
                stagingPath=str(view.get("stagingPath") or ""),
                size=int(view.get("size") or 0),
                source=str(view.get("source") or ""),
                reused=bool(view.get("reused")),
            )
        )
        return view

    def update_status(self) -> dict[str, Any]:
        return self._update_service().status()

    def update_view(self) -> dict[str, Any]:
        """`describe()` 用的精简视图：读状态文件得结论，**不联网、不检查**。

        与 `update_status()` 的区别只在字段面：这里只回界面画 chip 需要的几项，
        避免把 `lastError`/`maxSeq` 这类本机细节塞进每次 state 快照。
        """
        options = UpdateOptions.from_config(self.agent.config)
        view = self._update_service().status()
        return {
            "enabled": not options.disabled,
            "channel": str(view.get("channel") or options.channel),
            "status": str(view.get("status") or "idle"),
            "availableVersion": str(view.get("availableVersion") or ""),
            "stagedPath": str(view.get("stagedPath") or ""),
            "currentVersion": str(view.get("currentVersion") or ""),
        }

    # ------------------------------------------------------------------ 通知
    def _record_notice(self, text: str) -> None:
        with self._lock:
            self._notices.append(text)


class _SessionHooks(AgentHooks):
    """把 Agent 的内部动作翻译成事件。界面所见即此处所发。"""

    def __init__(self, session: Session) -> None:
        self.session = session
        # 增量节流状态（A1）：片段先进缓冲，攒够时间/字数再发布。
        # 片段按序拼接仍然等于全文 —— 只延迟，不丢弃。
        self._delta_buffer: list[str] = []
        self._delta_chars = 0
        self._last_flush = time.monotonic()
        self._titled = False  # 首条用户消息做会话标题（A2）
        # 思考增量缓冲（reasoning_content）：与回答同一套节流参数，但**独立一份**，
        # 免得两股文本互相串味（回答里混进半截思考、或反过来）。
        self._reason_buffer: list[str] = []
        self._reason_chars = 0
        self._last_reason_flush = time.monotonic()

    @property
    def _bus(self) -> EventBus:
        return self.session.bus

    @property
    def _run_id(self) -> str:
        return self.session.run_id

    def reset_deltas(self) -> None:
        """新任务开始：清掉上一轮残留的增量缓冲。

        必须清 —— 残留会把「上一轮回答末尾的片段」拼进下一轮的首个增量，
        界面上看起来就像上一轮回答又被重播了一遍（跨轮串味）。缓冲跨轮驻留
        在同一个 hooks 实例上，而每个新任务都该从零开始。
        """
        self._delta_buffer.clear()
        self._delta_chars = 0
        self._last_flush = time.monotonic()
        self._reason_buffer.clear()
        self._reason_chars = 0
        self._last_reason_flush = time.monotonic()

    def flush_deltas(self) -> None:
        """把回答缓冲的残留立即发布。工具调用/收口前调用，保证不丢字。"""
        if not self._delta_buffer:
            return
        piece = "".join(self._delta_buffer)
        self._delta_buffer.clear()
        self._delta_chars = 0
        self._last_flush = time.monotonic()
        self._bus.publish(
            P.event(P.RUN_ASSISTANT_DELTA, runId=self._run_id, text=piece)
        )

    def _flush_reasoning(self) -> None:
        """把思考缓冲的残留立即发布（与 flush_deltas 同范式）。"""
        if not self._reason_buffer:
            return
        piece = "".join(self._reason_buffer)
        self._reason_buffer.clear()
        self._reason_chars = 0
        self._last_reason_flush = time.monotonic()
        self._bus.publish(
            P.event(P.RUN_REASONING_DELTA, runId=self._run_id, text=piece)
        )

    def on_iteration(self, index: int, total: int) -> None:
        self._bus.publish(
            P.event(P.RUN_ITERATION, runId=self._run_id, index=index, total=total)
        )

    def on_assistant_delta(self, text: str) -> None:
        if not text:
            return
        self._delta_buffer.append(text)
        self._delta_chars += len(text)
        now = time.monotonic()
        if (
            now - self._last_flush >= DELTA_FLUSH_INTERVAL
            or self._delta_chars >= DELTA_FLUSH_CHARS
        ):
            self.flush_deltas()

    def on_reasoning_delta(self, text: str) -> None:
        """模型思考（reasoning）增量：与回答同款节流，发独立事件。

        纯呈现，不落盘、不进会话库 —— 刷新页面靠会话快照补齐（reasoning 属
        运行态，与 `run.plan` 同理，不进消息历史）。
        """
        if not text:
            return
        self._reason_buffer.append(text)
        self._reason_chars += len(text)
        now = time.monotonic()
        if (
            now - self._last_reason_flush >= DELTA_FLUSH_INTERVAL
            or self._reason_chars >= DELTA_FLUSH_CHARS
        ):
            self._flush_reasoning()

    def on_message(self, message: dict[str, Any]) -> None:
        """会话持久化（A2）：每条真实消息同步追加进 SQLite。

        落盘失败不弄死会话 —— 记一条提醒就继续（审计在，正文丢了可接受）。
        """
        store = self.session.store
        if store is None:
            return
        config = self.session.config
        role = str(message.get("role") or "")
        content = message.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False) if content is not None else ""
        extra = {k: v for k, v in message.items() if k not in ("role", "content")}
        meta = json.dumps(extra, ensure_ascii=False) if extra else None

        title: str | None = None
        if role == "user" and not self._titled:
            self._titled = True
            # 标题优先用用户原文（run.started 的 prompt）：带引用块的前置提示
            # 若拿来当标题，会变成「[引用上下文] …」，既没信息量又千篇一律。
            base = self.session._title_hint.strip() or content.strip()
            lines = base.splitlines()
            title = (lines[0] if lines else base)[:40]

        try:
            store.append_message(
                config.session_id,
                workspace=str(config.workspace),
                model=config.model,
                role=role,
                content=content,
                tool_meta=meta,
                title=title,
            )
        except Exception as exc:  # noqa: BLE001 — 落盘失败绝不弄死会话
            self.on_notice(f"会话落盘失败：{type(exc).__name__}: {exc}")

    def on_tool_call(self, call: Any, risk: Risk, reason: str) -> None:
        # 本轮文本先补齐再上卡片：否则本轮末尾滞留缓冲的片段会拖到下一轮，
        # 界面上表现为「回答被截断 + 尾巴串到后面」。
        self.flush_deltas()
        self._bus.publish(
            P.event(
                P.RUN_TOOL_CALL,
                runId=self._run_id,
                callId=call.id,
                tool=call.name,
                arguments=_safe_arguments(call.arguments),
                risk=risk.value,
                reason=reason,
            )
        )

    def on_tool_result(self, call: Any, result: ToolResult) -> None:
        body, clipped = _clip(result.content)
        self._bus.publish(
            P.event(
                P.RUN_TOOL_RESULT,
                runId=self._run_id,
                callId=call.id,
                tool=call.name,
                ok=result.ok,
                content=body,
                clipped=clipped,
                diff=result.diff[:MAX_PREVIEW_BYTES],
                meta={k: v for k, v in result.meta.items() if _jsonable(v)},
            )
        )

    def on_tool_output(self, call: Any, stream: str, chunk: str) -> None:
        """命令流式输出：把 `run_command` 子进程的增量片段转发给界面。

        与 on_assistant_delta 同定位 —— **纯呈现**：不落盘、不进会话库，
        刷新页面靠快照补齐；最终结果仍以 on_tool_result 为准（覆盖式收口）。
        文本经 `_clip` 限幅，防止单块异常巨大。
        """
        body, clipped = _clip(chunk)
        self._bus.publish(
            P.event(
                P.RUN_TOOL_OUTPUT,
                runId=self._run_id,
                callId=call.id,
                tool=call.name,
                stream=stream,
                text=body,
                clipped=clipped,
            )
        )

    def on_subagent(self, event: dict[str, Any]) -> None:
        """子 Agent 进度（M3）：把一次 `task` 委派的生命周期帧转发给界面。

        `callId` 关联父侧 `task` 工具卡片，界面据此把子列表归位。**只转发元数据**：
        `event` 由 `Agent._delegate` / `_SubAgentHooks` 组装，里面没有子 Agent 正文
        （正文只随 `task` 工具的返回值回到父上下文，经 `wrap_untrusted` 包裹）。
        """
        self._bus.publish(P.event(P.RUN_SUBAGENT, runId=self._run_id, **event))

    def on_notice(self, text: str) -> None:
        self.session._record_notice(text)
        self._bus.publish(P.event(P.RUN_NOTICE, runId=self._run_id, text=text))

    def on_plan(self, steps: list[dict[str, Any]], revision: int) -> None:
        """计划更新（P2-12）：转发模型给出的完整步骤表。

        不节流：与 delta 不同，计划一次只有一个版本，且每次更新都是用户
        该看到的状态跃迁（「第 2 步做完了」），攒着发只会让界面看起来卡住。
        M35-D：开启且存在已确认 spec 时附带 spec 摘要（可选键，关闭态不变）。
        """
        payload = {"runId": self._run_id, "steps": steps, "revision": revision}
        spec = self.session._spec_plan_summary()
        if spec is not None:
            payload["spec"] = spec
        self._bus.publish(P.event(P.RUN_PLAN, **payload))

    def on_context(self, stats: dict[str, Any]) -> None:
        """上下文用量（P2-17）：每轮**裁剪之后**转发一次。

        不节流：一轮最多一条，且它表达的是「这一轮模型真正看到的长度」，
        攒着发只会让预算条落后于实际（同 on_plan 的理由）。
        """
        self._bus.publish(P.event(P.RUN_CONTEXT, runId=self._run_id, **stats))


# --------------------------------------------------------------------------- 工具
def _jsonable(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool, type(None), list, dict))


def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """参数可能带超大字段（如 write_file 的整份内容），裁剪后再进事件流。"""
    out: dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        if isinstance(value, str) and len(value) > 4_000:
            out[key] = value[:4_000]
            out[f"{key}__clipped"] = True
        elif _jsonable(value):
            out[key] = value
        else:
            out[key] = str(value)
    return out


def _draft_payload(job: dict[str, Any], token: str) -> dict[str, Any]:
    """草稿的对外描述。**不含正文** —— 正文只经 `/preview-draft/<token>/…` 取。

    这样「列有哪些草稿文件」与「读某一份草稿」是两个权限面：前者只暴露路径，
    后者才给内容，且必须带 token。
    """
    return {
        "token": token,
        "primary": job["primary"],
        "paths": sorted(job["files"]),
        "created": list(job["created"]),
    }


def _approval_payload(pending: _PendingApproval) -> dict[str, Any]:
    request = pending.request
    return {
        "approvalId": pending.id,
        "tool": request.tool,
        "arguments": _safe_arguments(request.arguments),
        "risk": request.risk.value,
        "reason": request.reason,
        "preview": serialize_preview(request.preview),
        # 有草稿可看时才给路径 —— 界面据此决定要不要显示「预览效果」。
        # 只给路径，不给内容：内容要单独向 /api/preview/draft 换 token 才拿得到。
        "draftPaths": [f.path for f in request.draft],
    }


__all__ = [
    "BusyError",
    "Session",
    "StaleFileError",
    "serialize_preview",
]
