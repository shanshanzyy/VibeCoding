"""本机 HTTP 服务：桌面界面与 Agent Core 之间的唯一通道。

用标准库 `http.server` 手写，不引入 FastAPI/uvicorn —— 理由是这层只需要
「几个静态文件 + 一个 SSE 流 + 几个 JSON 接口」，而引入一个 Web 框架会把
M0 好不容易守住的「零依赖、内网离线可跑」优势丢掉。

三个必须做对的细节：

1. **SSE 用分块传输（chunked）而不是靠关闭连接分帧。** 后者在 HTTP/1.1 下虽然
   合法，但每次断流都要靠 EOF 判定，重连语义很差；chunked 才是正确做法。
2. **支持 `since` / `Last-Event-ID` 补齐。** 用户刷新页面时，靠总线的历史回放
   把漏掉的事件补上，而不是从空白开始。
3. **客户端断开必须能感知。** SSE 线程阻塞在队列上等事件，如果不管，
   用户每刷新一次页面就多留一个僵尸线程。写入失败即退出并退订。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import uuid
import webbrowser
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import __version__
from .. import gitinfo
from ..config import Config
from ..diagnostics import LOGS, TIMING
from ..context import (
    MAX_REF_ITEMS,
    iter_workspace_dirs,
    iter_workspace_files,
    iter_workspace_symbols,
)
from ..errors import AgentError, ConfigError, LLMError, SandboxViolation
from ..governance.client import GovernanceError
from ..governance.runtime import is_config_locked
from ..llm.openai_compat import OpenAICompatClient, probe_endpoint
from ..preview_media import (
    PREVIEW_MAX_BYTES,
    PREVIEW_MIME,
    mime_for,
    validate_external_preview_url,
)
# 只导入异常类型（不导入 remote 其它模块）：`remote.errors` 不依赖任何项目内模块，
# 不会把 host → remote → tools 的链路拉成环。P3 的转发端点靠 `kind` 映射状态码。
# M13 的远程工作区同理 —— 用到的 `remote.anchor` / `remote.store` / `remote.workspace`
# 都在**函数内**延迟导入，理由同上（host ↔ remote 双向可达）。
from ..remote.errors import RemoteError
from ..remote.roots import PREFIX, normalize_sub
from ..tools import ToolRegistry
from ..tools.symbols import KIND_TYPE
from .bus import EventBus
from .files import (
    FileAccessError,
    build_tree,
    list_dirs,
    read_text_file,
)
from .security import Forbidden, HostGuard
from .session import BusyError, Session, StaleFileError
from .settings import (
    effective_agent_mode_overrides,
    effective_approval_overrides,
    effective_completion_overrides,
    effective_mcp_overrides,
    effective_model_overrides,
    effective_vision_overrides,
    effective_web_overrides,
    env_locked_fields,
    distribution_settings,
    load_settings,
    save_settings,
    settings_path,
)
from .model_profiles import (
    find_profile,
    load_profiles,
    public_view as profiles_public_view,
    profiles_path,
    save_profiles,
    upsert_profile,
)
from .store import SessionStore, default_session_db_path, validate_message_group
from . import protocol as P

UI_DIR = Path(__file__).parent / "ui"
MAX_BODY_BYTES = 1 << 20  # 1 MiB
KEEPALIVE_SECONDS = 15


def _require_bool(value: Any, field: str) -> bool:
    """设置项里的布尔字段：只收真正的 JSON bool，不吃 "true" / 1 这类松散写法。"""
    if not isinstance(value, bool):
        raise ValueError(f"{field} 必须是 true 或 false")
    return value


def _require_int_range(value: Any, field: str, low: int, high: int) -> int:
    """设置项里的整数字段：必须是 [low, high] 内的整数（显式拒绝 bool 混入）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} 必须是整数")
    if not (low <= value <= high):
        raise ValueError(f"{field} 需在 {low}~{high} 之间")
    return value


def _mask_key(key: str) -> str:
    """密钥只回末 4 位。GET / POST 设置接口共用同一口径，响应里绝不出现明文。"""
    return ("•" * max(0, len(key) - 4) + key[-4:]) if key else ""


def _distribution_policy() -> dict[str, Any]:
    """用户级分发策略（密钥 + 强制签名），供设置面板只读展示。"""
    try:
        return distribution_settings()
    except Exception:  # noqa: BLE001 — 设置读取失败不该拖垮整个设置页
        return {"key": "", "require_signed": False}


def _body_flag(body: dict[str, Any], *names: str) -> bool | None:
    """从请求体里取一个布尔字段（`names` 里任一命中即取）。

    界面用 camelCase（`allowWrite`），而连接对象用 snake_case（`allow_write`）——
    两种写法都收，是因为这个端点两边都会被调：面板提交用前者，脚本/CLI 用后者。
    **没给就回 None**（=「这一项不改」），而不是回 False —— 否则「只想打开可写」
    会被静默地读成「同时把可执行关掉」。
    """
    for name in names:
        if name in body:
            value = body[name]
            if not isinstance(value, bool):
                raise ValueError(f"{name} 必须是 true 或 false")
            return value
    return None


def _update_error_kind(exc: BaseException) -> str:
    """把更新链路的异常归类成前端可判别的 `kind`（见 errors.UpdateError）。

    非 UpdateError 的 AgentError 一律归 `network`：能走到这里的多半是传输层
    或权限层问题，归错类只会让界面显示错文案，不会改变「没装上」这个事实。
    """
    kind = str(getattr(exc, "kind", "") or "")
    return kind or "network"


def _update_error_status(exc: BaseException) -> HTTPStatus:
    """更新链路的异常 → HTTP 状态码。

    `state`（禁用、已有任务在跑）是「现在不行」→ 409；`no_release`/`shape`
    （没有可下版本、来源给的东西不成形）是请求侧问题 → 400；`signature`/
    `sha256`/`size`/`network` 是**上游给的东西不可信**→ 502（不是 500：
    本机没坏，坏的是来源）。
    """
    kind = _update_error_kind(exc)
    if kind == "state":
        return HTTPStatus.CONFLICT
    if kind in ("no_release", "shape"):
        return HTTPStatus.BAD_REQUEST
    return HTTPStatus.BAD_GATEWAY


def _remote_error_status(exc: BaseException) -> HTTPStatus:
    """远程链路异常 → HTTP 状态码（照 `_update_error_status` 的范式）。

    `notfound`（远端没这个文件）→ 404；`unreachable` / `transport`（链路不通、
    超时、执行超时）→ 502（本机没坏，坏的是链路那一段）；`auth` / `hostkey` /
    `config` / `remote` / `integrity` 归 400 —— 归类只影响界面文案与提示方式，
    不改变「这次没成功」这个事实。
    """
    kind = str(getattr(exc, "kind", "") or "")
    if kind == "notfound":
        return HTTPStatus.NOT_FOUND
    if kind in ("unreachable", "transport"):
        return HTTPStatus.BAD_GATEWAY
    return HTTPStatus.BAD_REQUEST


# 界面的内容安全策略。
# 界面里会渲染 Agent 读到的代码、模型输出 —— 这些内容本质上不可信，
# 因此把能加载的资源锁死在同源：即便某个环节被注入，
# 也无法让页面去外部地址取脚本或把数据外发。
# connect-src 'self' 同时覆盖了 fetch 与 EventSource。
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

# 预览响应（GET /preview/…）专用的 CSP。
# 预览页是**工作区里的用户文件**（可能被 Agent 改过），与界面同源；因此把网络
# 出口焊死：`connect-src 'none'` 让它无法 fetch/XHR/beacon 到本机 API 或外网，
# `form-action 'none'` 挡表单外发，`frame-ancestors 'self'` 只允许被自家编辑器内嵌。
# 代价是预览页自己发起的前端请求也被拦（本功能定位是「看渲染结果」，不是跑应用），
# 这是刻意取舍。
PREVIEW_CSP = (
    "default-src 'self' data: blob:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "media-src 'self' data:; "
    "connect-src 'none'; "
    "base-uri 'self'; "
    "form-action 'none'; "
    "frame-ancestors 'self'"
)


# ---------------------------------------------------------------------------
# 真实应用预览（P2 / ADR-039）：把**本机 dev server** 嵌进预览面板
#
# 隔离来自**跨源**，不是来自 CSP：预览帧是 `http://127.0.0.1:<另一端口>`，
# 与界面不同源 → 它读不到 `/api/*`（同源策略拦跨源读取），也读不到父页 DOM。
# 所以这里放宽的只有一条：**能不能把环回地址放进 iframe**。
#
# 三个"只"字必须同时成立，缺一条这功能就该退回静态预览：
#   1. 只放宽 `frame-src` —— 其它指令一律从 `CSP` **派生**，不手抄第二份。
#      两份手写的 CSP 必然漂移，而漂移的方向通常是"不知不觉少了一条限制"。
#   2. 只放宽到 `127.0.0.1`（不含 `localhost`、`[::1]`、`*`）。
#      地址校验（validate_external_preview_url）也**只收**这一种形态：
#      校验放行的集合 ⊆ CSP 放行的集合，不给"填得进、渲染不出来"的白屏留口子。
#   3. 只在 `preview_external` 打开时生效 —— 默认关时 `_serve_static` 发的仍是
#      原封不动的 `CSP`，逐字节一致。
# ---------------------------------------------------------------------------
_EXTERNAL_PREVIEW_FRAME_SRC = "frame-src 'self' http://127.0.0.1:*;"


def csp_with_external_preview() -> str:
    """父页 CSP + 「允许内嵌环回地址」（P2）。关着门控时**不要**调这个函数。

    从 `CSP` 派生而非另写一份常量：将来 `CSP` 增减指令，这里自动跟随。
    万一定位不到 `frame-src`（`CSP` 被改过），**fail closed** —— 原样返回未放宽
    的 CSP。宁可这个功能不起作用，也不能悄悄放行一段没人审过的策略。
    """
    marker = "frame-src 'self';"
    if marker not in CSP:
        return CSP
    return CSP.replace(marker, _EXTERNAL_PREVIEW_FRAME_SRC)


_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

# 预览（O1）允许的 MIME 白名单 —— 只放**文本/web 资源**。
# 刻意不含 .exe/.dll/.zip 等可执行或打包格式：预览是「读渲染」，不是分发二进制。
#
# 清单本体在 `preview_media.py`：`GET /preview-draft/…` 与工具层的草稿预演
# 都要看同一份，两处各写一遍必然漂移（详见该模块头部）。
_PREVIEW_MIME = PREVIEW_MIME

# 单次预览响应的体积上限。静态资源超过这个量级多半是误点/误配，直接回 413。
# 草稿与静态预览共用同一上限：两者走同一个 iframe。
_PREVIEW_MAX_BYTES = PREVIEW_MAX_BYTES

# `/api/visual/check` 的请求体上限：base64 截图会比原始字节大 4/3，
# 再留一点 JSON 外壳余量（与上传图片同一口径）。
_VISUAL_MAX_BODY_BYTES = (8 << 20) * 4 // 3 + 65536
# `/api/upload-file` 的上限：附件原始字节 20 MB（与 session.UPLOAD_MAX_BYTES 同口径），
# base64 放大 4/3 后再留一点 JSON 外壳余量。
_UPLOAD_MAX_BODY_BYTES = (20 << 20) * 4 // 3 + 65536

# 上下文引用（P0-A）支持的意图类型。正文一律由后端解析，这里只认「意图」。
# 这三种同时也是 `/api/refs` 的**候选**类型（能在工作区里扫出来）。
_REF_TYPES = ("file", "folder", "symbol")
# `validate_refs` 额外接受 `image`（N/P1-10）：图片来自 `/api/upload-image` 上传，
# 不是扫描候选，因此不列入上面那份（否则 `/api/refs?type=image` 会是个空接口）。
_REF_VALUE_TYPES = _REF_TYPES + ("image",)
# 扩展引用（M35-E2）：只在 `context_refs_extended` 开启时接受。
# `web` 没有可扫描的候选（由用户手填 URL），`term` / `docs` 走 `/api/refs` 候选。
_EXTENDED_REF_TYPES = ("term", "web", "docs")
_MAX_REF_VALUE_CHARS = 500


def validate_refs(raw: Any, *, extended: bool = False) -> list[dict[str, str]]:
    """校验前端的引用意图列表。形状非法即 `ValueError`（由统一入口回 400）。

    刻意严格：前端 bug 应该当场暴露，而不是被静默丢弃后让人以为
    「我明明 @ 了那个文件」。正文不在这里读 —— 那是 `context.resolve_refs`
    经 `PathGuard` 的事。

    ``extended`` 开启后才额外接受 term / web / docs；关闭时错误文案与改造前一致。
    """
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list):
        raise ValueError("refs 必须是数组")
    if len(raw) > MAX_REF_ITEMS:
        raise ValueError(f"refs 过多（上限 {MAX_REF_ITEMS}）")

    allowed = _REF_VALUE_TYPES + (_EXTENDED_REF_TYPES if extended else ())
    cleaned: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"refs[{index}] 必须是对象")
        rtype = str(item.get("type") or "").strip().lower()
        value = str(item.get("value") or "").strip()
        if rtype not in allowed:
            raise ValueError(
                f"refs[{index}].type 非法：{rtype!r}（仅 {'/'.join(allowed)}）"
            )
        if not value:
            raise ValueError(f"refs[{index}].value 不能为空")
        if len(value) > _MAX_REF_VALUE_CHARS:
            raise ValueError(f"refs[{index}].value 过长（上限 {_MAX_REF_VALUE_CHARS} 字符）")
        cleaned.append({"type": rtype, "value": value})
    return cleaned


# 生成 commit message 时送给模型的 diff 上限。gitinfo 侧已截断到 400k，
# 但那个量级会直接把上下文冲掉 —— 这里只回答「改了什么」，细节不必进提示。
_COMMIT_DIFF_CHARS = 12_000
_COMMIT_FILE_LIMIT = 40


def build_commit_prompt(
    branch: str, entries: list[dict[str, Any]], recent: list[dict[str, Any]], diff: str
) -> str:
    """拼 commit message 的提示。

    刻意把「最近提交」一起喂进去：仓库既有的写法（`fix:` 前缀、中文还是英文）
    只能从历史里读出来，否则生成的 message 风格与仓库格格不入。
    """
    lines = [
        "你是 git 提交信息助手。根据下面的仓库改动，写一条提交信息。",
        "要求：",
        "1. 第一行是祈使句摘要，不超过 72 个字符，语言与最近提交保持一致；",
        "2. 需要时空一行后写 2-4 条要点，说明「为什么改」而不只是「改了什么」；",
        "3. 只输出提交信息本身：不要解释、不要代码围栏、不要引号包裹。",
        "",
        f"当前分支：{branch or '(未知)'}",
    ]
    if recent:
        lines.append("最近提交（对齐既有风格）：")
        lines.extend(f"  {item.get('short', '')} {item.get('subject', '')}" for item in recent)
    if entries:
        lines.append(f"改动文件（{len(entries)} 个）：")
        lines.extend(f"  {item['status']:<2} {item['path']}" for item in entries[:_COMMIT_FILE_LIMIT])
        if len(entries) > _COMMIT_FILE_LIMIT:
            lines.append(f"  …还有 {len(entries) - _COMMIT_FILE_LIMIT} 个")
    if diff:
        clipped = diff[:_COMMIT_DIFF_CHARS]
        if len(diff) > _COMMIT_DIFF_CHARS:
            clipped += "\n…（diff 已截断）"
        lines.append("改动 diff：")
        lines.append(clipped)
    return "\n".join(lines)


def strip_code_fence(text: str) -> str:
    """去掉模型习惯性加上的 ``` 围栏。"""
    body = (text or "").strip()
    if not body.startswith("```"):
        return body
    lines = body.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


class ServerContext:
    """一次服务进程的全部共享状态。

    工作区切换（W1）放在这里，因为它是**唯一**同时持有「当前会话 + store +
    工具注册表」的对象 —— 重建一套上下文所需的材料都在手上，界面与桌面壳
    因此可以共用同一个 API（POST /api/workspaces/open）。
    """

    def __init__(
        self,
        session: Session,
        guard: HostGuard,
        *,
        verbose: bool = False,
        store: SessionStore | None = None,
        registry: ToolRegistry | None = None,
        client: Any = None,
    ) -> None:
        self.session = session
        self.guard = guard
        self.verbose = verbose
        self.shutdown = threading.Event()
        self.store = store
        self.registry = registry
        self.client = client
        self._switch_lock = threading.Lock()

    @property
    def bus(self) -> EventBus:
        return self.session.bus

    def workspace_view(self) -> dict[str, Any]:
        """最近工作区列表（W1）：当前工作区恒排第一。

        来源刻意是会话库而不是某个独立配置 —— 浏览器开不了原生目录对话框，
        壳与浏览器的「最近」必须来自同一个真源，否则两边会漂移。
        已不存在的目录直接剔掉（选了也打不开，留着只是噪音）。
        """
        current = str(self.session.config.workspace)
        items: list[dict[str, Any]] = [{"path": current, "current": True, "updatedAt": ""}]
        seen = {current}
        if self.store is not None:
            try:
                rows = self.store.list_workspaces(limit=20)
            except Exception:  # noqa: BLE001 — 列历史失败不该让「切换工作区」整个用不了
                rows = []
            for row in rows:
                path = str(row.get("path") or "")
                if not path or path in seen or not Path(path).is_dir():
                    continue
                seen.add(path)
                items.append(
                    {"path": path, "current": False, "updatedAt": row.get("updatedAt") or ""}
                )
        return {
            "current": current,
            "workspaces": items[:12],
            # 远程工作区（M13 / ADR-042）：与本机列表并列返回，界面据此决定要不要
            # 渲染「远程目录」页签。这是**只读列表**，门控关时它照样存在（为空），
            # 真正受 `VIBE_REMOTE` 管的是「能不能切过去」。
            "remoteEnabled": bool(getattr(self.session.config, "remote_enabled", False)),
            "remoteWorkspaces": self._anchors(),
        }

    def _anchors(self) -> list[dict[str, Any]]:
        """本机已用过的远程工作区锚点。**列表失败一律当空** —— 少几条候选不该
        让「切换工作区」整个弹窗挂掉（真正的原因用户也不关心）。"""
        try:
            from ..remote.anchor import list_anchors

            return list_anchors()
        except Exception:  # noqa: BLE001 — 同上
            return []

    def switch_workspace(self, path: str, *, remote: dict[str, Any] | None = None) -> dict[str, Any]:
        """切到另一个工作区：优雅重启一套上下文（新会话、新审计链、新 jail）。

        两个互斥的目标，**不能同时给**：

        - `path` —— 本机目录（W1 既有行为，一字未改）；
        - `remote` —— 远程工作区（M13 / ADR-042）：`{connection, sub}`，见
          `_switch_remote_workspace`。切换后 `Config.workspace` 指向内核生成的
          **本机锚点目录**，而模型的文件操作全部落在远端。

        为什么不能原地改 `Config.workspace`：它在启动时就绑定了 PathGuard、
        检查点目录与审计哈希链（`<workspace>/.vibe/audit.jsonl`）。原地改一个
        字段会让「审计链已推进」与「jail 已换根」两个事实互相矛盾 —— 所以这里
        换的是**整个 Session**，旧的那套原样收尾后丢弃。

        总线刻意复用：已经连着的 SSE（浏览器标签页、桌面窗口）不掉线，
        切换完成后由一条 `session.ready` 把新全貌推给所有订阅者。
        """
        if remote is not None:
            if str(path or "").strip():
                raise ValueError("path 与 remote 互斥：一次只能切到一个目标")
            return self._switch_remote_workspace(remote)
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("工作区路径为空")
        target = Path(raw).expanduser()
        if not target.is_dir():
            raise ValueError(f"工作区不是目录或不存在：{target}")

        with self._switch_lock:
            current = self.session
            if current.state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法切换工作区，请先中断或等任务结束")
            target = target.resolve()
            if str(target) == str(current.config.workspace):
                return {
                    "ok": True,
                    "switched": False,
                    "workspace": str(target),
                    "sessionId": current.config.session_id,
                    "reason": "已经是当前工作区，未做切换",
                }

            # 旧会话收尾：在**旧**工作区的链上留一条明确的 session.end。
            current.end_session("workspace_switch")
            # 再停掉它的后台资源（索引 watch 线程）：旧 Session 会被丢弃，
            # 但线程不会自己消失 —— 不停就留下一个轮询废弃目录的孤儿线程。
            current.close()

            # Config 是 frozen dataclass，只能 replace 出新实例；会话 ID 一并换掉 ——
            # 新工作区是一段新对话，不该续写旧会话的落盘行。
            #
            # `remote_workspace` 必须**显式清空**：从远程工作区切回本机目录时不清，
            # 模型的文件操作会继续打到远端，而 jail 已经换成本机目录 —— 那是「看起来
            # 一切正常、实则改错地方」的最坏情形。`remote_config` 反而不清：它此刻
            # 指向用户真正在用的那份连接清单（见决策 13），同一份清单两边都该看到。
            new_config = replace(
                current.config,
                workspace=target,
                session_id=uuid.uuid4().hex[:12],
                remote_workspace="",
            )
            session = Session(
                new_config,
                bus=current.bus,
                registry=self.registry,
                store=self.store,
                client=self.client,  # None = 由 Session 按新配置重新装配治理面
            )
            self.session = session

        self.bus.publish(P.event(P.SESSION_READY, **session.describe()))
        return {
            "ok": True,
            "switched": True,
            "workspace": str(target),
            "sessionId": new_config.session_id,
        }

    def _switch_remote_workspace(self, spec: object) -> dict[str, Any]:
        """切到**远程工作区**（M13 / ADR-042）：把远端某个目录当成工作区。

        **「先连后切」**：顺序刻意是
        ① 目标真能用（连得上 + 能力探测过 + 目标子目录 ls 得出来）
        ② 建本机锚点
        ③ 才优雅重启会话。
        任何一步失败，**旧会话原封不动** —— 绝不进入「工作区切过去了、但一条
        远端命令都打不出去」的半成品状态。

        ① 走的是进程级 `open_workspace` 而不是会话级 `RemoteSessions`：后者 `_swap()`
        会**先把活动连接关掉**再去握手，于是「验证失败」会顺手断掉用户正在用的
        那条连接 —— 那是验证流程不该有的副作用。代价是这里若不成功，那条 ssh
        传输会留在缓存里一小会儿（ControlPersist 到期自动退），可以接受。
        """
        if not isinstance(spec, dict):
            raise ValueError("remote 需为 JSON 对象（connection / sub）")
        cfg = self.session.config
        if not getattr(cfg, "remote_enabled", False):
            raise ValueError("远程工作面未启用（VIBE_REMOTE=0），无法切到远程目录")

        from ..remote.anchor import ensure_anchor
        from ..remote.store import load_store, store_path_for
        from ..remote.workspace import open_workspace

        name = str(spec.get("connection") or "").strip()
        if not name:
            raise ValueError("远程目录缺少连接名（connection）")
        try:
            sub = normalize_sub(str(spec.get("sub") or "").strip())
        except AgentError as exc:
            raise ValueError(str(exc)) from exc

        store = load_store(cfg)
        conn = store.get(name)
        if conn is None:
            available = "、".join(store.names()) or "（无）"
            raise ValueError(f"未找到名为 {name!r} 的远程连接。可用连接：{available}")
        # 本机侧校验要先做（私钥在不在、写法合不合法）—— 这时候还没连网。
        try:
            conn.validate()
        except AgentError as exc:
            raise ValueError(f"连接 {name} 配置有问题：{exc}") from exc

        try:
            workspace = open_workspace(conn)
            # 目标子目录要**真的存在**：一次远端 ls 同时验证了「连得上」与「目录在」。
            # 这里刻意**不关**传输 —— 紧接着新会话 open 同名连接会命中同一条缓存，
            # 于是验证的那次握手被复用掉了。
            workspace.list_dir(sub)
        except AgentError as exc:
            raise ValueError(f"无法使用 {name} 上的目录 {sub or '/（连接 root 本身）'}：{exc}") from exc

        ns_root = f"{PREFIX}{name}" + (f"/{sub}" if sub else "")
        anchor = Path(ensure_anchor(name, sub, ns_path=ns_root)).resolve()

        with self._switch_lock:
            current = self.session
            if current.state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法切换工作区，请先中断或等任务结束")
            already = str(getattr(current.config, "remote_workspace", "") or "")
            if already == ns_root and str(anchor) == str(current.config.workspace):
                return {
                    "ok": True,
                    "switched": False,
                    "workspace": str(anchor),
                    "sessionId": current.config.session_id,
                    "remoteWorkspace": ns_root,
                    "reason": "已经是当前远程工作区，未做切换",
                }

            current.end_session("workspace_switch")
            current.close()
            new_config = replace(
                current.config,
                workspace=anchor,
                session_id=uuid.uuid4().hex[:12],
                remote_workspace=ns_root,
                # 连接清单必须**钉在原处**（ADR-042 决策 13）：默认位置是
                # `<workspace>/.vibe/remote.json`，而 workspace 此刻换成了锚点 ——
                # 不钉住的话，用户先前配好的所有连接会「凭空消失」。
                remote_config=str(store_path_for(current.config)),
            )
            session = Session(
                new_config,
                bus=current.bus,
                registry=self.registry,
                store=self.store,
                client=self.client,
            )
            self.session = session

        self.bus.publish(P.event(P.SESSION_READY, **session.describe()))
        return {
            "ok": True,
            "switched": True,
            "workspace": str(anchor),
            "sessionId": new_config.session_id,
            "remoteWorkspace": ns_root,
            "remote": {"connection": name, "sub": sub},
        }

    def apply_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """界面保存「模型设置」：热替换模型客户端 + 可选切工作区 + 落盘。

        为什么不重建整个 Session：模型只影响 LLM 客户端的装配，而 `Agent` 在每次
        调用时读 `self.client`（见 loop/agent.py），因此**换一个客户端引用**即可生效，
        当前对话（`agent.messages`）与检查点/审计链完全不丢。只有工作区变了才需要
        重建整套上下文（那才是 `switch_workspace` 的职责）。

        校验顺序刻意是「先热替换（忙 / 治理面会在这里抛）→ 再落盘」：忙时或治理面
        接管时直接失败，不会留下「文件改了、运行时没改」这种最容易让人困惑的错位。

        空字符串表示「保持原值」——界面里 apiKey 留空即「不改密钥」。
        """
        model = str(body.get("model") or "").strip()
        base_url = str(body.get("baseUrl") or "").strip().rstrip("/")
        api_key = str(body.get("apiKey") or "").strip()
        workspace = str(body.get("workspace") or "").strip()

        # 模型档案（P3+）：`profileId` = 直接启用某条已存档案。密钥由服务端从档案里
        # 取，**不经前端往返**；显式给出的 model/baseUrl 仍可临时覆盖档案值。
        profile_id = str(body.get("profileId") or "").strip()
        if profile_id:
            prof = find_profile(profile_id)
            if prof is None:
                raise ValueError("模型档案不存在（可能已被删除），请刷新后重试")
            model = model or prof["model"]
            base_url = base_url or prof["base_url"]
            api_key = api_key or prof.get("api_key", "")

        # 「保存当前为档案」：只登记当前生效配置，不改动任何配置项。
        save_profile_as = str(body.get("saveProfileAs") or "").strip()[:40]
        if "saveProfileAs" in body and not save_profile_as:
            raise ValueError("档案名不能为空")

        # 档案清单覆盖（新增 / 改名 / 删除）。密钥留空 = 保持原档案密钥。
        profiles_dirty = False
        if "modelProfiles" in body:
            raw_profiles = body.get("modelProfiles")
            if not isinstance(raw_profiles, list):
                raise ValueError("modelProfiles 必须是数组")
            merged: dict[str, dict[str, Any]] = {
                p["id"]: dict(p) for p in load_profiles()
            }
            fresh: list[dict[str, Any]] = []
            for item in raw_profiles:
                if not isinstance(item, dict):
                    raise ValueError("modelProfiles 每一项必须是对象")
                pid = str(item.get("id") or "").strip()
                model_v = str(item.get("model") or "").strip()
                base_v = str(item.get("baseUrl") or item.get("base_url") or "").strip().rstrip("/")
                key_v = str(item.get("apiKey") or item.get("api_key") or "").strip()
                if not model_v or not base_v:
                    raise ValueError("档案必须包含模型名与接入地址")
                entry = {
                    "name": str(item.get("name") or "").strip(),
                    "model": model_v,
                    "base_url": base_v,
                    "api_key": key_v,
                }
                if pid and pid in merged:
                    old = merged[pid]
                    entry["api_key"] = key_v or old.get("api_key", "")
                    entry["name"] = entry["name"] or old.get("name") or model_v
                fresh.append(entry)
            save_profiles(fresh)
            profiles_dirty = True

        changes: dict[str, Any] = {}
        if model:
            changes["model"] = model
        if base_url:
            changes["base_url"] = base_url
        if api_key:
            changes["api_key"] = api_key
        # 补全参数（D3+）：按**显式存在**判断 —— False / 0 都是合法值，不能用
        # 「空串 = 不改」的规则；非法值直接报错（外层转 400），不做静默钳制。
        if "fimEnabled" in body:
            changes["fim_enabled"] = _require_bool(body["fimEnabled"], "fimEnabled")
        if "completionMaxTokens" in body:
            changes["completion_max_tokens"] = _require_int_range(
                body["completionMaxTokens"], "completionMaxTokens", 16, 4096
            )
        if "completionPrefixChars" in body:
            changes["completion_prefix_chars"] = _require_int_range(
                body["completionPrefixChars"], "completionPrefixChars", 0, 100_000
            )
        if "completionSuffixChars" in body:
            changes["completion_suffix_chars"] = _require_int_range(
                body["completionSuffixChars"], "completionSuffixChars", 0, 100_000
            )
        # MCP 开关（L 管理面）：按显式存在判断 —— false 也必须能落盘（关闭）。
        if "mcpEnabled" in body:
            changes["mcp_enabled"] = _require_bool(body["mcpEnabled"], "mcpEnabled")
        # Skill 启用开关（M36-A）：同上，false 也要落盘。切换后热加载技能目录。
        if "skillsEnabled" in body:
            changes["skills_enabled"] = _require_bool(body["skillsEnabled"], "skillsEnabled")
        # 图片输入（多模态）：默认 off —— 图片会随请求发往模型端点，必须由用户
        # 显式选择；环境变量已锁定时界面修改一律 400。
        if "visionMode" in body:
            if os.environ.get("VIBE_VISION"):
                raise ValueError("visionMode 已被环境变量 VIBE_VISION 锁定")
            mode = str(body.get("visionMode") or "").strip().lower()
            if mode not in ("off", "auto", "on"):
                raise ValueError("visionMode 只支持 off / auto / on")
            changes["vision_mode"] = mode
        # 联网检索（M7）：字符串键沿用「空串=不改」；bool/int 按显式存在判断。
        # provider 是枚举，非法值**保存时就报错**（外层转 400）—— 界面存了个
        # 不认识的值却回「成功」，比直接失败更误导。
        if "webSearchProvider" in body:
            provider = str(body["webSearchProvider"] or "").strip()
            if provider and provider not in ("gateway", "searxng"):
                raise ValueError("webSearchProvider 只支持 gateway / searxng")
            if provider:
                changes["web_search_provider"] = provider
        for body_key, field in (
            ("webSearchUrl", "web_search_url"),
            ("webAllowHosts", "web_allow_hosts"),
            ("webDenyHosts", "web_deny_hosts"),
        ):
            if body_key in body:
                text = str(body[body_key] or "").strip()
                if text:
                    changes[field] = text
        if "webEnabled" in body:
            changes["web_enabled"] = _require_bool(body["webEnabled"], "webEnabled")
        if "webFetchAllowPrivate" in body:
            changes["web_fetch_allow_private"] = _require_bool(
                body["webFetchAllowPrivate"], "webFetchAllowPrivate"
            )
        if "webTimeout" in body:
            changes["web_timeout"] = _require_int_range(
                body["webTimeout"], "webTimeout", 1, 120
            )
        if "webMaxBytes" in body:
            changes["web_max_bytes"] = _require_int_range(
                body["webMaxBytes"], "webMaxBytes", 1024, 50_000_000
            )
        if "webSearchMaxResults" in body:
            changes["web_search_max_results"] = _require_int_range(
                body["webSearchMaxResults"], "webSearchMaxResults", 1, 20
            )
        # 多智能体讨论 / 协作执行（M30）：按显式存在判断，false 也必须能落盘。
        if "multiAgentEnabled" in body:
            changes["multi_agent_enabled"] = _require_bool(
                body["multiAgentEnabled"], "multiAgentEnabled"
            )
        if "collaborationEnabled" in body:
            changes["collaboration_enabled"] = _require_bool(
                body["collaborationEnabled"], "collaborationEnabled"
            )
        # 审批模式（Composer V2）：只切 SAFE 级自动放行。REVIEW 级审批
        # 不可关闭（ADR-008），因此这里没有「完全访问」分支。
        if "autoApproveSafe" in body:
            if os.environ.get("VIBE_AUTO_APPROVE_SAFE"):
                raise ValueError(
                    "autoApproveSafe 已被环境变量 VIBE_AUTO_APPROVE_SAFE 锁定"
                )
            changes["auto_approve_safe"] = _require_bool(
                body["autoApproveSafe"], "autoApproveSafe"
            )
        # M34-B：外部发言后端的命令白名单。列表或逗号分隔串都接受；
        # 非法命令名当场 400 —— 与其它枚举键同一「保存时就报错」纪律。
        if "agentCliAllowed" in body:
            from ..agents.backends import BackendError, parse_allowed_commands

            raw_allowed = body.get("agentCliAllowed")
            if isinstance(raw_allowed, (list, tuple)):
                raw_allowed = ",".join(str(item) for item in raw_allowed)
            try:
                allowed = parse_allowed_commands(str(raw_allowed or ""))
            except BackendError as exc:
                raise ValueError(str(exc)) from exc
            changes["agent_cli_allowed"] = ",".join(allowed)
        # 本地分发（M35-C）：密钥与「强制签名」策略走独立补丁 ——
        # 不进 `changes`，避免把非模型字段塞进 Config 重建；只改密钥也能成功。
        secret_patch: dict[str, Any] = {}
        remove_keys: list[str] = []
        if "distributionKey" in body:
            text = str(body.get("distributionKey") or "").strip()
            if text:
                if len(text) < 16 or len(text) > 256:
                    raise ValueError("distributionKey 长度需在 16–256 个字符之间")
                if any(ord(ch) < 32 for ch in text):
                    raise ValueError("distributionKey 不能包含控制字符")
                secret_patch["distribution_key"] = text
        if body.get("distributionKeyClear") is True:
            remove_keys.append("distribution_key")
        if "distributionRequireSigned" in body:
            secret_patch["distribution_require_signed"] = _require_bool(
                body["distributionRequireSigned"], "distributionRequireSigned"
            )
        # 办公生态连接器（M35-F）：webhook 是用户级密钥，只落 settings.json；
        # 门控关闭或已被环境变量锁定时直接 400 —— 关闭态不接受任何连接器写入。
        if "connectorWebhook" in body or body.get("connectorWebhookClear") is True:
            if not self.session.config.connector_enabled:
                raise ValueError("连接器未启用（VIBE_CONNECTOR=0）")
            if os.environ.get("VIBE_CONNECTOR_WEBHOOK"):
                raise ValueError(
                    "connectorWebhook 已被环境变量 VIBE_CONNECTOR_WEBHOOK 锁定"
                )
            if body.get("connectorWebhookClear") is True:
                remove_keys.append("connector_webhook")
            else:
                from ..connector import validate_webhook

                try:
                    secret_patch["connector_webhook"] = validate_webhook(
                        str(body.get("connectorWebhook") or "")
                    )
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
        # 连接器渠道（M35 遗留收口）：非密钥、可回显。与 webhook 同门控、
        # 同环境变量锁定纪律；非法枚举在保存时直接 400。
        if "connectorProvider" in body:
            if not self.session.config.connector_enabled:
                raise ValueError("连接器未启用（VIBE_CONNECTOR=0）")
            if os.environ.get("VIBE_CONNECTOR_PROVIDER"):
                raise ValueError(
                    "connectorProvider 已被环境变量 VIBE_CONNECTOR_PROVIDER 锁定"
                )
            from ..connector import PROVIDERS

            provider = str(body.get("connectorProvider") or "").strip().lower()
            if provider not in PROVIDERS:
                raise ValueError(
                    "connectorProvider 只支持：" + " / ".join(PROVIDERS)
                )
            secret_patch["connector_provider"] = provider
        if not changes and not workspace and not secret_patch and not remove_keys and not profiles_dirty and not save_profile_as:
            raise ValueError("没有需要修改的配置项")

        with self._switch_lock:
            current = self.session
            if current.state != P.STATE_IDLE:
                raise BusyError("任务执行中，无法修改模型设置，请先中断或等任务结束")
            if current.governance is not None and is_config_locked(current.governance):
                raise ValueError("治理面已接管本机配置，界面不支持修改设置")
            # MCP 开关真的变了才重建实例：不变时保持进程原样，避免无谓重启。
            mcp_changed = (
                "mcp_enabled" in changes
                and changes["mcp_enabled"] != current.config.mcp_enabled
            )
            # Skill 启用开关真的变了才重扫目录：否则 agent.skills 与配置脱节。
            skills_changed = (
                "skills_enabled" in changes
                and changes["skills_enabled"] != current.config.skills_enabled
            )
            # 联网开关（M7）真的变了才增删工具：不变时连 registry 都不碰。
            web_changed = (
                "web_enabled" in changes
                and changes["web_enabled"] != current.config.web_enabled
            )
            # 多智能体 / 协作开关真的变了才做前置检查与清理。
            multi_changed = (
                "multi_agent_enabled" in changes
                and changes["multi_agent_enabled"] != current.config.multi_agent_enabled
            )
            collab_changed = (
                "collaboration_enabled" in changes
                and changes["collaboration_enabled"] != current.config.collaboration_enabled
            )
            if multi_changed and not changes["multi_agent_enabled"] and current.discussion_active():
                raise BusyError("已有讨论正在进行，无法关闭多智能体，请先停止讨论")
            if collab_changed and not changes["collaboration_enabled"] and current.collaboration_active():
                raise BusyError("协作任务正在执行，无法关闭协作，请先停止项目")
            if changes:
                new_config = replace(current.config, **changes)
                client = OpenAICompatClient(
                    base_url=new_config.base_url,
                    model=new_config.model,
                    api_key=new_config.api_key,
                    timeout=new_config.request_timeout,
                    prompt_cache=new_config.prompt_cache,
                    cache_key=new_config.session_id,
                    vision_mode=new_config.vision_mode,
                )
                # 热替换：只换引用，不碰 agent.messages（当前对话原样保留）。
                current.agent.client = client
                current.config = new_config
                current.agent.config = new_config
                current._client = client
                # 治理面没接管云端时，本地客户端就是权威 —— 同步过去，
                # 免得 `governance describe()` 还展示着旧客户端。
                if current.governance is not None and not is_config_locked(
                    current.governance
                ):
                    current.governance.client = client
                # 补全缓存里存的是「按旧配置算出的结果」，配置一变即失效。
                current.invalidate_completion_cache()
            # MCP 开关切换：清掉全部实例并按新配置重建 `mcp__*` 工具清单
            # （关→摘除、开→并入）。读的是刚更新的 current.agent.config。
            if mcp_changed:
                current.mcp_reload()
            # Skill 启用开关切换：按新配置重扫技能目录，热更新 agent.skills，
            # 让 `/` 斜杠补全与 `run_skill` 立刻反映开 / 关。
            if skills_changed:
                current.reload_skills()
            # 联网开关切换（M7）：摘掉或并入 web 工具。web_reload 同时把
            # agent.ctx.config 换成新对象 —— 其余 web 字段（host 名单 / 超时 /
            # 上限）不摘工具，靠 ctx.config 引用替换即可生效。
            if web_changed:
                current.web_reload()
            elif changes:
                current.agent.ctx.config = current.agent.config
            # 关闭协作执行时释放服务；下次开启按需重建（项目数据仍在 .vibe 里）。
            if collab_changed and not changes["collaboration_enabled"]:
                current.disable_collaboration()

        # 落盘：只写显式给出的非空字段（save_settings 本身忽略空值）。
        if changes:
            save_settings(changes)
        if secret_patch or remove_keys:
            save_settings(secret_patch, remove=remove_keys)
        # 模型档案（P3+）：切过模型/端点就把当前生效配置自动收进档案 ——
        # 「以前加过的自然保留」，下次在档案列表里直接选用。
        if any(k in changes for k in ("model", "base_url", "api_key")):
            live = self.session.config
            upsert_profile(live.model, live.base_url, live.api_key or "")
        elif save_profile_as:
            live = self.session.config
            upsert_profile(live.model, live.base_url, live.api_key or "", save_profile_as)

        # 切工作区放在锁外：switch_workspace 自己要取同一把非重入锁，
        # 在锁内调用会自锁死。它自己会再断言一次空闲态。
        switched = False
        if workspace and workspace != str(self.session.config.workspace):
            self.switch_workspace(workspace)
            switched = True

        session = self.session
        # 审批模式是用户本人动作，只记布尔，不记任何工具或命令内容。
        if "auto_approve_safe" in changes:
            session.agent.audit.record(
                "approval.mode", auto=bool(changes["auto_approve_safe"])
            )
        self.bus.publish(P.event(P.SESSION_READY, **session.describe()))
        # 与 GET 同口径：设置视图不回明文密钥（前端也不用这个字段回填）。
        stored = dict(load_settings())
        stored.pop("api_key", None)
        stored.pop("distribution_key", None)
        stored.pop("connector_webhook", None)
        return {
            "ok": True,
            "switched": switched,
            "settingsPath": str(settings_path()),
            "settings": stored,
            # 档案视图只回掩码（settings 里的明文密钥已剥掉，这里同样不含明文）。
            "modelProfiles": profiles_public_view(
                session.config.model, session.config.base_url
            ),
            "session": session.describe(),
        }


class VibeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    # ctx 必须等端口绑定后才能构造（HostGuard 要拿实际端口拼 Origin 白名单），
    # 因此这里允许两段式初始化；serve 之前一定会被赋值。
    ctx: ServerContext

    def __init__(self, address: tuple[str, int], ctx: ServerContext | None = None) -> None:
        super().__init__(address, VibeHandler)
        if ctx is not None:
            self.ctx = ctx


class VibeHandler(BaseHTTPRequestHandler):
    server_version = "VibeAgentHost"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    ctx: ServerContext  # 由 VibeServer 注入
    # 本请求尚未被处理器读取的请求体字节数。每个请求在 _dispatch 里重置，
    # _read_json 每读一段就扣减，收尾由 _drain_body 排空剩余部分。
    _body_remaining = 0

    # ------------------------------------------------------------------ 日志
    def handle_one_request(self) -> None:
        """客户端断连是常态，不是错误。

        桌面场景下用户关窗口、切页面、刷新，都会让已建立的连接突然消失。
        socketserver 默认会把这类 OSError 打成一大段 traceback，
        真实使用中会把日志刷得没法看 —— 这里主动吞掉，
        只保留真正异常（那些仍然按原样抛出去）。
        """
        try:
            super().handle_one_request()
        except ConnectionError:
            self.close_connection = True

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认实现会往 stderr 刷每一行请求，SSE 长连接下噪音很大
        if self.server.ctx.verbose:  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def log_error(self, fmt: str, *args: Any) -> None:
        super().log_error(fmt, *args)

    # ------------------------------------------------------------------ 分发
    # 远程工作区（M13）下「本机专属、在该模式不可用」的端点前缀 → 降级清单里的键。
    # 放在类级别而不是散进各分支：清单与判定都只能有一个真源（ADR-042 决策 9）。
    _REMOTE_DEGRADED: tuple[tuple[str, str], ...] = (
        ("/api/git", "git"),
        ("/api/lsp", "lsp"),
        ("/api/index/status", "index_watch"),
    )

    def _degraded_response(
        self, ctx: Any, path: str
    ) -> tuple[dict[str, Any], HTTPStatus] | None:
        """远程工作区模式下不可用的本机端点 → 一条**带原因**的响应。未降级返回 None。

        为什么不 404 / 403：这些端点不是「没有」也不是「禁止」，而是**这一项在当前
        模式下不成立**。回 200 + `{ok:false, reason}` 让界面能直接把原因显示出来 ——
        静默返回空结果会让用户以为「仓库干净」，那是最难排查的一类假阴性。
        """
        getter = getattr(ctx.session, "remote_degraded", None)
        if getter is None:
            return None
        reasons = getter()
        if not reasons:
            return None  # 本机模式：与现状逐字节一致
        for prefix, key in self._REMOTE_DEGRADED:
            if path == prefix or path.startswith(prefix + "/"):
                reason = str(reasons.get(key, "") or "")
                if not reason:
                    return None
                return ({"ok": False, "available": False, "reason": reason}, HTTPStatus.OK)
        return None

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        headers = {k: v for k, v in self.headers.items()}
        self._body_remaining = int(self.headers.get("Content-Length") or 0)
        started = time.perf_counter()
        try:
            self._route(method, path, query, headers)
        finally:
            # 无论走哪条分支（含 400/403 提前 return）都要排空请求体：keep-alive
            # 下残留字节会在关连接时触发 TCP RST，客户端读响应体即报
            # ConnectionAbortedError；残留字节还会污染同一连接上的下一请求。
            self._drain_body()
            # 诊断采样（M20）：HTTP 分发层只记一个 span，不按路径分桶 ——
            # 路径基数会随端点增长，分桶会让界面表格失控。
            TIMING.record("http", (time.perf_counter() - started) * 1000)

    def _route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
    ) -> None:
        ctx = self.server.ctx  # type: ignore[attr-defined]

        try:
            ctx.guard.check(method=method, path=path, headers=headers, query=query)
        except Forbidden as exc:
            self._send_json({"error": exc.reason}, status=exc.status)
            return

        if method == "OPTIONS":
            self._send_empty(HTTPStatus.NO_CONTENT, extra_headers={"Allow": "GET, POST"})
            return

        # ---- 远程工作区：本机专属端点统一降级（M13 / ADR-042 决策 9）-------
        # 拦截点刻意放在这个高度而不是散进每个分支：**判定只有一处**，
        # 于是不会出现「这个端点了、那个端点忘了」。
        degraded = self._degraded_response(ctx, path)
        if degraded is not None:
            self._send_json(degraded[0], status=degraded[1])
            return

        try:
            if path.startswith("/api/"):
                self._handle_api(method, path, query)
            elif method == "GET" and path.startswith("/preview-draft/"):
                self._serve_preview_draft(path)
            elif method == "GET" and (path == "/preview" or path.startswith("/preview/")):
                self._serve_preview(path)
            elif method == "GET":
                self._serve_static(path)
            else:
                self._send_json({"error": "未知路径"}, status=HTTPStatus.NOT_FOUND)
        except BrokenPipeError:
            pass  # 客户端提前断开，正常现象
        except ValueError as exc:
            # 请求体不合法等客户端错误，不该报 500
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # noqa: BLE001 — 服务端绝不能因单个请求崩掉
            # 500 是唯一会「静默消失」的一类错误（界面只看到一句 error），
            # 所以同时进内存日志环，供诊断包带走。
            LOGS.add("error", "http", f"{method} {path}: {type(exc).__name__}: {exc}")
            self._send_json(
                {"error": f"{type(exc).__name__}: {exc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    # ------------------------------------------------------------------ API
    def _handle_diagnostic_action(self, action: Any) -> None:
        """诊断动作的统一入口：关闭时回 400，其余异常交给 `_route` 的 500 分支。"""
        try:
            self._send_json(action())
        except ValueError as exc:
            self._send_json(
                {"ok": False, "available": False, "reason": str(exc)},
                status=HTTPStatus.BAD_REQUEST,
            )

    def _handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        ctx = self.server.ctx  # type: ignore[attr-defined]
        session = ctx.session

        if path == "/api/health":
            self._send_json(
                {"ok": True, "ready": True, "version": __version__, "pid": os.getpid()}
            )
            return

        # ---- 诊断与自愈（M20）：只读概览 + 三个用户动作 -------------------
        # 关闭（VIBE_DIAGNOSTICS=0）时概览回 enabled:false，动作端点 400 ——
        # 与界面隐藏面板同一道门，不留下「接口还在但按钮没了」的半开状态。
        if path == "/api/diagnostics" and method == "GET":
            self._send_json(session.diagnostics_overview())
            return

        if path == "/api/diagnostics/export" and method == "POST":
            self._handle_diagnostic_action(session.diagnostics_bundle)
            return

        if path == "/api/diagnostics/selfcheck" and method == "POST":
            self._handle_diagnostic_action(session.diagnostics_selfcheck)
            return

        if path == "/api/diagnostics/repair" and method == "POST":
            self._handle_diagnostic_action(session.diagnostics_repair)
            return

        # ---- 办公套件（P0 骨架）：四个 stub 状态端点 -------------------------
        # 当前只回占位 JSON；P1 接 ppt-master、P1.5 接 Word-Formatter-Pro、
        # P1.6 接 PaddleOCR、P2 接 FunASR 时替换为真实流水线状态。
        # 与界面按钮同一道门：关闭（VIBE_PPT=0 等）时 400 fail-closed，
        # 不留「按钮没了但接口还能调」的半开状态。
        if path.startswith("/api/office/") and path.endswith("/status") and method == "GET":
            feature = path[len("/api/office/"):-len("/status")]
            gates = {
                "ppt": session.config.office_ppt_enabled,
                "meeting": session.config.office_meeting_enabled,
                "docformat": session.config.office_docformat_enabled,
                "convert": session.config.office_convert_enabled,
                "gjb": session.config.office_gjb_enabled,
                "secret": session.config.office_secret_enabled,
                "quiz": session.config.office_quiz_enabled,
                "proof": session.config.office_proof_enabled,
            }
            if feature not in gates:
                self._send_json(
                    {"error": f"未知办公技能: {feature}"}, status=HTTPStatus.NOT_FOUND
                )
                return
            if not gates[feature]:
                raise ValueError(
                    f"办公技能未启用（设置 VIBE_{feature.upper()}=1 后重启内核）"
                )
            ready = {
                "gjb": "军标排版已就绪（GJB 页边距/页码/密级标识注入）",
                "secret": "涉密审查已就绪（规则引擎 + LLM 语义双通道）",
                "quiz": "AI 出题已就绪（资料 → 试题 → Word 试卷）",
                "proof": "文档纠错已就绪（LLM 分段审校 → 报告 + 修订稿）",
            }
            self._send_json(
                {
                    "ok": True,
                    "available": feature in ready,
                    "feature": feature,
                    "message": ready.get(
                        feature, "P0 骨架：技能流水线尚未接入（P1/P1.5/P1.6/P2 逐个落地）"),
                }
            )
            return

        # ---- PPT 生成（P1）：ppt-master SVG→PPTX 流水线 -------------------------
        if path == "/api/office/ppt/upload-source" and method == "POST":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.ppt import save_source_upload
            self._send_json(save_source_upload(Path(session.config.workspace), name, data))
            return

        if path == "/api/office/ppt/upload-template" and method == "POST":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.ppt import save_template
            self._send_json(save_template(Path(session.config.workspace), name, data))
            return

        if path == "/api/office/ppt/templates" and method == "GET":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            from ..office.ppt import list_templates
            self._send_json({"ok": True, "templates": list_templates(Path(session.config.workspace))})
            return

        if path == "/api/office/ppt/generate" and method == "POST":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            body = self._read_json_body()
            topic = str(body.get("topic", "")).strip()
            source_material = str(body.get("source_material", ""))
            page_count = int(body.get("page_count", 6))
            template_id = str(body.get("template_id", "")).strip() or None
            if not topic:
                self._send_json({"ok": False, "error": "主题不能为空"}, status=HTTPStatus.BAD_REQUEST)
                return
            from ..office.ppt import start_generate_task, has_running_task
            if has_running_task():
                self._send_json(
                    {"ok": False, "error": "已有生成任务在运行，请等待完成后再提交"},
                    status=HTTPStatus.CONFLICT,
                )
                return
            task_id = start_generate_task(
                topic,
                source_material,
                workspace=Path(session.config.workspace),
                llm_client=session.agent.client,
                page_count=page_count,
                template_id=template_id,
            )
            self._send_json({"ok": True, "task_id": task_id, "status": "pending"})
            return

        if path.startswith("/api/office/ppt/cancel/") and method == "POST":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            task_id = urllib.parse.unquote(path[len("/api/office/ppt/cancel/"):])
            from ..office.ppt import cancel_task
            result = cancel_task(task_id)
            status = HTTPStatus.OK if result.get("ok") else (
                HTTPStatus.NOT_FOUND if "不存在" in str(result.get("error")) else HTTPStatus.CONFLICT)
            self._send_json(result, status=status)
            return

        if path.startswith("/api/office/ppt/task/") and method == "GET":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            task_id = urllib.parse.unquote(path[len("/api/office/ppt/task/"):])
            from ..office.ppt import get_task
            task = get_task(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            # elapsed 供前端显示已耗时
            task["elapsed"] = round(time.time() - task.get("created", time.time()), 1)
            self._send_json({"ok": True, "task": task})
            return

        if path.startswith("/api/office/ppt/download/") and method == "GET":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            project_id = urllib.parse.unquote(path[len("/api/office/ppt/download/"):])
            # 防路径穿越：只允许项目目录名（不含分隔符）
            if not project_id or project_id in (".", "..") or "/" in project_id or "\\" in project_id:
                self._send_json({"error": "非法项目 ID"}, status=HTTPStatus.BAD_REQUEST)
                return
            projects_base = Path(session.config.workspace) / ".vibe" / "ppt-projects"
            project_path = projects_base / project_id
            if not project_path.is_dir():
                self._send_json({"error": "项目不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            exports = list((project_path / "exports").glob("*.pptx"))
            if not exports:
                self._send_json({"error": "未找到 PPTX 文件"}, status=HTTPStatus.NOT_FOUND)
                return
            pptx_path = max(exports, key=lambda p: p.stat().st_mtime)
            self._send_file(pptx_path, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
            return

        if path == "/api/office/ppt/projects" and method == "GET":
            if not session.config.office_ppt_enabled:
                raise ValueError("PPT 技能未启用（设置 VIBE_PPT=1 后重启内核）")
            from ..office.ppt import list_projects
            self._send_json({"ok": True, "projects": list_projects(Path(session.config.workspace))})
            return

        # ---- 公文排版（P1.5）：Word-Formatter-Pro sidecar，秒级同步 ----------
        if path == "/api/office/docformat/format" and method == "POST":
            if not session.config.office_docformat_enabled:
                raise ValueError("公文排版技能未启用（设置 VIBE_DOCFORMAT=1 后重启内核）")
            body = self._read_json_body()
            from ..office.docformat import format_text
            result = format_text(
                Path(session.config.workspace),
                str(body.get("text", "")),
                str(body.get("title", "")),
                options=body.get("options") if isinstance(body.get("options"), dict) else None,
            )
            self._send_json(result)
            return

        if path == "/api/office/docformat/upload-format" and method == "POST":
            if not session.config.office_docformat_enabled:
                raise ValueError("公文排版技能未启用（设置 VIBE_DOCFORMAT=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.docformat import format_document
            result = format_document(
                Path(session.config.workspace), name, data,
                options=query.get("options", [""])[0] and json.loads(query["options"][0]) or None,
            )
            self._send_json(result)
            return

        if path == "/api/office/docformat/history" and method == "GET":
            if not session.config.office_docformat_enabled:
                raise ValueError("公文排版技能未启用（设置 VIBE_DOCFORMAT=1 后重启内核）")
            from ..office.docformat import list_outputs
            self._send_json({"ok": True, "docs": list_outputs(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/docformat/download/") and method == "GET":
            if not session.config.office_docformat_enabled:
                raise ValueError("公文排版技能未启用（设置 VIBE_DOCFORMAT=1 后重启内核）")
            doc_id = urllib.parse.unquote(path[len("/api/office/docformat/download/"):])
            from ..office.docformat import get_output
            doc_path = get_output(Path(session.config.workspace), doc_id)
            if doc_path is None:
                self._send_json({"error": "文档不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(doc_path, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            return

        # ---- 文档转换（P1.6）：PDF/图片 → docx，sidecar 子进程 ----------------
        if path == "/api/office/convert/upload" and method == "POST":
            if not session.config.office_convert_enabled:
                raise ValueError("文档转换技能未启用（设置 VIBE_CONVERT=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            mode = query.get("mode", ["auto"])[0]
            if mode not in ("auto", "direct", "ocr"):
                mode = "auto"
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.convert import convert_to_docx
            self._send_json(convert_to_docx(
                Path(session.config.workspace), name, data, mode=mode))
            return

        if path == "/api/office/convert/history" and method == "GET":
            if not session.config.office_convert_enabled:
                raise ValueError("文档转换技能未启用（设置 VIBE_CONVERT=1 后重启内核）")
            from ..office.convert import list_outputs
            self._send_json({"ok": True, "docs": list_outputs(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/convert/download/") and method == "GET":
            if not session.config.office_convert_enabled:
                raise ValueError("文档转换技能未启用（设置 VIBE_CONVERT=1 后重启内核）")
            doc_id = urllib.parse.unquote(path[len("/api/office/convert/download/"):])
            from ..office.convert import get_output
            doc_path = get_output(Path(session.config.workspace), doc_id)
            if doc_path is None:
                self._send_json({"error": "文档不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(doc_path, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            return

        # ---- 会议纪要（P2）：音频上传 → 转写 → LLM 纪要 → 导出 ----------------
        if path == "/api/office/meeting/upload-audio" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.meeting import save_audio_upload
            self._send_json(save_audio_upload(Path(session.config.workspace), name, data))
            return

        if path == "/api/office/meeting/transcribe" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            body = self._read_json_body()
            audio_id = str(body.get("audio_id", "")).strip()
            if not audio_id:
                self._send_json({"ok": False, "error": "audio_id 不能为空"}, status=HTTPStatus.BAD_REQUEST)
                return
            from ..office.meeting import start_transcribe_task, has_running_task
            if has_running_task():
                self._send_json(
                    {"ok": False, "error": "已有转写任务在运行，请等待完成后再提交"},
                    status=HTTPStatus.CONFLICT,
                )
                return
            task_id = start_transcribe_task(
                Path(session.config.workspace), audio_id,
                diarize=bool(body.get("diarize")),
            )
            self._send_json({"ok": True, "task_id": task_id, "status": "pending"})
            return

        if path.startswith("/api/office/meeting/task/") and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            task_id = urllib.parse.unquote(path[len("/api/office/meeting/task/"):])
            from ..office.meeting import get_task
            task = get_task(task_id)
            if task is None:
                self._send_json({"error": "任务不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            task["elapsed"] = round(time.time() - task.get("created", time.time()), 1)
            self._send_json({"ok": True, "task": task})
            return

        if path == "/api/office/meeting/generate-summary" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            body = self._read_json_body()
            transcript_id = str(body.get("transcript_id", "")).strip()
            if not transcript_id:
                self._send_json({"ok": False, "error": "transcript_id 不能为空"}, status=HTTPStatus.BAD_REQUEST)
                return
            from ..office.meeting import generate_summary
            result = generate_summary(
                Path(session.config.workspace),
                transcript_id,
                llm_client=session.agent.client,
                bilingual=bool(body.get("bilingual")),
            )
            self._send_json(result)
            return

        if path == "/api/office/meeting/export" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            body = self._read_json_body()
            summary_id = str(body.get("summary_id", "")).strip()
            fmt = str(body.get("format", "md")).strip().lower()
            if not summary_id:
                self._send_json({"ok": False, "error": "summary_id 不能为空"}, status=HTTPStatus.BAD_REQUEST)
                return
            from ..office.meeting import export_summary
            self._send_json(export_summary(Path(session.config.workspace), summary_id, fmt))
            return

        # ---- 实时字幕（P3）：loopback 采集 → 流式转写 → 轮询状态 --------------
        if path == "/api/office/meeting/live/start" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            body = self._read_json_body()
            from ..office.livecap import start_live_caption
            device = body.get("device")
            self._send_json(start_live_caption(
                Path(session.config.workspace),
                source=str(body.get("source", "loopback")),
                device=int(device) if device not in (None, "") else None,
                max_seconds=int(body.get("max_seconds", 3600)),
            ))
            return

        if path.startswith("/api/office/meeting/live/state/") and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            session_id = urllib.parse.unquote(path[len("/api/office/meeting/live/state/"):])
            from ..office.livecap import get_live_state
            result = get_live_state(Path(session.config.workspace), session_id)
            if not result.get("ok"):
                self._send_json({"error": result.get("error", "会话不存在")},
                                status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(result)
            return

        if path == "/api/office/meeting/live/stop" and method == "POST":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            body = self._read_json_body()
            session_id = str(body.get("session_id", "")).strip()
            from ..office.livecap import stop_live_caption
            self._send_json(stop_live_caption(Path(session.config.workspace), session_id))
            return

        if path.startswith("/api/office/meeting/transcript/") and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            transcript_id = urllib.parse.unquote(path[len("/api/office/meeting/transcript/"):])
            from ..office.meeting import get_transcript
            t_path = get_transcript(Path(session.config.workspace), transcript_id)
            if t_path is None:
                self._send_json({"error": "转写结果不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(t_path, "application/json")
            return

        if path.startswith("/api/office/meeting/summary/") and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            summary_id = urllib.parse.unquote(path[len("/api/office/meeting/summary/"):])
            from ..office.meeting import get_summary
            s_path = get_summary(Path(session.config.workspace), summary_id)
            if s_path is None:
                self._send_json({"error": "纪要不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(s_path, "text/markdown; charset=utf-8")
            return

        if path.startswith("/api/office/meeting/download/") and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            output_id = urllib.parse.unquote(path[len("/api/office/meeting/download/"):])
            # 从 output_id 解析格式：<summary_id>_<format>
            fmt = "md"
            for f in ("md", "docx", "srt"):
                if output_id.endswith(f"_{f}"):
                    fmt = f
                    break
            from ..office.meeting import get_output
            out_path = get_output(Path(session.config.workspace), output_id, fmt)
            if out_path is None:
                self._send_json({"error": "导出文件不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            mime = {
                "md": "text/markdown; charset=utf-8",
                "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "srt": "application/x-subrip; charset=utf-8",
            }[fmt]
            self._send_file(out_path, mime)
            return

        if path == "/api/office/meeting/history" and method == "GET":
            if not session.config.office_meeting_enabled:
                raise ValueError("会议纪要技能未启用（设置 VIBE_MEETING=1 后重启内核）")
            from ..office.meeting import list_outputs
            self._send_json({"ok": True, "docs": list_outputs(Path(session.config.workspace))})
            return

        # ---- 军标排版（P2 钩子①）：GJB 规则 + 密级标识，sidecar 子进程 ----------
        if path == "/api/office/gjb/format" and method == "POST":
            if not session.config.office_gjb_enabled:
                raise ValueError("军标排版技能未启用（设置 VIBE_GJB=1 后重启内核）")
            body = self._read_json_body()
            from ..office.gjb import format_text
            result = format_text(
                Path(session.config.workspace),
                str(body.get("text", "")),
                str(body.get("title", "")),
                options=body.get("options") if isinstance(body.get("options"), dict) else None,
            )
            self._send_json(result)
            return

        if path == "/api/office/gjb/upload-format" and method == "POST":
            if not session.config.office_gjb_enabled:
                raise ValueError("军标排版技能未启用（设置 VIBE_GJB=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            options = None
            if query.get("options", [""])[0]:
                try:
                    options = json.loads(query["options"][0])
                except json.JSONDecodeError:
                    options = None
            from ..office.gjb import format_document
            self._send_json(format_document(
                Path(session.config.workspace), name, data, options=options))
            return

        if path == "/api/office/gjb/history" and method == "GET":
            if not session.config.office_gjb_enabled:
                raise ValueError("军标排版技能未启用（设置 VIBE_GJB=1 后重启内核）")
            from ..office.gjb import list_outputs
            self._send_json({"ok": True, "docs": list_outputs(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/gjb/download/") and method == "GET":
            if not session.config.office_gjb_enabled:
                raise ValueError("军标排版技能未启用（设置 VIBE_GJB=1 后重启内核）")
            doc_id = urllib.parse.unquote(path[len("/api/office/gjb/download/"):])
            from ..office.gjb import get_output
            doc_path = get_output(Path(session.config.workspace), doc_id)
            if doc_path is None:
                self._send_json({"error": "文档不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(doc_path, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            return

        # ---- 涉密审查（P2 钩子②）：规则引擎 + LLM 语义双通道 -------------------
        if path == "/api/office/secret/scan" and method == "POST":
            if not session.config.office_secret_enabled:
                raise ValueError("涉密审查技能未启用（设置 VIBE_SECRET=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            use_llm = query.get("llm", ["1"])[0] != "0"
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.secret import scan
            self._send_json(scan(
                Path(session.config.workspace), name, data,
                use_llm=use_llm, llm_client=session.agent.client))
            return

        if path == "/api/office/secret/history" and method == "GET":
            if not session.config.office_secret_enabled:
                raise ValueError("涉密审查技能未启用（设置 VIBE_SECRET=1 后重启内核）")
            from ..office.secret import list_reports
            self._send_json({"ok": True, "docs": list_reports(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/secret/download/") and method == "GET":
            if not session.config.office_secret_enabled:
                raise ValueError("涉密审查技能未启用（设置 VIBE_SECRET=1 后重启内核）")
            report_id = urllib.parse.unquote(path[len("/api/office/secret/download/"):])
            from ..office.secret import get_report
            r_path = get_report(Path(session.config.workspace), report_id)
            if r_path is None:
                self._send_json({"error": "报告不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(r_path, "text/markdown; charset=utf-8")
            return

        # ---- AI 出题（P2 钩子③）：资料 → LLM 试题 → Word 试卷 ------------------
        if path == "/api/office/quiz/generate" and method == "POST":
            if not session.config.office_quiz_enabled:
                raise ValueError("AI 出题技能未启用（设置 VIBE_QUIZ=1 后重启内核）")
            body = self._read_json_body()
            from ..office.quiz import generate
            self._send_json(generate(
                Path(session.config.workspace),
                str(body.get("text", "")),
                title=str(body.get("title", "")),
                counts=body.get("counts") if isinstance(body.get("counts"), dict) else None,
                llm_client=session.agent.client,
            ))
            return

        if path == "/api/office/quiz/upload-generate" and method == "POST":
            if not session.config.office_quiz_enabled:
                raise ValueError("AI 出题技能未启用（设置 VIBE_QUIZ=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            counts = None
            if query.get("counts", [""])[0]:
                try:
                    counts = json.loads(query["counts"][0])
                except json.JSONDecodeError:
                    counts = None
            from ..office.secret import extract_text
            from ..office.quiz import generate
            extracted = extract_text(name, data)
            if not extracted.get("ok"):
                self._send_json(extracted)
                return
            self._send_json(generate(
                Path(session.config.workspace), extracted["text"],
                title=Path(name).stem, counts=counts,
                llm_client=session.agent.client))
            return

        if path == "/api/office/quiz/history" and method == "GET":
            if not session.config.office_quiz_enabled:
                raise ValueError("AI 出题技能未启用（设置 VIBE_QUIZ=1 后重启内核）")
            from ..office.quiz import list_papers
            self._send_json({"ok": True, "docs": list_papers(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/quiz/download/") and method == "GET":
            if not session.config.office_quiz_enabled:
                raise ValueError("AI 出题技能未启用（设置 VIBE_QUIZ=1 后重启内核）")
            quiz_id = urllib.parse.unquote(path[len("/api/office/quiz/download/"):])
            from ..office.quiz import get_docx
            q_path = get_docx(Path(session.config.workspace), quiz_id)
            if q_path is None:
                self._send_json({"error": "试卷不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(q_path, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            return

        if path.startswith("/api/office/quiz/md/") and method == "GET":
            if not session.config.office_quiz_enabled:
                raise ValueError("AI 出题技能未启用（设置 VIBE_QUIZ=1 后重启内核）")
            quiz_id = urllib.parse.unquote(path[len("/api/office/quiz/md/"):])
            from ..office.quiz import get_md
            m_path = get_md(Path(session.config.workspace), quiz_id)
            if m_path is None:
                self._send_json({"error": "试卷不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_file(m_path, "text/markdown; charset=utf-8")
            return

        # ---- 文档纠错（P3）：上传文稿 → LLM 分段审校 → 报告 + 修订稿 ----------
        if path == "/api/office/proof/run" and method == "POST":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            name = urllib.parse.unquote(query.get("name", [""])[0])
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._send_json({"ok": False, "error": "空请求体"}, status=HTTPStatus.BAD_REQUEST)
                return
            data = self.rfile.read(length)
            from ..office.proof import proof_document
            self._send_json(proof_document(
                Path(session.config.workspace), name, data,
                llm_client=session.agent.client))
            return

        if path == "/api/office/proof/history" and method == "GET":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            from ..office.proof import list_reports
            self._send_json({"ok": True, "docs": list_reports(Path(session.config.workspace))})
            return

        if path.startswith("/api/office/proof/download/") and method == "GET":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            out_id = urllib.parse.unquote(path[len("/api/office/proof/download/"):])
            from ..office.proof import get_output
            out_path = get_output(Path(session.config.workspace), out_id)
            if out_path is None:
                self._send_json({"error": "文件不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            mime = ("application/x-ndjson; charset=utf-8"
                    if out_path.suffix == ".jsonl" else "text/markdown; charset=utf-8")
            self._send_file(out_path, mime)
            return

        # ---- 文档纠错标注闭环：待确认 → 标注 → 生成规则/白名单（P3+） -------
        if path == "/api/office/proof/pending" and method == "GET":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            from ..office.proof_eval import list_pending
            self._send_json(list_pending(Path(session.config.workspace)))
            return

        if path == "/api/office/proof/label" and method == "POST":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            key = str(body.get("key") or "").strip()
            if not key:
                raise ValueError("缺少 key")
            raw_label = body.get("label")
            label = None if raw_label is None else bool(raw_label)
            from ..office.proof_eval import label_item
            self._send_json(label_item(
                Path(session.config.workspace), key, label,
                quote=str(body.get("quote") or ""),
                suggestion=str(body.get("suggestion") or ""),
                type_=str(body.get("type") or ""),
                domain=str(body.get("domain") or ""),
            ))
            return

        if path == "/api/office/proof/rules/build" and method == "POST":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            from ..office.proof_eval import build_rules
            self._send_json(build_rules(Path(session.config.workspace)))
            return

        if path == "/api/office/proof/rules" and method == "GET":
            if not session.config.office_proof_enabled:
                raise ValueError("文档纠错技能未启用（设置 VIBE_PROOF=1 后重启内核）")
            from ..office.proof_eval import get_rule_file
            name = urllib.parse.unquote(query.get("name", ["rules.md"])[0])
            f = get_rule_file(Path(session.config.workspace), name)
            if f is None:
                self._send_json({"error": "规则文件不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            mime = ("text/markdown; charset=utf-8" if f.suffix == ".md"
                    else "application/json; charset=utf-8")
            self._send_file(f, mime)
            return

        # SSE 一次性 ticket（M35-H2）：EventSource 无法自定义请求头，所以先经
        # 受 header 保护的 POST 换票，再用 ?ticket= 连接事件流。ticket 短命、
        # 单次、且只对 /api/events 生效。
        if path == "/api/events/ticket" and method == "POST":
            ticket, ttl = ctx.guard.issue_sse_ticket()
            self._send_json({"ticket": ticket, "ttl": ttl})
            return

        if path == "/api/events":
            self._serve_events(query)
            return

        if path == "/api/state":
            self._send_json(session.describe())
            return

        # ---- 模型设置：读当前生效值 + 哪些字段被环境变量锁定 ---------------
        if path == "/api/settings" and method == "GET":
            self._handle_get_settings(session)
            return

        # ---- 模型列表：从当前（或指定）端点拉取可用模型 -------------------
        if path == "/api/models" and method == "GET":
            self._handle_models_list(session, query)
            return

        if path == "/api/tree":
            rel = (query.get("path") or [""])[0]
            try:
                self._send_json(build_tree(session.agent.paths, rel=rel))
            except FileAccessError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return

        # ---- 快速打开（M25）：只读；只列本机工作区相对路径 -----------------
        if path == "/api/quick-open" and method == "GET":
            text = (query.get("query") or [""])[0]
            try:
                self._send_json(session.quick_open(text))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/file":
            rel = (query.get("path") or [""])[0]
            try:
                self._send_json(read_text_file(session.agent.paths, rel))
            except FileAccessError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return

        # ---- 全局搜索（M23）：只读；结果按文件分组 -------------------------
        if path == "/api/search" and method == "GET":
            def _flag(name: str) -> bool:
                raw = (query.get(name) or ["0"])[0].strip().lower()
                return raw in ("1", "true", "yes")

            try:
                self._send_json(
                    session.search_text(
                        (query.get("q") or [""])[0],
                        glob=(query.get("glob") or [""])[0],
                        regex=_flag("regex"),
                        case_sensitive=_flag("case"),
                        context=(query.get("context") or [""])[0] or None,
                        limit=(query.get("limit") or [""])[0] or None,
                    )
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except RemoteError as exc:
                # 远端工作区透明换臂（M24）：清理/链路错误按既有远端映射回。
                self._send_json({"error": str(exc)}, status=_remote_error_status(exc))
            return

        if path == "/api/diffs":
            self._send_json({"changes": session.diffs()})
            return

        # ---- 本地代码审查（M35-E / R2）：只读缓存视图，不触发检查 -------------
        # 与界面同一道门：VIBE_REVIEW=0 时三个端点一律 403，不留半开状态。
        if path == "/api/review" and method == "GET":
            if not session.agent.config.review_enabled:
                self._send_json(
                    {"error": "代码审查未启用（设置 VIBE_REVIEW=1 开启）"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            try:
                self._send_json(
                    session.review_state((query.get("source") or ["session"])[0])
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        # ---- 索引健康度（J/P1-9）：只读；watch 关时不建索引，如实回 0 --------
        if path == "/api/index/status":
            self._send_json(session.index_status())
            return

        # ---- 测试树（K/P2-14）：收集 + 最近结果 ---------------------------
        # 未配置 test_command 时如实回 configured=false，不报错 ——
        # 「本工作区没配测试命令」是正常状态，界面据此显示一行说明。
        if path == "/api/tests" and method == "GET":
            refresh = (query.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
            self._send_json(session.tests_tree(refresh=refresh))
            return

        if path == "/api/tests/last" and method == "GET":
            self._send_json(session.tests_last())
            return

        # ---- 上下文用量（P2-17）：预算条的数据源 -------------------------
        # 只读、无副作用。界面首帧直接取自 /api/state 的 `context` 字段，
        # 这里供轮询用 —— 两者是同一个快照（见 session.context_stats）。
        if path == "/api/context/stats" and method == "GET":
            self._send_json(session.context_stats())
            return

        # ---- 治理面策略探针（登录门）：是否开放自助注册 -------------------
        # 只读、零副作用，执行中也照样可用（见 Session.governance_config）。
        if path == "/api/governance/config" and method == "GET":
            self._send_json(
                session.governance_config(server_url=(query.get("serverUrl") or [""])[0])
            )
            return

        # ---- Git 集成（P0-C）：只读的仓库视图 ---------------------------
        # 三个端点都走 gitinfo（固定 argv + shell=False），非 git 仓库时返回
        # available=false 而不是报错 —— 界面据此显示「不是 git 仓库」。
        if path == "/api/git/status" and method == "GET":
            self._send_json(gitinfo.status(session.agent.config.workspace))
            return

        if path == "/api/git/branches" and method == "GET":
            self._send_json(gitinfo.branches(session.agent.config.workspace))
            return

        if path == "/api/git/diff" and method == "GET":
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            raw_staged = (query.get("staged") or ["0"])[0].strip().lower()
            staged = raw_staged in ("1", "true", "yes")
            try:
                rel = self._guard_ref_path((query.get("path") or [""])[0])
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                return
            self._send_json(
                gitinfo.diff(
                    session.agent.config.workspace, ref=raw_ref, path=rel, staged=staged
                )
            )
            return

        if path == "/api/git/conflict" and method == "GET":
            raw_path = (query.get("path") or [""])[0]
            try:
                self._send_json(session.git_conflict_detail(raw_path))
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/git/log" and method == "GET":
            raw_limit = (query.get("limit") or [""])[0]
            raw_skip = (query.get("skip") or ["0"])[0]
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            raw_path = (query.get("path") or [""])[0]
            try:
                self._send_json(
                    session.git_history(
                        raw_limit or None, raw_skip, raw_path or None, raw_ref
                    )
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/git/show" and method == "GET":
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            try:
                result = session.git_show(raw_ref)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            if result.get("available") and not result.get("ok"):
                self._send_json(
                    {"error": result.get("reason") or "提交不存在", **result},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            self._send_json(result)
            return

        if path == "/api/git/blame" and method == "GET":
            raw_path = (query.get("path") or [""])[0]
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            try:
                self._send_json(session.git_blame(raw_path, raw_ref))
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/git/file-log" and method == "GET":
            raw_path = (query.get("path") or [""])[0]
            raw_limit = (query.get("limit") or [""])[0]
            raw_skip = (query.get("skip") or ["0"])[0]
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            try:
                self._send_json(
                    session.git_file_history(
                        raw_path, raw_limit or None, raw_skip, raw_ref
                    )
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/git/compare" and method == "GET":
            raw_base = (query.get("base") or [""])[0]
            raw_head = (query.get("head") or [""])[0]
            try:
                result = session.git_compare(raw_base, raw_head)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            if result.get("available") and not result.get("ok"):
                self._send_json(
                    {"error": result.get("reason") or "修订不存在", **result},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            self._send_json(result)
            return

        if path == "/api/git/graph" and method == "GET":
            raw_limit = (query.get("limit") or [""])[0]
            raw_ref = (query.get("ref") or ["HEAD"])[0]
            try:
                self._send_json(session.git_graph(raw_limit or None, raw_ref))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        # ---- 上下文引用（P0-A）：`@` 候选列表 ----------------------------
        if path == "/api/refs" and method == "GET":
            self._handle_refs(query)
            return

        # ---- 终端快照（M35-E2）：界面把选中的终端输出推上来换 token ------
        if path == "/api/refs/term-snapshot" and method == "POST":
            if not session.agent.config.context_refs_extended:
                self._send_json(
                    {"error": "上下文源扩展未启用（VIBE_REFS_EXTENDED=0）"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            body = self._read_json()
            try:
                result = session.term_snapshot_put(
                    str(body.get("termId") or ""), str(body.get("data") or "")
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/audit":
            self._send_json(session.audit_report())
            return

        # ---- 后台 / 并行 Agent（M9-D）：用户本人发起、异步执行、结果回传 ----
        # `VIBE_ASYNC_AGENT=0`（默认）时 session.tasks 为 None：POST 明确 400、
        # GET 回空列表 —— 与未实现前逐字节一致（无端点暴露）。任务只读工具面、
        # 审计链共用（见 session.task_submit / async_agent.pool）。
        if path == "/api/tasks" or path.startswith("/api/tasks/"):
            self._handle_tasks(method, path)
            return

        # ---- 定时任务调度（M10）：用户本人排的班，到点投只读后台任务 --------
        # `VIBE_SCHEDULER=0`（默认）时 session.scheduler 为 None：POST 明确 400、
        # GET 回空列表 —— 与未实现前逐字节一致（无端点暴露）。调度器只把 prompt
        # 投给 M9-D 的后台池，只读工具面与审批纪律原样继承（见 scheduler.runner）。
        if path == "/api/schedules" or path.startswith("/api/schedules/"):
            self._handle_schedules(method, path)
            return

        # ---- 多智能体讨论（M14-A）：工作区级智能体档案 -------------------
        # `VIBE_MULTI_AGENT=0`（默认）时门面一律 fail-closed（400），且界面不渲染
        # 对应页签 —— 与未实现前逐字节一致。档案是**用户本人**维护的配置
        #（ADR-011 同口径），写盘前校验，坏档案拒收且不落盘。
        # ---- 外部发言后端连接（M34-B）：与档案共用同一道多智能体门 ---------
        if path == "/api/agent-backends" or path.startswith("/api/agent-backends/"):
            self._handle_agent_backends(method, path)
            return

        if path == "/api/agents" or path.startswith("/api/agents/"):
            self._handle_agents(method, path)
            return

        # ---- 多智能体讨论（M14-C）：HTTP 面 + 事件 + 审计 ------------------
        # 与档案共用 `VIBE_MULTI_AGENT` 同一道门：关闭时 endpoint 一律 400，
        # 事件、工具与端点与未实现前逐字节一致（fail-closed）。
        if path == "/api/collaborations" or path.startswith("/api/collaborations/"):
            self._handle_collaborations(method, path, query)
            return

        if path == "/api/discussions" or path.startswith("/api/discussions/"):
            self._handle_discussions(method, path, query)
            return

        # ---- 远程设备文件工作面（M11）：用户本人经界面做远程文件读/审/改/存 ----
        # `VIBE_REMOTE=0`（默认）时门面一律 fail-closed（400），且界面**不渲染面板**
        # —— 与未实现前逐字节一致（无端点暴露）。这是**用户本人动作**（ADR-011），
        # 不走审批漏斗；但所有远端写入仍必须满足留底 + 乐观锁 + 受控覆盖。
        if path == "/api/remote" or path.startswith("/api/remote/"):
            self._handle_remote(method, path, query)
            return

        # ---- 客户端自动更新（M9）：只读的检查与状态 -----------------------
        # 检查不下载、不落包：编排（双通道 + 逐源独立验签）在内核 update/service.py。
        # `auto=1` 是壳在启动时发的「静默检查」；`update_check_on_start=false` 时
        # 直接 idle 且零网络请求（尊重用户「别自动联网」的选择）。
        if path == "/api/update/check" and method == "GET":
            raw_auto = (query.get("auto") or ["1"])[0].strip().lower()
            try:
                self._send_json(session.update_check(auto=raw_auto not in ("0", "false", "no")))
            except AgentError as exc:
                self._send_json(
                    {"error": str(exc), "kind": _update_error_kind(exc)},
                    status=_update_error_status(exc),
                )
            return

        if path == "/api/update/status" and method == "GET":
            self._send_json(session.update_status())
            return

        # ---- 语言服务器（E）：只读的状态 / 诊断 / 定义 ---------------------
        # 不可用时一律返回 {available:false, reason} 而不是报错 ——
        # 「本机没装语言服务器」是正常状态，不是服务端故障。
        if path == "/api/lsp/status" and method == "GET":
            self._send_json(session.lsp_status())
            return

        # 终端列表（多标签）：界面刷新后据此恢复标签页。只回元数据，不含输出。
        if path == "/api/term" and method == "GET":
            self._send_json(session.term_list())
            return

        # ---- 调试器（M17 / ADR-044）-----------------------------------------
        # `VIBE_DEBUG=0`（默认）时门面一律 fail-closed（400），且界面不渲染面板
        # —— 与未实现前逐字节一致（无端点暴露、无子进程、无新事件）。
        # 这是**用户本人动作**（ADR-011），不进审批漏斗；变量值与源码只走
        # 本机端点响应，**不进事件与审计**（ADR-006）。
        if path == "/api/debug" or path.startswith("/api/debug/"):
            self._handle_debug(method, path, query)
            return

        # ---- 扩展目录（M17 / ADR-045）---------------------------------------
        # `VIBE_EXTENSIONS=0`（默认）时 fail-closed（400），界面不渲染页签。
        # 安装 / 启停 / 移除复用 MCP 配置通道；`VIBE_MCP=0` 时目录可看、
        # 写入拒绝（fail-closed，不静默降级）。
        if path == "/api/extensions" or path.startswith("/api/extensions/"):
            self._handle_extensions(method, path)
            return

        # ---- 本地分发（M35-C）-----------------------------------------------
        # `VIBE_DISTRIBUTION=0`（默认）时 fail-closed（400），界面不渲染页签；
        # 关着时不导入分发模块、不读写包、不记新事件。
        if path == "/api/distribution" or path.startswith("/api/distribution/"):
            self._handle_distribution(method, path)
            return

        # ---- Spec 驱动开发（M35-D）------------------------------------------
        # `VIBE_SPEC=0`（默认）时 fail-closed（400）；关着时不导入 spec 包、
        # 不读写台账、不产生报告。
        if path == "/api/spec" or path.startswith("/api/spec/"):
            self._handle_spec(method, path)
            return

        if path == "/api/lsp/diagnostics" and method == "GET":
            rel = (query.get("path") or [""])[0]
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.lsp_diagnostics(rel)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path in (
            "/api/lsp/definition",
            "/api/lsp/implementation",
            "/api/lsp/type-definition",
            # M26 阅读辅助：同一套参数校验与错误面，只多三种只读查询
            "/api/lsp/hover",
            "/api/lsp/signature",
            "/api/lsp/highlight",
            # M28 符号补全：同一套参数校验，多一个单字符 trigger
            "/api/lsp/completion",
        ) and method == "GET":
            rel = (query.get("path") or [""])[0]
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                line = int((query.get("line") or ["0"])[0])
                char = int((query.get("char") or ["0"])[0])
            except ValueError:
                self._send_json({"error": "line/char 必须是整数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                if path == "/api/lsp/implementation":
                    result = session.lsp_implementation(rel, line, char)
                elif path == "/api/lsp/type-definition":
                    result = session.lsp_type_definition(rel, line, char)
                elif path == "/api/lsp/hover":
                    result = session.lsp_hover(rel, line, char)
                elif path == "/api/lsp/signature":
                    result = session.lsp_signature(rel, line, char)
                elif path == "/api/lsp/highlight":
                    result = session.lsp_highlight(rel, line, char)
                elif path == "/api/lsp/completion":
                    trigger = (query.get("trigger") or [""])[0]
                    if len(trigger) != 1 or trigger.isspace():
                        trigger = ""
                    result = session.lsp_completion(rel, line, char, trigger)
                else:
                    result = session.lsp_definition(rel, line, char)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 全仓符号（M25）：只读；LSP 不支持时本机降级为有界扫描 ---------
        if path == "/api/lsp/workspace-symbols" and method == "GET":
            rel = (query.get("path") or [""])[0]
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            text = (query.get("query") or [""])[0]
            try:
                result = session.lsp_workspace_symbols(rel, text)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 代码智能（M19 / ADR-048）：只读查询 ---------------------------
        # 与 definition 同一错误面：缺参 400、越界 403、不可用照常 200 +
        # available=false（「没装语言服务器」是正常状态，不是服务端故障）。
        if path in (
            "/api/lsp/references",
            "/api/lsp/symbols",
            "/api/lsp/calls",
            "/api/lsp/impact",
            "/api/lsp/actions",
        ) and method == "GET":
            rel = (query.get("path") or [""])[0]
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            if path == "/api/lsp/symbols":
                try:
                    result = session.lsp_symbols(rel)
                except SandboxViolation as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                else:
                    self._send_json(result)
                return
            try:
                line = int((query.get("line") or ["0"])[0])
                char = int((query.get("char") or ["0"])[0])
                raw_depth = (query.get("depth") or [""])[0]
                depth = int(raw_depth) if str(raw_depth).strip() else None
            except ValueError:
                self._send_json(
                    {"error": "line/char/depth 必须是整数"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            try:
                if path == "/api/lsp/references":
                    result = session.lsp_references(rel, line, char)
                elif path == "/api/lsp/calls":
                    direction = (query.get("direction") or ["in"])[0]
                    result = session.lsp_calls(rel, line, char, direction, depth)
                elif path == "/api/lsp/impact":
                    result = session.lsp_impact(rel, line, char, depth)
                else:
                    result = session.lsp_actions(rel, line, char)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- MCP 客户端（L/P1-6）：外部工具来源的状态。只读 ----------------
        # 与 LSP 状态同一范式：未启用 / 起不来一律如实回 enabled 与 available，
        # 绝不 500 —— 「没配 server」是正常状态，不是服务端故障。
        if path == "/api/mcp/status" and method == "GET":
            self._send_json(session.mcp_status())
            return

        # ---- 工作区（W1）：浏览器里「打开其他文件夹作为工作区」--------------
        if path == "/api/workspaces" and method == "GET":
            self._send_json(ctx.workspace_view())
            return

        # 内置目录浏览器：只读列子目录。浏览器开不了原生目录对话框，靠这个接口
        # 也能从盘符逐级点进任意目录 —— 与桌面壳的 pickFolder 是两条平行路径。
        if path == "/api/fs/dirs" and method == "GET":
            raw = (query.get("path") or [""])[0]
            try:
                self._send_json(list_dirs(raw))
            except FileAccessError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return

        # ---- 会话持久化（A2）：列表 / 消息 / 恢复 -----------------------
        if path == "/api/sessions" or path.startswith("/api/sessions/"):
            self._handle_sessions(method, path, query)
            return

        # ---- 检查点 / 回滚（B1）------------------------------------------
        if path == "/api/checkpoints" or path.startswith("/api/checkpoints/"):
            self._handle_checkpoints(method, path)
            return

        # ---- 真实应用预览的能力探测（P2 / ADR-039）------------------------
        # 只回 `enabled`：界面据此决定「本机应用」入口亮不亮。
        # 刻意**不**在 /api/state 或 /api/index/status 里加字段 —— 那两个响应体
        # 早就有既有消费方，往里塞字段等于顺手改了别人的契约。
        if path == "/api/preview/external" and method == "GET":
            self._send_json(
                {"enabled": bool(getattr(session.config, "preview_external", False))}
            )
            return

        # ---- 远端预览转发：探测 + 当前名单（P3 / ADR-040）------------------
        # 与 P2 同口径：只回「开没开」和元数据，绝不在这里顺手建转发。
        # 门控关着时回 `enabled:false` 而不是 403 —— 界面首帧就要知道入口该不该出现。
        if path == "/api/preview/tunnel" and method == "GET":
            self._send_json(session.preview_tunnels())
            return

        # ---- 跨会话记忆（P2-15）：用户级记忆库的读 / 增 / 改 / 删 ------------------
        # 读写都是「用户本人动作」（ADR-011 同范式）：不走审批浮层、不写工作区源码，
        # 只记审计（只记 scope/长度/指纹，ADR-006）。模型侧写入仍必须走 `remember`
        # 工具的审批闸门（Risk.REVIEW）—— 两条路径分开，界面这里绝不代表模型自动学习。
        # 注意：这里必须在下面的 `method != "POST"` 兜底之前 —— 否则 GET 永远到不了。
        if path == "/api/memories" and method == "GET":
            scope = (query.get("scope") or [""])[0]
            self._send_json(session.list_memories(scope))
            return

        if path == "/api/memories" and method == "POST":
            body = self._read_json()
            try:
                result = session.add_memory(
                    str(body.get("text") or ""),
                    body.get("tags"),
                    str(body.get("scope") or "user"),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/memories/delete" and method == "POST":
            body = self._read_json()
            try:
                result = session.delete_memory(int(body.get("id") or 0))
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # 记忆编辑与自动写入开关（M35-E4）：同样是「用户本人动作」。
        if path == "/api/memories/update" and method == "POST":
            body = self._read_json()
            try:
                result = session.update_memory(
                    int(body.get("id") or 0),
                    text=body.get("text") if "text" in body else None,
                    tags=body.get("tags") if "tags" in body else None,
                    scope=body.get("scope") if "scope" in body else None,
                )
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/memories/settings" and method == "GET":
            self._send_json(session.memory_settings())
            return

        if path == "/api/memories/settings" and method == "POST":
            body = self._read_json()
            try:
                result = session.set_memory_settings(
                    auto_write=body.get("autoWrite"),
                    global_enabled=body.get("globalEnabled"),
                    project_enabled=body.get("projectEnabled"),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # Qoder 式面板：卡片概览（跨工作区聚合）+ 展开条目。
        if path == "/api/memories/overview" and method == "GET":
            self._send_json(session.memory_overview())
            return

        if path == "/api/memories/entries" and method == "GET":
            raw = query.get("project")
            try:
                # 参数缺失 = 全局卡；传了（哪怕是空串）= 对应工作区卡。
                key = None if raw is None else str(raw[0])
                result = session.memory_entries(key)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 对话固化为 Skill（M36-A）：蒸馏 / 列表 / 保存 / 删除 ----
        if path == "/api/skills" and method == "GET":
            self._send_json(session.skill_list())
            return

        if path == "/api/skills/draft" and method == "POST":
            body = self._read_json()
            try:
                result = session.skill_draft()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/skills/save" and method == "POST":
            body = self._read_json()
            try:
                result = session.skill_save(
                    str(body.get("name") or ""),
                    str(body.get("description") or ""),
                    str(body.get("body") or ""),
                    overwrite=bool(body.get("overwrite")),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/skills/delete" and method == "POST":
            body = self._read_json()
            try:
                result = session.skill_delete(str(body.get("name") or ""))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if method != "POST":
            self._send_json({"error": "该接口需要 POST"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return

        # ---- 逐条回退（P3）：回退到某条用户提问之前 -------------------------
        # 文件 + 对话一起回退：userSeq 是消息表的 seq（界面从 /messages 拿到）。
        # 执行中 409、会话已切换或 userSeq 不存在 400 —— 校验全在任何写入之前。
        if path == "/api/rollback":
            body = self._read_json()
            try:
                result = session.rollback(body.get("userSeq"))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/run":
            body = self._read_json()
            try:
                refs = validate_refs(
                    body.get("refs"),
                    extended=session.agent.config.context_refs_extended,
                )
                run_id = session.submit(str(body.get("text") or ""), refs)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json({"runId": run_id})
            return

        # ---- 本地代码审查（M35-E / R2）：规则 / 模型判断 -----------------------
        # 关闭时同门 403；任务执行中 409；路径越权 403；参数不合法 400。
        # 审计复用 review.run 只记计数，意见正文不进审计（ADR-006）。
        if path in ("/api/review/rules", "/api/review/model"):
            if not session.agent.config.review_enabled:
                self._send_json(
                    {"error": "代码审查未启用（设置 VIBE_REVIEW=1 开启）"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            body = self._read_json()
            try:
                if path == "/api/review/rules":
                    result = session.review_rules(body.get("source"), body.get("paths"))
                else:
                    result = session.review_model(body.get("source"), body.get("paths"))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/approval":
            body = self._read_json()
            try:
                delivered = session.resolve_approval(
                    str(body.get("approvalId") or ""), str(body.get("decision") or "")
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json({"delivered": delivered})
            return

        # ---- 审批期草稿预览（P1-2）-----------------------------------------
        # 换一个**一次性窗口**的 token，凭它读「批准后会落盘的内容」。
        # 为什么不一并回正文：正文与 token 分开，才让「谁读到了什么」这件事
        # 在服务端留痕（审计记 token 指纹 + 路径），而不是随一次列表调用散出去。
        if path == "/api/preview/draft":
            body = self._read_json()
            approval_id = str(body.get("approvalId") or "")
            try:
                info = session.preview_draft(approval_id)
            except LookupError as exc:
                # 审批已了结：不是参数错，是状态已经变了 → 409
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                url = "/preview-draft/{}/{}".format(
                    info["token"], urllib.parse.quote(info["primary"])
                )
                self._send_json({**info, "url": url})
            return

        # ---- 真实应用预览（P2 / ADR-039）------------------------------------
        # 让预览面板指向**用户自己起的** dev server，从而看到真跑起来的应用。
        # host 在这里只做两件事：校验地址、留一条审计 —— 不起进程、不转发字节。
        # 所以这个功能**零新增执行面**：dev server 什么时候跑、跑什么命令，
        # 完全在用户手里（要 Agent 起服务仍得走 run_command 的审批闸门）。
        #
        # GET 见上方的能力探测分支（在 `method != POST` 那道门之前），
        # 这里只剩下 POST：校验并登记一次预览；门控关着直接 403，不留"半开"的形态。
        if path == "/api/preview/external":
            if not getattr(session.config, "preview_external", False):
                self._read_json()
                self._send_json(
                    {
                        "error": (
                            "真实应用预览已被配置关闭（VIBE_PREVIEW_EXTERNAL=0）；"
                            "开启后界面才允许内嵌本机 dev server"
                        )
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            body = self._read_json()
            try:
                url, port = validate_external_preview_url(
                    body.get("url"), host_port=int(ctx.guard.port)
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                # 审计只记端口：这次预览指向哪个本机服务是需要留痕的，
                # 页面里有什么内容不需要（那份内容在用户的 dev server 里，从不经过我们）。
                session.agent.audit.record("preview.external", port=port, host="127.0.0.1")
                self._send_json({"ok": True, "url": url, "port": port})
            return

        # ---- 预览反推源码（M35-E3）----------------------------------------
        # 默认关：关闭时 400，且不进入任何文件读取 / DOM 映射逻辑。
        if path == "/api/preview/resolve" and method == "POST":
            if not getattr(session.config, "preview_source_map", False):
                self._read_json()
                self._send_json(
                    {"error": "预览反推源码未启用（VIBE_PREVIEW_SOURCE_MAP=0）"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            body = self._read_json()
            try:
                result = session.preview_resolve(
                    str(body.get("path") or ""),
                    data_source=str(body.get("dataSource") or ""),
                    element_id=str(body.get("elementId") or ""),
                    selector=str(body.get("selector") or ""),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 远端预览转发（P3 / ADR-040）----------------------------------
        # `ssh -L 127.0.0.1:<本机随机端口>:127.0.0.1:<远端端口>`：把远端设备上的
        # 环回服务搬到本机环回，再交给 P2 的跨源帧渲染。两端的 host 由
        # `transport.forward_argv()` 拼死，用户能给的只有两个整数端口。
        #
        # 门控是**双开**：`VIBE_PREVIEW_REMOTE`（这一档功能）+ `VIBE_REMOTE`
        # （连接清单与 SSH 加固）。只管后者不管前者的实例不该能开转发。
        if path in ("/api/preview/tunnel", "/api/preview/tunnel/close"):
            if not getattr(session.config, "preview_remote", False):
                self._read_json()
                self._send_json(
                    {
                        "error": (
                            "远端预览已被配置关闭（VIBE_PREVIEW_REMOTE=0）；"
                            "开启后界面才能把远端回环端口转发到本机"
                        )
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            body = self._read_json()
            try:
                if path.endswith("/close"):
                    self._send_json(session.preview_tunnel_close(str(body.get("id") or "")))
                    return
                created = session.preview_tunnel_open(
                    str(body.get("connection") or ""), body.get("remotePort")
                )
            except (AgentError, RemoteError) as exc:
                self._send_json(
                    {"error": str(exc)}, status=_remote_error_status(exc)
                )
                return
            # 交出去的地址必须过**与 CSP 同一道**校验：两边放行的集合若不同，
            # 用户看到的就是「开得成、却是一片白」。真出现说明内部不变量坏了，
            # 因此连回滚一起做，而不是把一个坏地址塞给界面。
            try:
                url, port = validate_external_preview_url(
                    created.get("url"), host_port=int(ctx.guard.port)
                )
            except ValueError as exc:
                session.preview_tunnel_close(str(created.get("id") or ""))
                self._send_json(
                    {"error": f"内部地址校验失败，已回收该转发：{exc}"},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self._send_json({**created, "url": url, "port": port})
            return

        if path == "/api/interrupt":
            self._read_json()  # HTTP/1.1 keep-alive：必须排空请求体，否则残留字节污染下一请求
            self._send_json({"interrupted": session.interrupt()})
            return

        # ---- 客户端自动更新（M9）：下载安装包到 staging ---------------------
        # 下载是「用户确认过的动作」（界面点了「下载更新」），不走审批浮层，
        # 但**有任务在跑就 409**（与写盘路径同一纪律）。验完 sha256 原子落盘后
        # 发 `update.staged`；安装永远由桌面壳自己做 —— 内核不执行安装器。
        if path == "/api/update/download":
            body = self._read_json()
            try:
                result = session.update_download(str(body.get("version") or ""))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except AgentError as exc:
                self._send_json(
                    {"error": str(exc), "kind": _update_error_kind(exc)},
                    status=_update_error_status(exc),
                )
            else:
                self._send_json(result)
            return

        # ---- 工作区（W1）：切换 = 优雅重启一套上下文 ------------------------
        if path == "/api/workspaces/open":
            body = self._read_json()
            # 远程工作区（M13）：`remote:{connection, sub}` 与 `path` 互斥，
            # 两者都空 / 两者都给一律 400 —— 不替用户猜他想去哪。
            remote = body.get("remote") if isinstance(body, dict) else None
            if remote is not None and not isinstance(remote, dict):
                self._send_json({"error": "remote 需为对象（connection / sub）"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = ctx.switch_workspace(str(body.get("path") or ""), remote=remote)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except AgentError as exc:
                # 远程切换的失败面比本机宽得多（连不上 / 目录不在 / 权限位），
                # 但它们统统是**用户看得懂的原因**，一律按 400 回报，不升 500。
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 模型设置（保存）：热替换 + 落盘 --------------------------------
        if path == "/api/settings":
            body = self._read_json()
            try:
                result = ctx.apply_settings(body)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 连通性检测：用**临时**客户端探测，不吞错（避免假阳性）-----------
        if path == "/api/model/test":
            body = self._read_json()
            self._handle_model_test(session, body)
            return

        # ---- 办公生态连接器（M35-F）：发一条测试通知 ------------------------
        # 门控关闭时端点整体 400（与其它阶段同口径），不进发送层、不发网络请求。
        if path == "/api/connector/test":
            self._read_json()
            if not session.agent.config.connector_enabled:
                self._send_json(
                    {"error": "连接器未启用（VIBE_CONNECTOR=0）"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            self._send_json(session.connector_test())
            return

        if path == "/api/reset":
            self._read_json()
            try:
                session.reset()
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            else:
                self._send_json({"ok": True})
            return

        # ---- Git 集成（P0-C）：只生成 message，**不提交** -------------------
        if path == "/api/git/commit-message":
            self._read_json()  # keep-alive：排空请求体（该接口本身无参数）
            self._handle_commit_message(session)
            return

        # ---- Git（B3）：写操作 = 用户本人动作（ADR-028，不进审批浮层）---------
        # 全部 POST；固定 argv + shell=False + scrub_env 由 gitinfo 统一保证。
        # 状态码语义见 _handle_git_write。
        if path == "/api/git/stage":
            body = self._read_json()
            self._handle_git_write(
                session, lambda: session.git_stage(body.get("paths"), all=bool(body.get("all")))
            )
            return

        if path == "/api/git/unstage":
            body = self._read_json()
            self._handle_git_write(
                session, lambda: session.git_unstage(body.get("paths"), all=bool(body.get("all")))
            )
            return

        if path == "/api/git/discard":
            body = self._read_json()
            self._handle_git_write(session, lambda: session.git_discard(body.get("paths")))
            return

        if path == "/api/git/conflict/resolve":
            body = self._read_json()
            self._handle_git_write(
                session,
                lambda: session.git_conflict_resolve(
                    body.get("path"), body.get("choices")
                ),
            )
            return

        if path == "/api/git/conflict/stage":
            body = self._read_json()
            self._handle_git_write(
                session, lambda: session.git_conflict_stage(body.get("path"))
            )
            return

        if path == "/api/git/commit":
            body = self._read_json()
            self._handle_git_write(
                session, lambda: session.git_commit(str(body.get("message") or ""))
            )
            return

        if path == "/api/git/push":
            self._read_json()
            self._handle_git_write(session, session.git_push)
            return

        if path == "/api/git/pull":
            self._read_json()
            self._handle_git_write(session, session.git_pull)
            return

        if path == "/api/git/branch":
            body = self._read_json()
            self._handle_git_write(
                session,
                lambda: session.git_branch(
                    str(body.get("name") or ""), str(body.get("action") or "")
                ),
            )
            return

        # ---- 编辑面（D）：补全 / 改写 / 保存 ------------------------------
        # 三条链路都属于「用户本人动作」：不走审批浮层（ADR-008 未削弱 ——
        # Agent 发起的写仍恒走审批），但落盘一律经补丁引擎 + 检查点 + 审计。
        if path == "/api/complete":
            body = self._read_json()
            rel = str(body.get("path") or "")
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            raw_tokens = body.get("maxTokens")
            try:
                limit = int(raw_tokens) if raw_tokens not in (None, "") else None
                result = session.complete(
                    rel,
                    str(body.get("prefix") or ""),
                    str(body.get("suffix") or ""),
                    limit,
                    block=bool(body.get("block")),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except LLMError as exc:
                self._send_json(
                    {"error": f"模型调用失败，无法补全：{exc}"},
                    status=HTTPStatus.BAD_GATEWAY,
                )
            else:
                self._send_json(result)
            return

        if path == "/api/rewrite":
            body = self._read_json()
            rel = str(body.get("path") or "")
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.rewrite(
                    rel,
                    int(body.get("startLine") or 0),
                    int(body.get("endLine") or 0),
                    str(body.get("instruction") or ""),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except LLMError as exc:
                self._send_json(
                    {"error": f"模型调用失败，无法改写：{exc}"},
                    status=HTTPStatus.BAD_GATEWAY,
                )
            else:
                self._send_json(result)
            return

        if path == "/api/rewrite/apply":
            body = self._read_json()
            token = str(body.get("token") or "")
            if not token.strip():
                self._send_json({"error": "缺少 token"}, status=HTTPStatus.BAD_REQUEST)
                return
            accepted = body.get("accepted") or []
            if not isinstance(accepted, list):
                self._send_json({"error": "accepted 必须是数组"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.rewrite_apply(token, accepted)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/edit/save":
            body = self._read_json()
            rel = str(body.get("path") or "")
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            content = body.get("content")
            if not isinstance(content, str):
                self._send_json({"error": "content 必须是字符串"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.save(rel, content, str(body.get("expectedDigest") or ""))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 资源管理器：新建 / 删除（用户本人动作，ADR-011） ---------------
        if path == "/api/fs/create":
            body = self._read_json()
            rel = str(body.get("path") or "").strip()
            if not rel:
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.fs_create(rel, str(body.get("kind") or "file"))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except (ValueError, OSError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/fs/delete":
            body = self._read_json()
            rel = str(body.get("path") or "").strip()
            if not rel:
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.fs_delete(rel)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except (ValueError, OSError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 全局搜索替换（M23）：预览只读；应用重算 + 单事务落盘 ----------
        if path == "/api/search/replace/preview":
            body = self._read_json()
            try:
                result = session.search_replace_preview(
                    str(body.get("query") or ""),
                    str(body.get("replacement") or ""),
                    body.get("files") or [],
                    bool(body.get("regex")),
                    bool(body.get("case")),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except RemoteError as exc:
                self._send_json({"error": str(exc)}, status=_remote_error_status(exc))
            else:
                self._send_json(result)
            return

        if path == "/api/search/replace":
            body = self._read_json()
            try:
                result = session.search_replace_apply(
                    str(body.get("query") or ""),
                    str(body.get("replacement") or ""),
                    body.get("files") or [],
                    body.get("expectedHits") or {},
                    bool(body.get("regex")),
                    bool(body.get("case")),
                )
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except RemoteError as exc:
                self._send_json({"error": str(exc)}, status=_remote_error_status(exc))
            except AgentError as exc:
                # 远端只读连接（allow_write=off）属请求侧约束，按 400 回。
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 语言服务器（E）：重命名预览 / 应用 ----------------------------
        # 与编辑面同一范式：预览不落盘、返回 token；应用按 token 取服务端缓存。
        if path == "/api/lsp/rename/preview":
            body = self._read_json()
            rel = str(body.get("path") or "")
            if not rel.strip():
                self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.lsp_rename_preview(
                    rel,
                    int(body.get("line") or 0),
                    int(body.get("char") or 0),
                    str(body.get("newName") or ""),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/lsp/rename/apply":
            body = self._read_json()
            token = str(body.get("token") or "")
            if not token.strip():
                self._send_json({"error": "缺少 token"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.lsp_rename_apply(token)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 代码智能（M19 / ADR-048）：代码操作预览与应用 -------------------
        # 预览只算 diff、不落盘；应用只凭 token 取服务端缓存。
        # 安全边界在 session：只接受带 edit 的操作，服务端 command 一律不执行。
        if path == "/api/lsp/actions/preview":
            body = self._read_json()
            try:
                line = int(body.get("line") or 0)
                char = int(body.get("char") or 0)
            except (TypeError, ValueError):
                self._send_json(
                    {"error": "line/char 必须是整数"}, status=HTTPStatus.BAD_REQUEST
                )
                return
            try:
                result = session.lsp_action_preview(
                    str(body.get("path") or ""),
                    line,
                    char,
                    str(body.get("actionId") or body.get("id") or ""),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/lsp/actions/apply":
            body = self._read_json()
            try:
                result = session.lsp_action_apply(str(body.get("token") or ""))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 补全增强（M35-E1）：附带编辑预览与应用 -------------------------
        # 默认关：关闭时两个端点都 400，且不进入任何 LSP 重算 / 落盘路径。
        if path == "/api/complete/edits/preview":
            if not session.agent.config.completion_enhanced:
                self._send_json(
                    {"error": "补全增强未启用（VIBE_COMPLETION_ENHANCED=0）"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            body = self._read_json()
            try:
                line = int(body.get("line") or 0)
                char = int(body.get("char") or 0)
            except (TypeError, ValueError):
                self._send_json(
                    {"error": "line/char 必须是整数"}, status=HTTPStatus.BAD_REQUEST
                )
                return
            try:
                result = session.completion_edits_preview(
                    str(body.get("path") or ""),
                    line,
                    char,
                    str(body.get("label") or ""),
                )
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/complete/edits/apply":
            if not session.agent.config.completion_enhanced:
                self._send_json(
                    {"error": "补全增强未启用（VIBE_COMPLETION_ENHANCED=0）"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            body = self._read_json()
            try:
                result = session.completion_edits_apply(str(body.get("token") or ""))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except StaleFileError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- MCP 客户端（L/P1-6）：重读 servers 配置 ------------------------
        # 「用户本人动作」（ADR-011 同范式）：不落盘、不 409（不与写盘争用）。
        # 只重起外部进程并重建 `mcp__*` 工具清单，随后照常回一份 status。
        if path == "/api/mcp/reload":
            result = session.mcp_reload()
            self._send_json(result)
            return

        # ---- MCP 管理写入（L 管理面）：增 / 改 / 删 / 测连接 -------------------
        # 「用户本人动作」（ADR-011）：不弹审批浮层，但执行中 409、治理面 400；
        # 只写配置文件、**不拼命令**（argv 仍只来自受信配置，ADR-015）。
        if path == "/api/mcp/servers":
            body = self._read_json()
            try:
                result = session.mcp_upsert_server(body)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # 删除走 POST：`_dispatch` 只认 GET/POST/OPTIONS，没有 DELETE 分支。
        if path == "/api/mcp/servers/remove":
            body = self._read_json()
            try:
                result = session.mcp_delete_server(str(body.get("name") or ""))
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/mcp/test":
            body = self._read_json()
            try:
                result = session.mcp_test_server(str(body.get("name") or ""))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 治理面登录（M3+）：从界面完成登录 / 邀请码注册 / 登出 ----------
        # 「用户本人动作」（ADR-011 同范式）：不走审批浮层，但执行中 409
        # （登录会换掉模型客户端与策略闸门，见 Session._governance_guard）。
        # 令牌写进用户级凭证文件，响应只回掩码视图，绝不回明文令牌。
        if path in (
            "/api/governance/login",
            "/api/governance/register",
            "/api/governance/logout",
        ):
            body = self._read_json()
            try:
                if path.endswith("/login"):
                    result = session.governance_login(
                        str(body.get("email") or ""),
                        str(body.get("password") or ""),
                        server_url=str(body.get("serverUrl") or ""),
                        device_name=str(body.get("deviceName") or ""),
                    )
                elif path.endswith("/register"):
                    result = session.governance_register(
                        str(body.get("enrollmentToken") or ""),
                        str(body.get("email") or ""),
                        str(body.get("password") or ""),
                        display_name=str(body.get("displayName") or ""),
                        server_url=str(body.get("serverUrl") or ""),
                        device_name=str(body.get("deviceName") or ""),
                    )
                else:
                    result = session.governance_logout(
                        all_devices=bool(body.get("allDevices"))
                    )
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except GovernanceError as exc:
                # 4xx（凭证错 / 邀请码无效）如实透传，其余按「治理面不可达」转 502。
                status = exc.status if 400 <= exc.status < 500 else HTTPStatus.BAD_GATEWAY
                self._send_json({"error": str(exc)}, status=status)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 测试树（K/P2-14）：跑指定用例（结果走 SSE 事件）----------------
        # 「用户本人动作」：不走审批浮层、不落盘（ADR-011），但记审计；
        # Agent 跑着时也**不** 409（不与写盘争用）。并发跑第二批才 409 ——
        # 锁保证同一时刻只跑一批（见 session.tests_run 与 protocol.py 的说明）。
        if path == "/api/tests/run":
            body = self._read_json()
            raw_ids = body.get("nodeIds") or []
            if not isinstance(raw_ids, list):
                self._send_json({"error": "nodeIds 必须是数组"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                result = session.tests_run([str(item) for item in raw_ids])
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 计划视图（P2-12）：人工勾选一步的状态 --------------------------
        # 「用户本人动作」：不走审批浮层、不写盘，但记审计；运行中也不 409 ——
        # 它只是改内存里的一个状态，不与写盘路径争用（见 protocol.py 的边界说明）。
        if path == "/api/plan/toggle":
            body = self._read_json()
            try:
                result = session.plan_toggle(
                    str(body.get("id") or ""), str(body.get("status") or "")
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 交互式终端（M/P1-7）：独立通道，输出走 TERM_DATA/TERM_EXIT -------
        # 「用户本人动作」（ADR-011 范式）：用户在 IDE 里直接敲命令，**不走审批浮层**，
        # 但记审计（term.open/term.close，只记元数据）并受路径沙箱约束；
        # Agent 想交互仍只能走受审批的 run_command —— 两条通道彻底隔离（见 protocol.py）。
        if path == "/api/term/open":
            body = self._read_json()
            try:
                result = session.term_open(
                    int(body.get("cols") or 80), int(body.get("rows") or 24)
                )
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/term/input":
            body = self._read_json()
            try:
                result = session.term_input(
                    str(body.get("termId") or ""), str(body.get("data") or "")
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/term/resize":
            body = self._read_json()
            try:
                result = session.term_resize(
                    str(body.get("termId") or ""),
                    int(body.get("cols") or 80),
                    int(body.get("rows") or 24),
                )
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        if path == "/api/term/close":
            body = self._read_json()
            try:
                result = session.term_close(str(body.get("termId") or ""))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 多模态图片（N/P1-10）：上传图片 → image 引用 --------------------
        # 「用户本人动作」（ADR-011 同范式）：不走审批浮层、不写工作区源码，只把图片
        # 落到 host 侧 .vibe/images/ 并记审计（只记字节数/扩展名/摘要，ADR-006）。
        # 请求体是 base64，比 JSON 接口大得多，因此这个端点按配置单独放宽上限。
        if path == "/api/upload-image":
            cfg = session.agent.config
            limit = max(1, int(cfg.vision_max_image_bytes)) * 4 // 3 + 65536
            body = self._read_json(limit=limit)
            try:
                result = session.upload_image(
                    str(body.get("name") or ""),
                    str(body.get("data") or ""),
                    str(body.get("mediaType") or ""),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 普通附件上传：落 host 侧 .vibe/uploads/，返回 file 引用 ----------
        # 与图片同属「用户本人动作」：不走审批、不写工作区源码，只记元数据。
        # 附件正文随后由既有 `@` 引用通道注入上下文，不新开数据通路。
        if path == "/api/upload-file":
            body = self._read_json(limit=_UPLOAD_MAX_BODY_BYTES)
            try:
                result = session.upload_file(
                    str(body.get("name") or ""),
                    str(body.get("data") or ""),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        # ---- 网页自检（O/P1-11）：截图与基线比对，或用它设基线 -----------------
        # 「用户本人动作」（ADR-011 同范式）：不触发 Agent 写盘路径；截图由**壳**
        # 提供（`vibe:capture-page` 离屏截图）。浏览器直开时前端不带 image 调用，
        # session 层如实回 {available:false, reason}，**不是 500**。基线只落
        # host 侧 .vibe/visual/，审计只记摘要与比率（ADR-006，不记截图内容）。
        # 请求体带 base64 截图，故单独放宽上限。
        if path == "/api/visual/check":
            body = self._read_json(limit=_VISUAL_MAX_BODY_BYTES)
            try:
                result = session.visual_check(
                    str(body.get("url") or ""),
                    int(body.get("width") or 1280),
                    int(body.get("height") or 800),
                    str(body.get("image") or ""),
                    str(body.get("baseline") or ""),
                    bool(body.get("setBaseline")),
                )
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            else:
                self._send_json(result)
            return

        self._send_json({"error": "未知接口"}, status=HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------ 会话持久化
    def _handle_sessions(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        """会话持久化 API（A2）。

        GET  /api/sessions[?workspace=...]   会话列表；缺省按当前工作区过滤，
                                             workspace=all 返回全部（跨项目可见）
        GET  /api/sessions/{id}/messages     消息回放（形态与 Agent.messages 一致）
        POST /api/sessions/{id}/resume       恢复进当前会话，从断点继续对话
        """
        ctx = self.server.ctx  # type: ignore[attr-defined]
        session = ctx.session
        store = session.store
        if store is None:
            self._send_json(
                {"error": "会话持久化未开启（VIBE_SESSION_PERSIST=false）"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return

        parts = [p for p in path.split("/") if p]  # ["api", "sessions", ...]

        if method == "GET" and len(parts) == 2:
            raw = (query.get("workspace") or [""])[0]
            if raw == "all":
                workspace: str | None = None
            else:
                workspace = raw or str(session.config.workspace)
            self._send_json({"sessions": store.list_sessions(workspace=workspace)})
            return

        if len(parts) < 3 or not parts[2]:
            self._send_json({"error": "缺少会话 ID"}, status=HTTPStatus.BAD_REQUEST)
            return
        sid = parts[2]

        if method == "GET" and len(parts) == 4 and parts[3] == "messages":
            if store.get_session(sid) is None:
                self._send_json({"error": "会话不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json({"sessionId": sid, "messages": store.get_messages(sid, with_seq=True)})
            return

        if method == "POST" and len(parts) == 4 and parts[3] == "resume":
            row = store.get_session(sid)
            if row is None:
                self._send_json({"error": "会话不存在"}, status=HTTPStatus.NOT_FOUND)
                return
            if row["workspace"] != str(session.config.workspace):
                self._send_json(
                    {
                        "error": (
                            f"会话属于其他工作区：{row['workspace']}"
                            f"（当前 {session.config.workspace}）"
                        )
                    },
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            messages = store.get_messages(sid)
            error = validate_message_group(messages)
            if error:
                # 服务端 400 防线：孤立 tool 消息会让模型服务直接拒绝整个序列
                self._send_json({"error": error}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                session.resume(messages, session_id=sid)
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
                return
            self._send_json({"ok": True, "sessionId": sid, "restored": len(messages)})
            return

        self._send_json({"error": "未知接口"}, status=HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------ 检查点（B1）
    def _handle_checkpoints(self, method: str, path: str) -> None:
        """GET  /api/checkpoints                    检查点列表（摘要）
        POST /api/checkpoints/{id}/restore         回滚；运行中 409，失败 400
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]

        if method == "GET" and len(parts) == 2:
            self._send_json({"checkpoints": session.checkpoints()})
            return

        if method == "POST" and len(parts) == 4 and parts[3] == "restore":
            self._read_json()  # keep-alive：排空请求体（restore 本身无参数）
            try:
                result = session.restore_checkpoint(parts[2])
            except BusyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
                return
            # CheckpointError 已在 Session 层转成 ValueError，由统一入口回 400
            self._send_json(result)
            return

        self._send_json({"error": "未知接口"}, status=HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------ 调试器（M17）
    def _handle_debug(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> None:
        """调试器端点（M17 / M18，ADR-044 / ADR-046 / ADR-047）：17 个。

        调试是**用户本人动作**（ADR-011），不进审批漏斗；执行中（`run.*` 活跃）
        开始调试 → 409；未启用 → 400（fail-closed）；适配器不可用 → 400 + 人话。
        **变量值 / watch 结果 / 内存 hex / 源码正文 / 调试输出正文**只走这里的
        响应或 `debug.output` 事件，绝不进审计（ADR-006）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]

        def qint(key: str, default: int = 0) -> int:
            raw = (query.get(key) or [str(default)])[0]
            try:
                return int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} 需为整数") from None

        try:
            if method == "GET":
                if path == "/api/debug/state":
                    self._send_json(session.debug_state())
                elif path == "/api/debug/adapters":
                    self._send_json(session.debug_adapters())
                elif path == "/api/debug/config":
                    self._send_json(session.debug_config_get())
                elif path == "/api/debug/threads":
                    self._send_json(session.debug_threads())
                elif path == "/api/debug/stack":
                    self._send_json(
                        session.debug_stack(
                            qint("threadId"), qint("start"), qint("levels", 20)
                        )
                    )
                elif path == "/api/debug/scopes":
                    self._send_json(session.debug_scopes(qint("frameId")))
                elif path == "/api/debug/variables":
                    self._send_json(
                        session.debug_variables(
                            qint("variablesReference"),
                            qint("start"),
                            qint("count", 100),
                        )
                    )
                elif path == "/api/debug/memory":
                    reference = (query.get("memoryReference") or [""])[0]
                    self._send_json(
                        session.debug_memory(
                            reference, qint("offset"), qint("count", 256)
                        )
                    )
                else:
                    self._send_json(
                        {"error": "未知路径"}, status=HTTPStatus.NOT_FOUND
                    )
                return

            if method == "POST":
                body = self._read_json()
                if path == "/api/debug/config":
                    result = session.debug_config_put(body)
                elif path == "/api/debug/start":
                    result = session.debug_start(body)
                elif path == "/api/debug/attach":
                    result = session.debug_attach(body)
                elif path == "/api/debug/stop":
                    result = session.debug_stop()
                elif path == "/api/debug/breakpoints":
                    result = session.debug_set_breakpoints(body)
                elif path == "/api/debug/action":
                    result = session.debug_action(body)
                elif path == "/api/debug/evaluate":
                    result = session.debug_evaluate(body)
                elif path == "/api/debug/watch":
                    result = session.debug_set_watch(body)
                elif path == "/api/debug/watch/evaluate":
                    result = session.debug_evaluate_watch(body)
                else:
                    self._send_json(
                        {"error": "未知路径"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                self._send_json(result)
                return

            self._send_json({"error": "未知路径"}, status=HTTPStatus.NOT_FOUND)
        except BusyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    # ------------------------------------------------------------------ 扩展目录（M17）
    def _handle_extensions(self, method: str, path: str) -> None:
        """扩展目录端点（M17 / ADR-045）：列表 + 安装 / 移除 / 启停。

        `VIBE_EXTENSIONS=0`（默认）→ 400（fail-closed）；`VIBE_MCP=0` 时目录
        可看、写入拒绝（同样 fail-closed）。所有动作都是用户本人动作
        （ADR-011），审计只记 `extension.change` 元数据（ADR-006）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        try:
            if method == "GET" and path == "/api/extensions":
                self._send_json(session.extensions_list())
                return
            if method == "POST":
                body = self._read_json()
                if path == "/api/extensions/install":
                    result = session.extension_install(body)
                elif path == "/api/extensions/remove":
                    result = session.extension_remove(body)
                elif path == "/api/extensions/toggle":
                    result = session.extension_toggle(body)
                else:
                    self._send_json(
                        {"error": "未知路径"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                self._send_json(result)
                return
            self._send_json({"error": "未知路径"}, status=HTTPStatus.NOT_FOUND)
        except BusyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def _handle_distribution(self, method: str, path: str) -> None:
        """本地分发端点（M35-C）：状态 + 导出 / 预览 / 导入 / 内网源。

        默认关：所有动作一律 400，且**不导入分发模块、不记审计**（关闭态与
        未实现前一致）。开启后仍是用户本人动作（ADR-011），审计只记
        `distribution.export` / `distribution.import` 元数据（ADR-006）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        try:
            if method == "GET" and path == "/api/distribution":
                self._send_json(session.distribution_status())
                return
            if method == "POST":
                body = self._read_json()
                if path == "/api/distribution/export":
                    result = session.distribution_export(body)
                elif path == "/api/distribution/inspect":
                    result = session.distribution_inspect(body)
                elif path == "/api/distribution/import":
                    result = session.distribution_import(body)
                elif path == "/api/distribution/index":
                    result = session.distribution_index(body)
                elif path == "/api/distribution/install":
                    result = session.distribution_install(body)
                else:
                    self._send_json(
                        {"error": "未知路径"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                self._send_json(result)
                return
            self._send_json({"error": "未知路径"}, status=HTTPStatus.NOT_FOUND)
        except BusyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except ValueError as exc:
            payload: dict[str, Any] = {"error": str(exc)}
            code = getattr(exc, "code", "")
            if code:
                payload["code"] = code
            problems = getattr(exc, "problems", None)
            if problems:
                payload["problems"] = problems
            self._send_json(payload, status=HTTPStatus.BAD_REQUEST)
        except OSError as exc:
            self._send_json(
                {"error": f"分发文件操作失败：{exc}"},
                status=HTTPStatus.BAD_REQUEST,
            )

    def _handle_spec(self, method: str, path: str) -> None:
        """Spec 端点（M35-D）：状态 + 显式生成验证报告。

        默认关：一律 400，且不导入 spec 模块、不读写台账。开启后验证报告
        是用户本人动作（ADR-011），审计只记 `spec.verify` 元数据（ADR-006）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        if not session.config.spec_enabled:
            self._send_json(
                {"error": "Spec 驱动开发未启用（设 VIBE_SPEC=1）"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        try:
            if method == "GET" and path == "/api/spec":
                self._send_json(session.spec_status())
                return
            if method == "POST" and path == "/api/spec/verify":
                body = self._read_json()
                self._send_json(session.spec_verify(str(body.get("slug") or "")))
                return
            self._send_json({"error": "未知路径"}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except OSError as exc:
            self._send_json(
                {"error": f"spec 文件操作失败：{exc}"},
                status=HTTPStatus.BAD_REQUEST,
            )

    def _handle_tasks(self, method: str, path: str) -> None:
        """后台任务端点（M9-D）：`/api/tasks` 与 `/api/tasks/{id}[/cancel]`。

        `VIBE_ASYNC_AGENT=0`（默认）时 session.tasks 为 None：
        POST 明确 400、GET 回空列表，与未实现前逐字节一致。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "tasks", ...]

        if len(parts) == 2:  # /api/tasks
            if method == "POST":
                body = self._read_json()
                try:
                    self._send_json(session.task_submit(str(body.get("prompt") or "")))
                except AgentError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            if method == "GET":
                self._send_json({"tasks": session.task_list()})
                return
            self._send_json({"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return

        if len(parts) >= 3 and parts[2]:  # /api/tasks/{id}[/cancel]
            if parts[2] == "board":
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                if not getattr(session.config, "task_board_enabled", False):
                    self._send_json(
                        {"error": "任务看板未启用（VIBE_TASK_BOARD=0）"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                try:
                    self._send_json(session.task_board())
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            task_id = parts[2]
            is_cancel = len(parts) == 4 and parts[3] == "cancel"
            if is_cancel and method == "POST":
                self._read_json()
                cancelled = session.task_cancel(task_id)
                self._send_json({"ok": True, "cancelled": cancelled})
                return
            if method == "GET" and not is_cancel:
                result = session.task_status(task_id)
                if result is None:
                    self._send_json(
                        {"error": "任务不存在或未完成"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                self._send_json(result)
                return

        self._send_json({"error": "未知任务路径"}, status=HTTPStatus.NOT_FOUND)

    def _handle_schedules(self, method: str, path: str) -> None:
        """定时任务端点（M10）：`/api/schedules` 与 `/api/schedules/{id}[/delete|run]`。

        `VIBE_SCHEDULER=0`（默认，或未开 `VIBE_ASYNC_AGENT`）时 `session.scheduler`
        为 None：POST 明确 400、GET 回空列表 —— 与未实现前逐字节一致。触发的是
        **只读后台任务**（复用 M9-D 池），建/改/删属「用户本人动作」（ADR-011）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "schedules", ...]

        if len(parts) == 2:  # /api/schedules
            if method == "POST":
                body = self._read_json()
                try:
                    self._send_json(
                        session.job_create(
                            str(body.get("name") or ""),
                            str(body.get("schedule") or ""),
                            str(body.get("prompt") or ""),
                            enabled=bool(body.get("enabled", True)),
                        )
                    )
                except AgentError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            if method == "GET":
                self._send_json(
                    {
                        "jobs": session.job_list(),
                        "status": session.schedule_status()
                        or {"enabled": False, "jobCount": 0},
                    }
                )
                return
            self._send_json({"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return

        if len(parts) >= 3 and parts[2]:  # /api/schedules/{id}[/delete|run]
            job_id = parts[2]
            action = parts[3] if len(parts) == 4 else ""
            if method != "POST":
                self._send_json({"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
                return
            body = self._read_json()
            try:
                if action == "delete":
                    self._send_json({"ok": True, "deleted": session.job_delete(job_id)})
                    return
                if action == "run":
                    task_id = session.job_run_now(job_id)
                    if task_id is None:
                        self._send_json({"error": "任务不存在"}, status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"ok": True, "taskId": task_id})
                    return
                if action:
                    self._send_json(
                        {"error": "未知操作"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                # 无 action = 更新。只有 `enabled` 一个字段时走专用开关通道，
                # 审计动作区分为 `toggled`（开关）而不是 `updated`（改内容）。
                if body and set(body) <= {"enabled"}:
                    job = session.job_toggle(job_id, bool(body.get("enabled")))
                else:
                    payload: dict[str, Any] = {}
                    if "name" in body:
                        payload["name"] = str(body.get("name") or "")
                    if "schedule" in body:
                        payload["schedule"] = str(body.get("schedule") or "")
                    if "prompt" in body:
                        payload["prompt"] = str(body.get("prompt") or "")
                    if "enabled" in body:
                        payload["enabled"] = bool(body.get("enabled"))
                    job = session.job_update(job_id, **payload)
                if job is None:
                    self._send_json({"error": "任务不存在"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True, "job": job})
            except AgentError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        self._send_json({"error": "未知定时任务路径"}, status=HTTPStatus.NOT_FOUND)

    def _handle_agents(self, method: str, path: str) -> None:
        """智能体档案端点（M14-A）。

        - `GET  /api/agents`         列表 + 当前可用的只读工具名
        - `POST /api/agents`         新增 / 更新（`{profile: {...}}`）
        - `POST /api/agents/delete`  删除（`{id}`）

        无 DELETE 分支（沿用既有约定）；`VIBE_MULTI_AGENT=0` 时门面一律
        fail-closed（400），不返回空列表。
        """
        from ..agents.profile import AgentProfileError

        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "agents", ...]
        try:
            if len(parts) == 2:
                if method == "GET":
                    self._send_json(session.agent_profiles())
                    return
                if method == "POST":
                    body = self._read_json()
                    profile = body.get("profile") if isinstance(body, dict) else None
                    if not isinstance(profile, dict):
                        self._send_json(
                            {"error": "请求体需包含 profile 对象"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    self._send_json(session.agent_save(profile))
                    return
                self._send_json(
                    {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                )
                return

            if len(parts) == 3 and parts[2] == "delete":
                if method != "POST":
                    self._send_json(
                        {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                agent_id = str((body or {}).get("id") or "").strip()
                if not agent_id:
                    self._send_json(
                        {"error": "缺少 id"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                deleted = session.agent_delete(agent_id)
                self._send_json({"ok": True, "deleted": deleted})
                return

            self._send_json({"error": "未知智能体路径"}, status=HTTPStatus.NOT_FOUND)
        except (AgentError, AgentProfileError) as exc:
            # 档案文件被手改坏也回 400（带文件路径的人话），不伪装成 500。
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def _handle_agent_backends(self, method: str, path: str) -> None:
        """外部发言后端连接端点（M34-B）。

        - `GET  /api/agent-backends`       连接清单 + 用户级命令白名单
        - `POST /api/agent-backends`       整份保存（`{backends: [...]}`）
        - `POST /api/agent-backends/test`  只读自检（`{id}`）

        与档案同一个门：`VIBE_MULTI_AGENT=0` 时一律 400（fail-closed）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "agent-backends", ...]
        try:
            if len(parts) == 2:
                if method == "GET":
                    self._send_json(session.agent_backends())
                    return
                if method == "POST":
                    body = self._read_json()
                    if not isinstance(body, dict):
                        self._send_json(
                            {"error": "请求体需为对象"}, status=HTTPStatus.BAD_REQUEST
                        )
                        return
                    self._send_json(session.agent_backends_save(body))
                    return
                self._send_json(
                    {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                )
                return

            if len(parts) == 3 and parts[2] == "test":
                if method != "POST":
                    self._send_json(
                        {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                self._send_json(session.agent_backend_test(body or {}))
                return

            self._send_json(
                {"error": "未知外部后端路径"}, status=HTTPStatus.NOT_FOUND
            )
        except AgentError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def _handle_collaborations(self, method, path, query=None):
        from ..collaboration import CollaborationError
        session = self.server.ctx.session
        query = query or {}

        def one(name, default=""):
            values = query.get(name) or []
            return values[0] if values else default

        try:
            service = session.collaboration_service()
            parts = [part for part in path.split("/") if part]
            if len(parts) == 2 and method == "GET":
                # 列表只回摘要（见 service.summaries）：界面 2.5s 轮询一次，
                # 整份 body 里包含任务正文、验收结论和消息历史，没必要反复传。
                archived = one("archived") in {"1", "true", "yes"}
                try:
                    limit = int(one("limit", "30"))
                except ValueError:
                    raise CollaborationError("limit 需为整数")
                before = None
                if one("before"):
                    try:
                        before = float(one("before"))
                    except ValueError:
                        raise CollaborationError("before 需为时间戳")
                rows = service.summaries(before=before, limit=limit, archived=archived)
                next_before = rows[-1]["updatedAt"] if len(rows) == max(1, min(100, limit)) else None
                self._send_json({"projects": rows, "nextBefore": next_before, "archived": archived})
                return
            if len(parts) == 2 and method == "POST":
                body = self._read_json()
                if not isinstance(body, dict):
                    raise CollaborationError("请求体必须是对象")
                goal = body.get("goal", "")
                tasks = body.get("tasks")
                # 用户随消息带的 `@` 引用要一起进协作：附件（`file` 引用，来自
                # 输入框上传）会被复制进每个任务隔离目录的 attachments/，否则
                # 子智能体在隔离目录里只看得到空的 inputs/。
                attachments = [
                    ref["value"] for ref in validate_refs(
                        body.get("refs"),
                        extended=session.agent.config.context_refs_extended,
                    )
                    if ref["type"] == "file"
                ]
                if tasks is None:
                    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 12000:
                        raise CollaborationError("目标需为 1–12000 字")
                    # M32-B：草案创建时构建一次共同事实包，协调/执行/验收共用。
                    pack = None
                    if session.agent.config.collaboration_context_pack:
                        from ..agents.context_pack import build_context_pack
                        pack = build_context_pack(session.agent.config.workspace, goal, attachments)
                    tasks = service.runner.plan(goal, attachments, context=pack)
                    project = service.create(goal, tasks, body.get("requestId", ""), attachments,
                                             context_pack=pack.to_dict() if pack is not None else None)
                else:
                    project = service.create(goal, tasks, body.get("requestId", ""), attachments)
                self._send_json(project)
                return
            if len(parts) == 3 and method == "GET":
                project = service.get(parts[2])
                project["archived"] = service.archived(parts[2])
                self._send_json(project)
                return
            if len(parts) == 4 and method == "POST":
                key, action = parts[2:]
                if action == "start":
                    result = session.collaboration_start(key)
                elif action == "stop":
                    result = service.stop(key)
                elif action == "deliver":
                    result = session.collaboration_deliver(key)
                elif action in {"apply-preview", "apply", "rollback"}:
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise CollaborationError("请求体必须是对象")
                    if action == "apply-preview":
                        result = session.collaboration_preview_apply(
                            key, body.get("target", ""), body.get("strategy", "fail"))
                    elif action == "apply":
                        result = session.collaboration_apply(
                            key, body.get("target", ""), body.get("strategy", "fail"))
                    else:
                        result = session.collaboration_rollback(key, body.get("recordId", ""))
                elif action == "archive":
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise CollaborationError("请求体必须是对象")
                    result = service.archive(key, bool(body.get("archived", True)))
                elif action in {"revise", "message", "artifact"}:
                    body = self._read_json()
                    if not isinstance(body, dict):
                        raise CollaborationError("请求体必须是对象")
                    if action == "artifact":
                        file_path, artifact = service.artifact(key, body.get("taskId"), body.get("name"))
                        if artifact["bytes"] > 200000:
                            raise CollaborationError("预览最多支持 200 KB，请交付后查看文件")
                        result = {"artifact": artifact, "text": file_path.read_text(encoding="utf-8", errors="replace")}
                    elif action == "revise":
                        result = service.revise(key, body.get("tasks"), body.get("revision"))
                    else:
                        result = service.message(key, body.get("text"))
                else:
                    self._send_json({"error": "未知协作动作"}, status=404)
                    return
                self._send_json(result)
                return
            self._send_json({"error": "不支持的方法或路径"}, status=405)
        except (CollaborationError, AgentError, ValueError) as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _handle_discussions(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> None:
        """多智能体讨论端点（M14-C）。

        - `GET  /api/discussions`                 最近摘要
        - `POST /api/discussions`                 开一场（`requestId` 必填，幂等）
        - `POST /api/discussions/plan`            按议题识别临时角色（不落盘）
        - `GET  /api/discussions/{id}?after=<seq>` 详情 / 增量
        - `POST /api/discussions/{id}/message`     用户插话
        - `POST /api/discussions/{id}/resume`      续跑
        - `POST /api/discussions/{id}/stop`        停止
        - `POST /api/discussions/{id}/insert`      结论插入对话
        - `POST /api/discussions/{id}/dispatch`    结论作为任务下发

        `VIBE_MULTI_AGENT=0` 时门面一律 400（fail-closed）。并发起第二场 → 409。
        """
        from ..agents.discussion import DiscussionError

        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "discussions", ...]
        try:
            if len(parts) == 2:
                if method == "GET":
                    self._send_json(session.discussion_list())
                    return
                if method == "POST":
                    body = self._read_json()
                    if not isinstance(body, dict):
                        self._send_json(
                            {"error": "请求体需为 JSON 对象"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    self._send_json(session.discussion_start(body))
                    return
                self._send_json(
                    {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                )
                return

            # 自动识别角色：必须先于详情分支，否则 "plan" 会被当成讨论 id。
            if len(parts) == 3 and parts[2] == "plan":
                if method != "POST":
                    self._send_json(
                        {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                if not isinstance(body, dict):
                    self._send_json(
                        {"error": "请求体需为 JSON 对象"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                self._send_json(session.discussion_plan(body))
                return

            if len(parts) == 3:
                discussion_id = parts[2]
                if method != "GET":
                    self._send_json(
                        {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                after = (query.get("after") or [""])[0]
                self._send_json(session.discussion_detail(discussion_id, after))
                return

            if len(parts) == 4 and method == "POST":
                discussion_id, action = parts[2], parts[3]
                if action == "message":
                    body = self._read_json()
                    if not isinstance(body, dict):
                        self._send_json(
                            {"error": "请求体需为 JSON 对象"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    text = str(body.get("text") or "")
                    self._send_json(session.discussion_message(discussion_id, text))
                    return
                if action == "resume":
                    self._send_json(session.discussion_resume(discussion_id))
                    return
                if action == "stop":
                    self._send_json(session.discussion_stop(discussion_id))
                    return
                if action == "insert":
                    self._send_json(session.discussion_insert(discussion_id))
                    return
                if action == "dispatch":
                    self._send_json(session.discussion_dispatch(discussion_id))
                    return
                self._send_json(
                    {"error": "未知讨论动作"}, status=HTTPStatus.NOT_FOUND
                )
                return

            if len(parts) == 4:
                self._send_json(
                    {"error": "方法不支持"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                )
                return

            self._send_json({"error": "未知讨论路径"}, status=HTTPStatus.NOT_FOUND)
        except BusyError as exc:
            # 同一时刻只允许一场讨论：并发起第二场是冲突，不是坏参数。
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except (AgentError, DiscussionError) as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def _handle_remote(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        """远程设备工作面端点（M11）：连接管理 + 远程文件面 + 远程审查面。

        `VIBE_REMOTE=0`（默认）时门面 `_require_remote()` 一律 fail-closed（400），
        界面也不渲染「远程」面板 —— 与未实现前逐字节一致（无端点暴露）。

        这些端点是**用户本人动作**（ADR-011），不走审批漏斗 —— 但远端写入仍强制
        留底 + 乐观锁 + 受控覆盖（见 `Session.remote_save`），审计只记元数据。
        路径风格沿用既有约定：**没有 DELETE 分支**（删除类走 POST `.../delete`）。
        """
        session = self.server.ctx.session  # type: ignore[attr-defined]
        parts = [p for p in path.split("/") if p]  # ["api", "remote", ...]
        tail = parts[2] if len(parts) > 2 else ""
        leaf = len(parts) == 3

        try:
            # ---- /api/remote/state ------------------------------------------
            if tail == "state" and leaf:
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                self._send_json(session.remote_state())
                return

            # ---- /api/remote/connections[/{name}[/action]] -------------------
            if tail == "connections":
                self._handle_remote_connections(session, method, parts)
                return

            # ---- /api/remote/open -------------------------------------------
            if tail == "open" and leaf:
                if method != "POST":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                self._send_json(session.remote_open(str(body.get("connection") or "")))
                return

            # ---- /api/remote/roots ------------------------------------------
            if tail == "roots":
                if len(parts) == 3:
                    if method == "GET":
                        self._send_json(session.remote_roots())
                        return
                    if method == "POST":
                        body = self._read_json()
                        connection = str(body.get("connection") or "")
                        if not connection.strip():
                            self._send_json(
                                {"error": "缺少 connection 参数"},
                                status=HTTPStatus.BAD_REQUEST,
                            )
                            return
                        self._send_json(
                            session.remote_root_add(
                                connection,
                                str(body.get("sub") or ""),
                                str(body.get("label") or ""),
                            )
                        )
                        return
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                if len(parts) == 4 and parts[3] == "delete":
                    if method != "POST":
                        self._send_json(
                            {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                        )
                        return
                    body = self._read_json()
                    connection = str(body.get("connection") or "")
                    if not connection.strip():
                        self._send_json(
                            {"error": "缺少 connection 参数"},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    self._send_json(
                        session.remote_root_remove(connection, str(body.get("sub") or ""))
                    )
                    return

            # ---- /api/remote/tree -------------------------------------------
            if tail == "tree" and leaf:
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                self._send_json(
                    session.remote_tree(
                        (query.get("path") or [""])[0],
                        (query.get("connection") or [""])[0],
                    )
                )
                return

            # ---- /api/remote/file -------------------------------------------
            if tail == "file" and leaf:
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                rel = (query.get("path") or [""])[0]
                if not rel.strip():
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(session.remote_read_file(rel))
                return

            # ---- /api/remote/save -------------------------------------------
            if tail == "save" and leaf:
                if method != "POST":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                rel = str(body.get("path") or "")
                if not rel.strip():
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                content = body.get("content")
                if not isinstance(content, str):
                    self._send_json(
                        {"error": "content 必须是字符串"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                self._send_json(
                    session.remote_save(rel, content, str(body.get("expectedDigest") or ""))
                )
                return

            # ---- /api/remote/patch ------------------------------------------
            if tail == "patch" and leaf:
                if method != "POST":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                rel = str(body.get("path") or "")
                if not rel.strip():
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                search = body.get("search")
                replace = body.get("replace")
                if not isinstance(search, str) or not isinstance(replace, str):
                    self._send_json(
                        {"error": "search / replace 必须是字符串"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                self._send_json(
                    session.remote_patch(
                        rel,
                        search,
                        replace,
                        replace_all=bool(_body_flag(body, "replaceAll", "replace_all")),
                    )
                )
                return

            # ---- /api/remote/restore ----------------------------------------
            if tail == "restore" and leaf:
                if method != "POST":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                body = self._read_json()
                checkpoint_id = str(body.get("checkpointId") or "")
                if not checkpoint_id.strip():
                    self._send_json(
                        {"error": "缺少 checkpointId 参数"}, status=HTTPStatus.BAD_REQUEST
                    )
                    return
                self._send_json(session.remote_restore(checkpoint_id))
                return

            # ---- /api/remote/changes ----------------------------------------
            if tail == "changes" and leaf:
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                self._send_json(session.remote_changes())
                return

            # ---- /api/remote/diff -------------------------------------------
            if tail == "diff" and leaf:
                if method != "GET":
                    self._send_json(
                        {"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED
                    )
                    return
                rel = (query.get("path") or [""])[0]
                if not rel.strip():
                    self._send_json({"error": "缺少 path 参数"}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(
                    session.remote_diff(rel, (query.get("connection") or [""])[0])
                )
                return

            self._send_json({"error": "未知远程工作面路径"}, status=HTTPStatus.NOT_FOUND)
        except BusyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except StaleFileError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
        except SandboxViolation as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except AgentError as exc:
            self._send_json({"error": str(exc)}, status=_remote_error_status(exc))

    def _handle_remote_connections(self, session: Session, method: str, parts: list[str]) -> None:
        """连接管理端点：清单 / 新增 / 更新 / 删除 / 设默认 / 权限位 / 测试。

        `parts` = ["api", "remote", "connections", name?, action?]。
        """
        # /api/remote/connections
        if len(parts) == 3:
            if method == "GET":
                self._send_json(session.remote_connections())
                return
            if method == "POST":
                body = self._read_json()
                spec = body.get("connection") if isinstance(body.get("connection"), dict) else body
                if isinstance(spec, dict) and "default" in body:
                    spec = {**spec, "default": bool(body.get("default"))}
                self._send_json(session.remote_connection_add(spec))
                return
            self._send_json({"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return

        # /api/remote/connections/{name}[/action]
        name = parts[3]
        action = parts[4] if len(parts) > 4 else ""
        if method != "POST":
            self._send_json({"error": "不支持的方法"}, status=HTTPStatus.METHOD_NOT_ALLOWED)
            return
        body = self._read_json()
        if action == "delete":
            self._send_json(session.remote_connection_remove(name))
            return
        if action == "default":
            self._send_json(session.remote_connection_default(name))
            return
        if action == "test":
            self._send_json(session.remote_connection_test(name))
            return
        if action == "permissions":
            self._send_json(
                session.remote_connection_permissions(
                    name,
                    allow_write=_body_flag(body, "allowWrite", "allow_write"),
                    allow_shell=_body_flag(body, "allowShell", "allow_shell"),
                )
            )
            return
        if action:
            self._send_json({"error": "未知操作"}, status=HTTPStatus.NOT_FOUND)
            return
        # 无 action = 更新（与 /api/schedules/{id} 同款约定）。
        self._send_json(session.remote_connection_update(name, body))

    def _handle_get_settings(self, session: Session) -> None:
        """当前生效的模型配置 + 环境变量锁定情况。

        apiKey 只回末 4 位掩码，绝不回明文。`apiKeySet` 供界面判断「留空=不变更」。
        """
        cfg = session.agent.config
        key = cfg.api_key or ""
        masked = _mask_key(key)
        payload = {
                "model": cfg.model,
                "baseUrl": cfg.base_url,
                "apiKeyMasked": masked,
                "apiKeySet": bool(key),
                "workspace": str(cfg.workspace),
                "settingsPath": str(settings_path()),
                # 补全参数（D3+）：面板回填用；envLocked 已自动带上这四个键
                "fimEnabled": cfg.fim_enabled,
                "completionMaxTokens": cfg.completion_max_tokens,
                "completionPrefixChars": cfg.completion_prefix_chars,
                "completionSuffixChars": cfg.completion_suffix_chars,
                # MCP 开关（L 管理面）：面板回填用；envLocked 已自动带上 mcp_enabled
                "mcpEnabled": bool(getattr(cfg, "mcp_enabled", False)),
                # 图片输入（多模态）：面板回填用；envLocked 自动带 vision_mode。
                "visionMode": cfg.vision_mode,
                # 联网检索（M7）：九字段面板回填用；webSearchEndpoint 是按
                # provider 派生的只读展示（gateway = 治理面 <server>/api/v1/search），
                # 界面在 searxng 模式下才编辑 webSearchUrl。
                # envLocked 已自动带上全部 web 键。
                "webEnabled": bool(cfg.web_enabled),
                "webSearchProvider": cfg.web_search_provider,
                "webSearchUrl": cfg.web_search_url,
                "webSearchEndpoint": cfg.web_search_endpoint,
                "webFetchAllowPrivate": bool(cfg.web_fetch_allow_private),
                "webAllowHosts": cfg.web_allow_hosts,
                "webDenyHosts": cfg.web_deny_hosts,
                "webTimeout": cfg.web_timeout,
                "webMaxBytes": cfg.web_max_bytes,
                "webSearchMaxResults": cfg.web_search_max_results,
                # 多智能体讨论 / 协作执行（M30）：面板回填用；envLocked 已自动带上
                # multi_agent_enabled / collaboration_enabled。
                "multiAgentEnabled": bool(cfg.multi_agent_enabled),
                "collaborationEnabled": bool(cfg.collaboration_enabled),
                # 外部发言后端白名单（M34-B）：逗号分隔；envLocked 已自动带上。
                "agentCliAllowed": getattr(cfg, "agent_cli_allowed", "codex"),
                # 本地分发（M35-C）：密钥只回「是否已配置」+ 掩码，绝不回明文。
                "distributionKeySet": bool(_distribution_policy()["key"]),
                "distributionKeyMasked": _mask_key(_distribution_policy()["key"]),
                "distributionRequireSigned": bool(
                    _distribution_policy()["require_signed"]
                ),
                # 模型选择器（M9-I）：面板回填用（只读展示，配置来自环境变量 VIBE_MODEL_ROUTER*）
                "modelRouterEnabled": cfg.model_router_enabled,
                "modelRouterPolicy": cfg.model_router_policy,
                "modelRouterDefault": cfg.model_router_default,
                "envLocked": env_locked_fields(),
                # 模型档案（P3+）：常用自定义端点清单，只回掩码密钥。
                "modelProfiles": profiles_public_view(cfg.model, cfg.base_url),
                "modelProfilesPath": str(profiles_path()),
                # 「接入了治理面」与「模型配置被治理面接管」是两件事：
                # 前者只影响状态徽标，后者才决定界面能否保存（见 is_config_locked）。
                "governance": session.governance is not None,
                "modelLocked": session.governance is not None
                and is_config_locked(session.governance),
        }
        # 办公生态连接器（M35-F）：**只在门控开启时**追加字段 —— 关闭态
        # GET /api/settings 的响应形状与改造前逐字节一致。webhook 只回主机名。
        if cfg.connector_enabled:
            state = session.connector_state()
            payload["connectorEnabled"] = state["enabled"]
            payload["connectorWebhookSet"] = state["webhookSet"]
            payload["connectorWebhookHost"] = state["webhookHost"]
            payload["connectorProvider"] = state["provider"]
            payload["connectorProviderLocked"] = state["providerLocked"]
        self._send_json(payload)

    def _handle_models_list(self, session: Session, query: dict[str, list[str]]) -> None:
        """`GET /api/models?baseUrl=&apiKey=`：列出端点可用模型。

        `list_models` 会吞错返回空列表，因此这里只用于「有则展示」；要判断可达性请在
        界面用 POST /api/model/test（那里不吞错，避免假阳性）。
        """
        cfg = session.agent.config
        base_url = (query.get("baseUrl") or [""])[0].strip().rstrip("/") or cfg.base_url
        api_key = (query.get("apiKey") or [""])[0].strip() or cfg.api_key
        client = OpenAICompatClient(
            base_url, model="-", api_key=api_key, timeout=8, max_retries=0
        )
        self._send_json({"baseUrl": base_url, "models": client.list_models()})

    def _handle_model_test(self, session: Session, body: dict[str, Any]) -> None:
        """`POST /api/model/test`：探测可达性 + 顺带带回可用模型列表。

        用模块级 `probe_endpoint`（不吞异常）而不是会话客户端的 `list_models` ——
        后者连接失败会返回空列表，让自检给出「可达但无模型」的假阳性结论。
        """
        cfg = session.agent.config
        base_url = str(body.get("baseUrl") or "").strip().rstrip("/") or cfg.base_url
        api_key = str(body.get("apiKey") or "").strip() or cfg.api_key
        ok, message = probe_endpoint(base_url, api_key, timeout=5)
        models: list[str] = []
        if ok:
            client = OpenAICompatClient(
                base_url, model="-", api_key=api_key, timeout=8, max_retries=0
            )
            models = client.list_models()
        self._send_json({"ok": ok, "message": message, "baseUrl": base_url, "models": models})

    # ------------------------------------------------------------------ 上下文引用（P0-A）
    def _handle_refs(self, query: dict[str, list[str]]) -> None:
        """`@` 引用候选：`GET /api/refs?type=file|symbol|folder&q=&limit=`。

        只读、全部走 PathGuard，结果上限 `MAX_REF_ITEMS`。候选集与「引用时能真读到」
        的集合是同一套遍历口径（见 context/references 的 iter_workspace_*）——
        否则会出现「列表里点得到、真引用却被拒」这种最恼人的不一致。
        """
        paths = self.server.ctx.session.agent.paths  # type: ignore[attr-defined]
        session = self.server.ctx.session  # type: ignore[attr-defined]
        rtype = (query.get("type") or ["file"])[0].strip().lower()
        needle = (query.get("q") or [""])[0].strip().lower()
        try:
            limit = int((query.get("limit") or [str(MAX_REF_ITEMS)])[0])
        except ValueError:
            limit = MAX_REF_ITEMS
        limit = max(1, min(limit, MAX_REF_ITEMS))

        extended = bool(session.agent.config.context_refs_extended)
        allowed = _REF_TYPES + (_EXTENDED_REF_TYPES if extended else ())
        if rtype not in allowed:
            self._send_json(
                {"error": f"不支持的 type：{rtype!r}（仅 {'/'.join(allowed)}）"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        items: list[dict[str, str]] = []
        if rtype == "symbol":
            for rel, symbol in iter_workspace_symbols(paths):
                if needle and needle not in symbol.name.lower() and needle not in rel.lower():
                    continue
                marker = "◆" if symbol.kind == KIND_TYPE else "·"
                items.append(
                    {
                        "type": "symbol",
                        # 值里带文件路径，解析时能精确定位到那一个符号
                        "value": f"{rel}::{symbol.name}",
                        "label": f"{marker} {symbol.name}",
                        "detail": f"{rel}:{symbol.line}",
                    }
                )
                if len(items) >= limit:
                    break
        elif rtype == "folder":
            for rel in iter_workspace_dirs(paths):
                if needle and needle not in rel.lower():
                    continue
                items.append({"type": "folder", "value": rel, "label": f"{rel}/", "detail": "目录"})
                if len(items) >= limit:
                    break
        elif rtype == "docs":
            # 文档目录：与 folder 同一遍历口径，界面选中后按目录引用。
            for rel in iter_workspace_dirs(paths):
                if needle and needle not in rel.lower():
                    continue
                items.append(
                    {"type": "docs", "value": rel, "label": f"{rel}/", "detail": "文档目录"}
                )
                if len(items) >= limit:
                    break
        elif rtype == "term":
            # 终端会话：value 是 termId；界面选中后先推快照换 token，再作为 ref。
            cfg = session.agent.config
            if cfg.terminal_enabled:
                for alive in (session.term_list().get("sessions") or []):
                    if not isinstance(alive, dict):
                        continue
                    term_id = str(alive.get("id") or "")
                    if not term_id:
                        continue
                    label = str(alive.get("label") or term_id)
                    if needle and needle not in label.lower() and needle not in term_id.lower():
                        continue
                    items.append(
                        {
                            "type": "term",
                            "value": term_id,
                            "label": f"▣ {label}",
                            "detail": "终端输出（选择后推送快照）",
                        }
                    )
                    if len(items) >= limit:
                        break
        elif rtype == "web":
            # 网页没有候选：由用户手填 URL，故这里恒空（界面给输入框）。
            items = []
        else:  # file
            for rel in iter_workspace_files(paths):
                if needle and needle not in rel.lower():
                    continue
                items.append({"type": "file", "value": rel, "label": rel, "detail": "文件"})
                if len(items) >= limit:
                    break

        self._send_json({"type": rtype, "items": items})

    # ------------------------------------------------------------------ Git（P0-C）
    def _guard_ref_path(self, raw: str) -> str | None:
        """把查询参数里的路径过一遍 PathGuard，返回工作区相对路径。

        与 `/api/file` 同一口径：前端传进来的 path 一样是不可信输入 ——
        不能因为「反正 git 只看仓库内的东西」就跳过校验。
        越权时抛 `SandboxViolation`（由调用方转 403）。
        """
        text = (raw or "").strip()
        if not text:
            return None
        paths = self.server.ctx.session.agent.paths  # type: ignore[attr-defined]
        return paths.relative(paths.check_list(text))

    def _handle_commit_message(self, session: Session) -> None:
        """`POST /api/git/commit-message`：生成提交信息文本，**不提交**。

        刻意只返回文本（见 P0 计划 §5「明确不做」）：提交动作仍是用户在终端里
        跑 `git commit`，或让 Agent 走 `run_command`（REVIEW 级审批）——
        把提交收进这个端点等于给「不可配置的红线」开一个新入口。
        """
        root = session.agent.config.workspace
        data = gitinfo.diff(root, ref="HEAD", staged=False)
        if not data.get("available"):
            self._send_json(
                {"error": f"{data.get('reason') or '当前工作区不是 git 仓库'}；无法生成提交信息"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        state = gitinfo.status(root)
        entries = state.get("entries") or []
        diff = data.get("diff") or ""
        if not diff and not entries:
            self._send_json(
                {"error": "工作区相对 HEAD 没有任何改动，无需生成提交信息"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return

        branch = state.get("branch") or ""
        recent = gitinfo.log(root, 8).get("commits") or []
        prompt = build_commit_prompt(branch, entries, recent, diff)

        try:
            response = session.agent.client.chat(
                [{"role": "user", "content": prompt}], temperature=0.2
            )
        except LLMError as exc:
            self._send_json(
                {"error": f"模型调用失败，无法生成提交信息：{exc}"},
                status=HTTPStatus.BAD_GATEWAY,
            )
            return

        message = strip_code_fence(response.content or "")
        if not message:
            self._send_json(
                {"error": "模型没有返回任何内容，请重试或换一个模型"},
                status=HTTPStatus.BAD_GATEWAY,
            )
            return

        session.agent.audit.record(
            "git.commit_message",
            branch=branch,
            files=len(entries),
            added=data.get("added", 0),
            removed=data.get("removed", 0),
            # diff 与 message 正文都只留本机（ADR-006），上传的是指纹与长度
            diff=diff or None,
            message_chars=len(message),
        )
        self._send_json(
            {
                "message": message,
                "branch": branch,
                "files": len(entries),
                "added": data.get("added", 0),
                "removed": data.get("removed", 0),
            }
        )

    def _handle_git_write(self, session: Session, action) -> None:
        """跑一个 Git 写操作并把结果翻成 HTTP 响应（B3）。

        状态码语义（M7-PLAN B3）：非仓库 → 既有 `available:false` 范式（200）；
        git 自身失败（无上游 / 钩子拒绝 / 非快进）→ **409 + stderr 首行摘要**；
        路径越界 / 敏感 / `.vibe` → 400；执行中 → 409；成功 → 200 + 最新
        `status()` 快照（省一次往返刷新）。
        """
        try:
            result = action()
        except BusyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)
            return
        except SandboxViolation as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if not result.get("available"):
            self._send_json(result)  # 200：不是 git 仓库，界面显示原因
            return
        if not result.get("ok"):
            self._send_json(
                {"error": result.get("reason") or "git 操作失败"},
                status=HTTPStatus.CONFLICT,
            )
            return
        payload = {**gitinfo.status(session.agent.config.workspace), "ok": True}
        for key in ("checkpointId", "oid", "blocks", "counts", "markers"):
            if key in result:
                payload[key] = result.get(key)
        self._send_json(payload)

    # ------------------------------------------------------------------ SSE
    def _serve_events(self, query: dict[str, list[str]]) -> None:
        ctx = self.server.ctx  # type: ignore[attr-defined]
        since = 0
        raw_since = (query.get("since") or ["0"])[0]
        if raw_since.isdigit():
            since = int(raw_since)
        last_event_id = self.headers.get("Last-Event-ID")
        if last_event_id and last_event_id.isdigit():
            since = max(since, int(last_event_id))

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "keep-alive")
        # 明确告诉任何中间层不要缓冲，否则事件会攒着一起到，实时性全丢
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        # 先订阅再发欢迎帧：这样「订阅之后、欢迎帧之前」产生的事件会被排进队列，
        # 按顺序在欢迎帧之后送达。反过来的话会有一个丢事件的窗口。
        subscription = ctx.bus.subscribe(since=since)

        # session.ready 刻意不带 id 行：它不参与 Last-Event-ID 的推进，
        # 只是个「欢迎帧」，把当前会话全貌交给刚连上的界面。
        try:
            self._sse_chunk(
                "event: session.ready\ndata: "
                + json.dumps(
                    {"type": P.SESSION_READY, **ctx.session.describe()},
                    ensure_ascii=False,
                )
                + "\n\n"
            )

            while not ctx.shutdown.is_set():
                event = subscription.get(timeout=KEEPALIVE_SECONDS)
                if event is None:
                    if not self._sse_chunk(": keepalive\n\n"):
                        break  # 客户端已断开
                    continue
                payload = json.dumps(event, ensure_ascii=False, default=str)
                frame = f"id: {event['id']}\nevent: {event['type']}\ndata: {payload}\n\n"
                if not self._sse_chunk(frame):
                    break
        finally:
            subscription.close()
            # 结束分块流
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception:
                pass

    def _sse_chunk(self, text: str) -> bool:
        """写一个分块。返回 False 表示客户端已断开。"""
        data = text.encode("utf-8")
        try:
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    # ------------------------------------------------------------------ 预览（O1）
    def _serve_preview(self, path: str) -> None:
        """`GET /preview/<relpath>`：只读地静态服务工作区里的网页资源（O/P1-11）。

        与静态壳的分工：壳服务的是应用自己的 UI_DIR，这里服务的是**用户工作区**，
        因此三件事必须同时成立：

        1. **只读、且经 PathGuard** —— `check_read` 负责越狱/策略/敏感文件三关；
           再额外拒绝任何落在 `.vibe/` 内的路径（基线/审计/图片目录是 host 私产，
           不该经由预览端口对外暴露）。
        2. **MIME 白名单** —— 只放文本/web 资源，`.exe` 之类一律 403。
        3. **专用 CSP + Referrer-Policy: no-referrer** —— 预览页与界面同源，
           必须焊死它的网络出口（见 PREVIEW_CSP），且不允许把带 token 的 Referer 带出去。

        目录请求回落该目录下的 `index.html`（「打开这个文件夹的首页」）。
        """
        ctx = self.server.ctx  # type: ignore[attr-defined]
        paths = ctx.session.agent.paths
        raw = urllib.parse.unquote(path[len("/preview") :].lstrip("/"))

        try:
            target = paths.check_read(raw)
        except SandboxViolation as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return

        # `.vibe/` 是 host 私产（审计 / 检查点 / 图片 / 视觉基线）：预览端口不碰它。
        rel = paths.relative(target)
        if ".vibe" in rel.split("/"):
            self._send_json(
                {"error": "拒绝预览 .vibe 内部目录（审计与检查点专用）"},
                status=HTTPStatus.FORBIDDEN,
            )
            return

        # 目录请求 → 回落该目录下的 index.html（仅在确实是目录时才回落）。
        if target.is_dir():
            # 无尾斜杠时必须先 301 到带斜杠的地址：页内相对资源（`app.css`）是按
            # **URL 层级**解析的，停在 `/preview/site` 会把它们解析成
            # `/preview/app.css` → 404。目录请求本来就该带斜杠，重定向是标准做法。
            if not path.endswith("/"):
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", path + "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            target = paths.check_read(str(target / "index.html"))

        if not target.is_file():
            self._send_json({"error": "资源不存在"}, status=HTTPStatus.NOT_FOUND)
            return

        content_type = _PREVIEW_MIME.get(target.suffix.lower())
        if content_type is None:
            self._send_json(
                {
                    "error": (
                        f"不支持预览该类型的资源（{target.suffix or '无后缀'}）；"
                        "预览只服务文本 / 网页资源"
                    )
                },
                status=HTTPStatus.FORBIDDEN,
            )
            return

        try:
            size = target.stat().st_size
        except OSError as exc:
            self._send_json({"error": f"读取失败：{exc}"}, status=HTTPStatus.NOT_FOUND)
            return
        if size > _PREVIEW_MAX_BYTES:
            self._send_json(
                {"error": f"资源过大（{size} 字节），超出预览上限"},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return

        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", PREVIEW_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _serve_preview_draft(self, path: str) -> None:
        """`GET /preview-draft/<token>/<relpath>`：审批期草稿的只读服务面（P1-2）。

        与原文件的 `/preview/` 同一套口径 —— 同一 MIME 白名单、同一体积上限、
        同一 `PREVIEW_CSP`、同样 `no-store`。差别只在**内容来源**：

        · 路径在草稿清单里 → 用内存里「补丁应用之后」的正文（**绝不落盘**）；
        · 否则 → 从磁盘读当前文件（页面引用的图片、字体、未被改动的资源）。

        为什么后者必要：`index.html` 与 `style.css` 常在同一批改动里。只喂改后的
        HTML、CSS 却读旧文件，预览会呈现「新结构配旧样式」—— 那是**假的**效果，
        比看不到预览更容易误导审批。草稿清单里同时存 CSS，这里就能自动对上。

        URL 里带的是**完整工作区相对路径**（而非相对草稿目录），因此文档里的
        `app.css` / `./img/x.png` 这类相对引用会自然落到同一棵树上的正确位置，
        不需要额外的 base 重写。这也是为什么草稿 URL 不会是「一个裸 token」。
        """
        ctx = self.server.ctx  # type: ignore[attr-defined]
        session = ctx.session
        paths = session.agent.paths

        raw = urllib.parse.unquote(path[len("/preview-draft/") :])
        token, _, sub = raw.partition("/")
        if not token:
            self._send_json({"error": "缺少草稿凭据"}, status=HTTPStatus.NOT_FOUND)
            return

        scope = session.draft_scope(token)
        if not scope:
            # 「没见过这个 token」与「审批已结束」对外一律同一个答复：
            # 区分开来就等于给 token 提供一个存在性探针。
            self._send_json(
                {"error": "草稿已失效（审批已结束，或凭据无效）"},
                status=HTTPStatus.NOT_FOUND,
            )
            return

        if not sub:
            # 裸 token → 跳到主文档。与 `/preview/<dir>` 补尾斜杠同理：
            # 停在上一层会让文档内的相对资源解析到错误层级。
            location = "/preview-draft/{}/{}".format(
                token, urllib.parse.quote(scope["primary"])
            )
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if sub in scope["files"]:
            body = scope["files"][sub].encode("utf-8")
            content_type = mime_for(sub) or "text/html; charset=utf-8"
        else:
            try:
                target = paths.check_read(sub)
            except SandboxViolation as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
                return

            rel = paths.relative(target)
            if ".vibe" in rel.split("/"):
                self._send_json(
                    {"error": "拒绝预览 .vibe 内部目录（审计与检查点专用）"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            if target.is_dir() or not target.is_file():
                self._send_json({"error": "资源不存在"}, status=HTTPStatus.NOT_FOUND)
                return

            content_type = mime_for(rel)
            if content_type is None:
                self._send_json(
                    {
                        "error": (
                            f"不支持预览该类型的资源（{target.suffix or '无后缀'}）；"
                            "预览只服务文本 / 网页资源"
                        )
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            try:
                size = target.stat().st_size
            except OSError as exc:
                self._send_json({"error": f"读取失败：{exc}"}, status=HTTPStatus.NOT_FOUND)
                return
            if size > _PREVIEW_MAX_BYTES:
                self._send_json(
                    {"error": f"资源过大（{size} 字节），超出预览上限"},
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
                return
            body = target.read_bytes()

        # 内存草稿同样过上限：一份 20 MiB 的 HTML 能把渲染线程卡住，
        # 而「原文件不会这么大」这个假设对模型产出的内容并不成立。
        if len(body) > _PREVIEW_MAX_BYTES:
            self._send_json(
                {"error": f"草稿过大（{len(body)} 字节），超出预览上限"},
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", PREVIEW_CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ 静态
    def _page_csp(self) -> str:
        """界面文档发的 CSP。

        默认就是 `CSP` 原文；只有「真实应用预览」这一档打开时才换成放宽 `frame-src`
        的那一版（见 `csp_with_external_preview`）。之所以做成方法而不是模块级常量：
        门控是**运行时配置**（`VIBE_PREVIEW_EXTERNAL` / 设置页都能改），在导入期
        烤成常量就再也跟不上切换工作区之后的新 config 了。

        **P3 不新增放宽点**：远端预览的转发落地在本机 `127.0.0.1:<port>`，正好落在
        ADR-039 已经放行的那一条 `frame-src` 里。所以这里的判断是「或」而不是
        再拼一份 CSP —— 全项目放开帧的来源仍然只有一处，审计起来只需要看一个函数。
        """
        cfg = getattr(self.server.ctx.session, "config", None)  # type: ignore[attr-defined]
        if getattr(cfg, "preview_external", False) or getattr(cfg, "preview_remote", False):
            return csp_with_external_preview()
        return CSP

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        candidate = (UI_DIR / rel).resolve()

        # 静态目录下的路径穿越防护：解析后必须仍在 UI_DIR 内
        if UI_DIR.resolve() not in candidate.parents and candidate != UI_DIR.resolve():
            self._send_json({"error": "非法路径"}, status=HTTPStatus.FORBIDDEN)
            return
        if not candidate.is_file():
            self._send_json({"error": "资源不存在"}, status=HTTPStatus.NOT_FOUND)
            return

        body = candidate.read_bytes()
        content_type = _MIME.get(candidate.suffix.lower(), "application/octet-stream")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self._page_csp())
        # 启动页 URL 带 ?token=…，禁止把 Referer 带到第三方，避免令牌外泄
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ 工具
    def _read_json(self, *, limit: int = MAX_BODY_BYTES) -> dict[str, Any]:
        """读取 JSON 请求体。`limit` 供上传图片这类**大请求体**端点放宽上限。"""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > limit:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        # 记下已消费的字节：收尾 _drain_body 只排空**剩余**部分，避免重复读而阻塞。
        self._body_remaining = max(0, self._body_remaining - len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _drain_body(self) -> None:
        """排空本请求**未被读取**的请求体，杜绝 keep-alive 下的连接污染。

        HTTP/1.1 keep-alive 下，客户端发来的字节若遗留在接收缓冲区，连接关闭时
        （尤其 Windows）会发出 TCP RST —— 客户端读到响应头、再读响应体时即报
        `ConnectionAbortedError [WinError 10053]`；残留字节还会被当作同一连接上
        下一请求的开头（请求走私式的错位）。

        大多数处理器会经 `_read_json` 主动读完请求体，这里剩下的一般是 0；
        但**直接回 400/403 而不读体的分支**（如跨工作区恢复被拒）必须靠这里兜底。
        """
        remaining = self._body_remaining
        if remaining <= 0:
            return
        self._body_remaining = 0
        if remaining > MAX_BODY_BYTES:
            # 体量超出正常上限：与其阻塞在一段来路不明的巨体上，不如断连 ——
            # 这类请求本就已被拒，不影响正常路径。
            self.close_connection = True
            return
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            # 读不动就放弃排空并断连，绝不把不干净的连接留给下一请求。
            self.close_connection = True

    def _send_json(
        self,
        payload: dict[str, Any],
        *,
        status: int = HTTPStatus.OK,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_empty(self, status: int, *, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _send_file(self, path: Path, content_type: str) -> None:
        """发送文件下载响应（P1 PPT 导出用）。"""
        data = path.read_bytes()
        # HTTP 头只能 ASCII：中文文件名走 RFC 5987 filename*=UTF-8''<pct-encoded>
        quoted_name = urllib.parse.quote(path.name)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quoted_name}",
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        """读取 POST 请求的 JSON body。"""
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}


# --------------------------------------------------------------------------- 生命周期
class HostServer:
    """把「构建 → 启动 → 关闭」这几步包起来，便于 CLI 与测试复用。"""

    def __init__(
        self,
        config: Config,
        *,
        port: int = 0,
        client: Any = None,
        verbose: bool = False,
        guard: HostGuard | None = None,
        store: SessionStore | None = None,
    ) -> None:
        self.bus = EventBus()
        # 会话持久化（A2）：store 由调用方按配置构造后传入（见 main()）。
        # 这里不做默认创建 —— 测试与临时进程不该悄悄往 ~/.vibe/sessions.db 写数据。
        self.store: SessionStore | None = store
        self.config = config
        session = Session(config, bus=self.bus, client=client, store=self.store)
        # 先绑定端口再建 guard：guard 需要实际端口才能拼出合法的 Origin 白名单
        self._server = VibeServer(("127.0.0.1", port))
        actual_port = self._server.server_address[1]
        self.guard = guard or HostGuard(
            port=actual_port, allow_query_token=config.allow_query_token
        )
        # registry / store / client 一并交给 ctx：切换工作区时要用它们原样重建
        # 一套新上下文，而不是从头再猜一遍（见 ServerContext.switch_workspace）。
        self.ctx = ServerContext(
            session,
            self.guard,
            verbose=verbose,
            store=self.store,
            registry=session.registry,
            client=client,
        )
        self._server.ctx = self.ctx

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        return self.guard.launch_url

    @property
    def session(self) -> Session:
        """当前会话 —— 始终与 ctx 同源，不存快照。

        W1 切换工作区时 ServerContext 会把整个 Session 对象换掉，若这里存过
        一份引用，host.session 就会滞留在旧工作区（shutdown 也会中断错对象）。
        """
        return self.ctx.session

    def serve_forever(self) -> None:
        self._server.serve_forever(poll_interval=0.3)

    def shutdown(self) -> None:
        self.ctx.shutdown.set()
        self.session.interrupt()
        if self.session._collaboration is not None:
            self.session._collaboration.close()
        self._server.shutdown()
        self._server.server_close()
        if self.store is not None:
            self.store.close()

    def start_background(self) -> threading.Thread:
        thread = threading.Thread(target=self.serve_forever, name="vibe-http", daemon=True)
        thread.start()
        return thread


def restore_latest_session(
    store: "SessionStore", workspace: str
) -> tuple[str, list[dict[str, Any]]] | None:
    """挑出本工作区**最近一条**会话供启动续接（重启接着聊）。

    返回 ``(sessionId, messages)``；没有历史 / 消息为空 / 序列不合法（孤立 tool
    消息会被上游直接拒掉）/ 读不出来时返回 ``None`` —— 调用方据此降级为新会话。
    与 SessionStore 的「坏库自愈」同一纪律：历史丢了可以接受，服务起不来不行。
    """
    try:
        rows = store.list_sessions(workspace=workspace, limit=1)
        if not rows:
            return None
        sid = str(rows[0]["id"])
        messages = store.get_messages(sid)
        if not messages:
            return None
        if validate_message_group(messages):
            return None
        return sid, messages
    except Exception:  # noqa: BLE001 — 读历史失败不该拦服务启动
        return None


def main(argv: list[str] | None = None) -> int:
    """`python -m agent_core.host` 的入口：起服务并打开界面。"""
    import argparse
    import sys

    from .. import ui

    ui.init_console()
    parser = argparse.ArgumentParser(
        prog="vibe-agent-host",
        description="本地化 Vibe Coding Agent —— 桌面客户端后端服务",
    )
    parser.add_argument("--workspace", "-w", default=".", help="工作区目录")
    parser.add_argument("--port", type=int, default=0, help="监听端口，0 表示自动分配")
    parser.add_argument("--model", help="模型名")
    parser.add_argument("--base-url", help="OpenAI 兼容接入地址")
    parser.add_argument("--api-key", help="API Key")
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    parser.add_argument(
        "--print-url",
        action="store_true",
        help="把访问地址以 VIBE_URL=... 的形式打到 stdout（供桌面壳解析）",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="输出每个 HTTP 请求")
    args = parser.parse_args(argv)

    cli_overrides: dict[str, object] = {}
    if args.model:
        cli_overrides["model"] = args.model
    if args.base_url:
        cli_overrides["base_url"] = args.base_url.rstrip("/")
    if args.api_key:
        cli_overrides["api_key"] = args.api_key

    # 模型配置优先级：环境变量 > ~/.vibe/settings.json（界面保存）> 命令行 > 内核默认。
    # 注意 Config.load 里显式 overrides 会盖过环境变量，所以「环境变量已设置时不给该
    # 字段传 override」这层判断必须放在这里（见 host/settings.py 的说明）。
    overrides: dict[str, object] = dict(
        effective_model_overrides(os.environ, load_settings(), cli_overrides)
    )
    # 补全参数（D3+）与模型字段同一优先级链：环境变量 > settings.json > 内核默认。
    overrides.update(effective_completion_overrides(os.environ, load_settings()))
    # MCP 开关（L 管理面）：与模型/补全同一优先级链；关闭时不 spawn 任何子进程。
    overrides.update(effective_mcp_overrides(os.environ, load_settings()))
    # 图片输入（多模态）：与上面同一条优先级链，默认 off。
    overrides.update(effective_vision_overrides(os.environ, load_settings()))
    # 联网检索九字段（M7）：与模型/补全/MCP 同一优先级链；默认关闭时
    # 工具清单与 M6 现状逐字节一致（web 工具不注册）。
    overrides.update(effective_web_overrides(os.environ, load_settings()))
    # 多智能体讨论 / 协作执行（M30）：与上面同一条优先级链，默认关闭。
    overrides.update(effective_agent_mode_overrides(os.environ, load_settings()))
    # 审批模式（Composer V2）：只影响 SAFE 级；REVIEW 恒人工确认（ADR-008）。
    overrides.update(effective_approval_overrides(os.environ, load_settings()))

    try:
        config = Config.load(args.workspace, **overrides)
    except ConfigError as exc:
        ui.error(str(exc))
        return 2

    # 会话持久化（A2）：生产入口按配置建库；坏库由 SessionStore 自愈，
    # 构造本身的意外只降级为「不持久化」，绝不拦服务启动。
    store: SessionStore | None = None
    if config.session_persist:
        try:
            db_path = Path(config.session_db) if config.session_db else default_session_db_path()
            store = SessionStore(db_path)
        except Exception as exc:  # noqa: BLE001
            ui.info(f"会话持久化不可用（{type(exc).__name__}），本次不落盘。")
            store = None

    host = HostServer(config, port=args.port, verbose=args.verbose, store=store)
    # 重启续接（D）：自动恢复该工作区最近一次会话，让「关掉软件再打开」能接着聊。
    # 无历史 / 成组校验不过（restore_latest_session 返回 None）或恢复时忙
    # （BusyError，此处不可能）都降级为新会话，绝不拦服务启动。
    if store is not None:
        restored = restore_latest_session(store, str(config.workspace))
        if restored is not None:
            sid, messages = restored
            try:
                host.ctx.session.resume(messages, session_id=sid)
                ui.info(f"已恢复上次会话 {sid}（{len(messages)} 条消息）。")
            except Exception as exc:  # noqa: BLE001
                ui.info(f"恢复上次会话失败（{type(exc).__name__}），从新会话开始。")
    ui.rule("Vibe Coding Agent · 桌面端")
    ui.info(f"工作区  {config.workspace}")
    ui.info(f"模型    {config.model} @ {config.base_url}")
    if args.print_url:
        # 给壳（Electron 主进程）解析用：单独一行，便于逐行读取
        print(f"VIBE_URL={host.url}", flush=True)
    ui.ok(f"界面地址 {host.url}")
    # 诊断日志环：只留一行启动摘要（地址/工作区/模型），供排障时确认
    # 「服务到底是哪个工作区、连的哪个模型」。出口会再脱敏一遍。
    LOGS.add(
        "info",
        "host",
        f"启动 {host.url} | workspace={config.workspace} | model={config.model}",
    )
    ui.info("按 Ctrl+C 退出。")

    if not args.no_open:
        threading.Thread(
            target=lambda: (time.sleep(0.4), webbrowser.open(host.url)),
            daemon=True,
        ).start()

    try:
        host.serve_forever()
    except KeyboardInterrupt:
        print()
        ui.info("正在关闭…")
    finally:
        host.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
