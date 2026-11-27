"""语言服务器生命周期（E3）—— 按需启停、空闲回收、崩一次就标记不可用。

## 为什么要有这一层

语言服务器是**常驻进程**，而用户可能开着界面几个小时只看几个文件。
「进程常驻」与「用得少」放在一起就是资源泄漏：内存、文件句柄、以及
排障时一串看不出用途的孤儿进程。因此这里的策略是：

- 按 `(工作区, 语言)` 缓存实例，同一种语言只起一个进程；
- **空闲 `lsp_idle_seconds`（默认 300 秒）自动 shutdown** —— 不常驻；
- 进程退出时 `atexit` 兜底清理，Windows 上钩子失效也不会留下孤儿；
- 崩溃后**自动重启一次**，再失败就把这门语言标记为不可用（避免每次请求
  都去 spawn 一个必然失败的二进制，把界面卡住）。

## 与前端的边界

这一层只产出**数据**（诊断、定义位置、重命名的逐文件编辑），
绝不落盘。落盘在 `host/session.py` 里走补丁引擎 + 检查点 + 审计（ADR-004/011）。

语言服务器只在本机跑，不含远端服务器模式（ADR-014）。
"""

from __future__ import annotations

import atexit
import hashlib
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import servers
from .client import LspClient, LspError
from ..diagnostics import TIMING

DEFAULT_IDLE_SECONDS = 300
# 单个请求的等待上限。语言服务器首次索引一个项目可能要几秒，
# 但超过这个数通常意味着它卡住了（或根本没实现该方法）。
_REQUEST_TIMEOUT = 20.0
# 诊断是「服务器主动推」的，但我们不能无限等：没装好/不支持的文件
# 可能永远不推。等不到就给空结果（界面显示「暂无诊断」而不是转圈）。
_DIAGNOSTICS_TIMEOUT = 8.0

# 阅读辅助（M26）的正文上限：悬停/签名都是浮层，不能把整页文档塞进去。
_HOVER_PART_CHARS = 4000
_HOVER_TOTAL_CHARS = 8000
_HOVER_PARTS = 16
_SIGNATURE_LIMIT = 5
_SIGNATURE_PARAMS = 32
_SIGNATURE_LABEL_CHARS = 500
_SIGNATURE_DOC_CHARS = 2000

# 符号补全（M28）：候选是弹层，条数与单条文本都必须有界。
_COMPLETION_LIMIT = 200
_COMPLETION_LABEL_CHARS = 300
_COMPLETION_DETAIL_CHARS = 200
_COMPLETION_DOC_CHARS = 2000
_COMPLETION_META_CHARS = 200

_SEVERITY = {1: "error", 2: "warning", 3: "info", 4: "hint"}

# LSP `SymbolKind` → 中文标签。界面直接显示，未知种类回「符号」而不是数字。
_SYMBOL_KINDS: dict[int, str] = {
    1: "文件",
    2: "模块",
    3: "命名空间",
    4: "包",
    5: "类",
    6: "方法",
    7: "属性",
    8: "字段",
    9: "构造函数",
    10: "枚举",
    11: "接口",
    12: "函数",
    13: "变量",
    14: "常量",
    15: "字符串",
    16: "数字",
    17: "布尔",
    18: "数组",
    19: "对象",
    20: "键",
    21: "空",
    22: "枚举成员",
    23: "结构体",
    24: "事件",
    25: "运算符",
    26: "类型参数",
}

# `CodeActionKind` → 中文标签。前缀匹配（如 `refactor.extract.function`）回大类。
_ACTION_KIND_LABELS: dict[str, str] = {
    "quickfix": "快速修复",
    "refactor": "重构",
    "refactor.extract": "提取",
    "refactor.inline": "内联",
    "refactor.rewrite": "重写",
    "source": "源码操作",
    "source.organizeImports": "整理导入",
    "source.fixAll": "全部修复",
}


def _uri_to_path(uri: str) -> Path | None:
    """`file:///C:/x/y.py` → `C:\\x\\y.py`；非 file 协议返回 None。

    语言服务器有时会返回 `untitled:` 或 `jdt:` 之类我们自己不认识的 scheme，
    直接判 None 比构造出一个离谱路径要好。
    """
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return None
    if parts.scheme and parts.scheme != "file":
        return None
    raw = urllib.parse.unquote(parts.path or "")
    if not raw:
        return None
    # Windows 上 url path 形如 /C:/dir/file，去掉前导斜杠
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    try:
        return Path(raw)
    except (OSError, ValueError):
        return None


def _read_text(path: Path) -> str:
    """按发送给语言服务器的口径读文件：统一 \\n，容错解码。"""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class _Entry:
    """一个 `(工作区, 语言)` 的活实例。"""

    client: LspClient
    language: str
    workspace: str
    last_used: float
    # 已同步给服务器的文档：uri -> 内容指纹（bool 简化成「内容是否已同步」）
    synced: dict[str, str] = field(default_factory=dict)
    restarts: int = 0
    request_count: int = 0

    def to_api(self, now: float) -> dict[str, Any]:
        return {
            "language": self.language,
            "command": Path(self.client.argv[0]).name,
            "workspace": self.workspace,
            "idleSeconds": round(max(0.0, now - self.last_used), 1),
            "requests": self.request_count,
            "openDocuments": len(self.synced),
        }


class LspManager:
    """语言服务器池。线程安全：HTTP 线程可能并发问同一个实例。"""

    def __init__(
        self,
        *,
        idle_seconds: int = DEFAULT_IDLE_SECONDS,
        resolver: Callable[..., servers.ServerInfo] = servers.resolve,
        clock: Callable[[], float] = time.monotonic,
        request_timeout: float = _REQUEST_TIMEOUT,
    ) -> None:
        self._idle_seconds = max(0, int(idle_seconds))
        self._resolver = resolver
        self._clock = clock
        self._request_timeout = float(request_timeout)
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._broken: dict[str, str] = {}  # language -> 原因（重启一次仍失败）
        self._closed = False
        atexit.register(self.shutdown)

    # ------------------------------------------------------------------ 状态
    def status(self, config: Any) -> dict[str, Any]:
        """`/api/lsp/status` 的载荷：模式 + 全量探测清单 + 当前活实例。"""
        mode = str(getattr(config, "lsp_mode", "auto") or "auto")
        listing = [info.to_api() for info in servers.detect_all()]
        available = [item for item in listing if item["available"]]
        with self._lock:
            now = self._clock()
            running = [entry.to_api(now) for entry in self._entries.values()]
            broken = dict(self._broken)
        reason = ""
        if mode == "off":
            reason = "LSP 已被配置关闭（lsp_mode=off）"
        elif not available:
            reason = "本机没有安装任何受支持的语言服务器"
        elif broken:
            reason = "以下语言服务器启动/运行失败：" + "；".join(
                f"{lang}（{text}）" for lang, text in sorted(broken.items())
            )
        return {
            "available": bool(mode != "off" and available and not broken),
            "mode": mode,
            "idleSeconds": self._idle_seconds,
            "reason": reason,
            "servers": listing,
            "running": running,
        }

    def available(self, config: Any) -> bool:
        """能力探测（廉价，只查 PATH）：决定诊断工具要不要进工具清单。"""
        if str(getattr(config, "lsp_mode", "auto") or "auto") == "off":
            return False
        with self._lock:
            if self._broken:
                return False
        return servers.any_available()

    # ------------------------------------------------------------------ 三个查询
    def diagnostics(self, config: Any, abs_path: Path, rel: str) -> dict[str, Any]:
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._diagnostics(client, uri),
        )

    def definition(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._definition(client, uri, position, abs_path),
        )

    def rename(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        new_name: str,
    ) -> dict[str, Any]:
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._rename(client, uri, position, new_name),
        )

    # ------------------------------------------------------------------ 代码智能（M19）
    def references(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        include_declaration: bool = False,
    ) -> dict[str, Any]:
        """跨文件引用。返回按文件聚合的计数与逐条位置（工作区相对化）。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        base = Path(self._workspace_key(config, abs_path))
        limit = self._limit(config, "lsp_references_max", 500, 1, 5000)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._references(
                client, uri, position, base, include_declaration, limit
            ),
        )

    def symbols(self, config: Any, abs_path: Path, rel: str) -> dict[str, Any]:
        """文件大纲。层级（DocumentSymbol）与扁平（SymbolInformation）都拍平。"""
        base = Path(self._workspace_key(config, abs_path))
        limit = self._limit(config, "lsp_symbols_max", 500, 1, 5000)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._symbols(
                client, uri, abs_path, base, limit
            ),
        )

    def implementation(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        """跳转到实现（M25）。只读；服务器未声明能力时不发请求。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        base = Path(self._workspace_key(config, abs_path))
        limit = self._limit(config, "lsp_references_max", 500, 1, 5000)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._jump(
                client,
                uri,
                position,
                base,
                limit,
                "textDocument/implementation",
                "implementationProvider",
            ),
        )

    def type_definition(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        """跳转到类型定义（M25）。只读；服务器未声明能力时不发请求。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        base = Path(self._workspace_key(config, abs_path))
        limit = self._limit(config, "lsp_references_max", 500, 1, 5000)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._jump(
                client,
                uri,
                position,
                base,
                limit,
                "textDocument/typeDefinition",
                "typeDefinitionProvider",
            ),
        )

    # ------------------------------------------------------------------ 阅读辅助（M26）
    def hover(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        """悬停文档（M26）。只读；服务器未声明 `hoverProvider` 时不发请求。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._hover(client, uri, position),
        )

    def signature_help(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        """参数提示（M26）。只读；未声明 `signatureHelpProvider` 时不发请求。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._signature_help(client, uri, position),
        )

    def document_highlights(
        self, config: Any, abs_path: Path, rel: str, line: int, char: int
    ) -> dict[str, Any]:
        """同文件同名标记（M26）。只读；未声明 `documentHighlightProvider` 时不发请求。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        limit = self._limit(config, "lsp_references_max", 500, 1, 5000)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._highlights(
                client, uri, position, limit
            ),
        )

    # ------------------------------------------------------------------ 符号补全（M28）
    def completion(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        trigger: str = "",
        include_edits: bool = False,
    ) -> dict[str, Any]:
        """符号补全（M28）。只读；未声明 `completionProvider` 时不发请求。

        ``include_edits`` 只在 M35-E1 补全增强开启时由宿主传入：把
        `additionalTextEdits`（如自动 import）原样归一化带给界面做显式预览。
        关闭时返回结构与改造前完全一致。
        """
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._completion(
                client, uri, position, trigger, include_edits=include_edits
            ),
        )

    def workspace_symbols(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        query: str,
        *,
        max_results: int | None = None,
    ) -> dict[str, Any]:
        """全仓符号搜索（M25）。以活动文件选服务器，能力缺失时回 `unsupported`。"""
        base = Path(self._workspace_key(config, abs_path))
        limit = self._limit(config, "lsp_symbols_max", 500, 1, 5000)
        if max_results is not None:
            limit = max(1, min(int(max_results), 5000))
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._workspace_symbols(
                client, base, query, limit
            ),
        )

    def call_hierarchy(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        *,
        direction: str = "in",
        depth: int | None = None,
    ) -> dict[str, Any]:
        """调用关系 BFS。`direction=in` 找调用者，`out` 找被调用者。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        base = Path(self._workspace_key(config, abs_path))
        max_depth = self._limit(config, "lsp_call_depth", 3, 1, 5)
        if depth is not None:
            max_depth = max(1, min(5, int(depth)))
        limit = self._limit(config, "lsp_references_max", 500, 1, 5000)
        normalized = "out" if str(direction).lower() in ("out", "outgoing", "callee") else "in"
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._calls(
                client, uri, position, normalized, max_depth, limit, base
            ),
        )

    def impact(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        *,
        depth: int | None = None,
    ) -> dict[str, Any]:
        """影响分析：引用 + 调用者按文件聚合。只读，不改任何文件。"""
        refs = self.references(config, abs_path, rel, line, char, False)
        if not refs.get("available"):
            return refs
        calls = self.call_hierarchy(
            config, abs_path, rel, line, char, direction="in", depth=depth
        )
        files: dict[str, dict[str, Any]] = {}
        outside = 0
        for loc in refs.get("locations") or []:
            if loc.get("outside"):
                outside += 1
                continue
            path = str(loc.get("path") or "")
            row = files.setdefault(path, {"path": path, "references": 0, "callers": 0})
            row["references"] += 1
        callers = 0
        for node in (calls.get("nodes") if calls.get("available") else []) or []:
            if node.get("root") or node.get("outside"):
                continue
            path = str(node.get("path") or "")
            row = files.setdefault(path, {"path": path, "references": 0, "callers": 0})
            row["callers"] += 1
            callers += 1
        ordered = sorted(
            files.values(),
            key=lambda row: (-(int(row["references"]) + int(row["callers"])), row["path"]),
        )
        return {
            "available": True,
            "language": refs.get("language") or "",
            "server": refs.get("server") or "",
            "files": ordered,
            "totals": {
                "files": len(ordered),
                "references": sum(int(row["references"]) for row in ordered),
                "callers": callers,
                "outside": outside,
            },
            "truncated": bool(refs.get("truncated") or calls.get("truncated")),
            "reason": calls.get("reason") or "",
        }

    def code_actions(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        line: int,
        char: int,
        *,
        with_edit: bool = False,
    ) -> dict[str, Any]:
        """代码操作列表。`with_edit=True` 仅供预览内部使用，正文不出本层。"""
        position = {"line": max(0, int(line)), "character": max(0, int(char))}
        limit = self._limit(config, "lsp_actions_max", 50, 1, 200)
        return self._query(
            config,
            abs_path,
            rel,
            lambda client, uri, lang: self._code_actions(
                client, uri, position, with_edit, limit
            ),
        )

    # ------------------------------------------------------------------ 内部
    def _unavailable(self, reason: str, **extra: Any) -> dict[str, Any]:
        return {"available": False, "reason": reason, **extra}

    def _query(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        action: Callable[[LspClient, str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        # 语言服务器查询包含首次 spawn 与文档同步，耗时波动很大，值得单列。
        with TIMING.measure("lsp"):
            return self._query_inner(config, abs_path, rel, action)

    def _query_inner(
        self,
        config: Any,
        abs_path: Path,
        rel: str,
        action: Callable[[LspClient, str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        """起/取一个实例、同步文档、执行动作；崩溃自动重启一次。"""
        mode = str(getattr(config, "lsp_mode", "auto") or "auto")
        if mode == "off":
            return self._unavailable("LSP 已被配置关闭（lsp_mode=off）")

        info = self._resolver(abs_path)
        if not info.available:
            return self._unavailable(info.reason, language=info.language)
        with self._lock:
            if self._broken.get(info.language):
                return self._unavailable(
                    f"语言服务器 {info.language} 已标记不可用：{self._broken[info.language]}",
                    language=info.language,
                )

        workspace = str(Path(abs_path).resolve().parent)
        key = (self._workspace_key(config, abs_path), info.language)
        for attempt in (0, 1):
            try:
                client = self._acquire(config, key, info)
                uri = Path(abs_path).resolve().as_uri()
                self._sync(client, uri, info.language, _read_text(abs_path))
                payload = action(client, uri, info.language)
            except LspError as exc:
                self._forget(key, reason=str(exc))
                if attempt == 0 and info.available:
                    # 崩溃后重启一次：多数情况是首次索引把进程搞挂了
                    with self._lock:
                        self._broken.pop(info.language, None)
                    continue
                self._mark_broken(info.language, str(exc))
                return self._unavailable(f"语言服务器调用失败：{exc}", language=info.language)
            except OSError as exc:
                return self._unavailable(f"读取文件失败：{exc}", language=info.language)
            else:
                return {
                    "available": True,
                    "language": info.language,
                    "server": info.command,
                    **payload,
                }
        return self._unavailable("语言服务器不可用", language=info.language)

    def _diagnostics(self, client: LspClient, uri: str) -> dict[str, Any]:
        raw = client.wait_diagnostics(uri, timeout=_DIAGNOSTICS_TIMEOUT)
        items: list[dict[str, Any]] = []
        counts = {"error": 0, "warning": 0, "info": 0, "hint": 0}
        for item in raw:
            if not isinstance(item, dict):
                continue
            severity = _SEVERITY.get(int(item.get("severity") or 0), "info")
            counts[severity] = counts.get(severity, 0) + 1
            start = (item.get("range") or {}).get("start") or {}
            end = (item.get("range") or {}).get("end") or {}
            code = item.get("code")
            items.append(
                {
                    "line": int(start.get("line") or 0),
                    "char": int(start.get("character") or 0),
                    "endLine": int(end.get("line") or 0),
                    "endChar": int(end.get("character") or 0),
                    "severity": severity,
                    "message": str(item.get("message") or ""),
                    "source": str(item.get("source") or ""),
                    "code": str(code) if code not in (None, "") else "",
                }
            )
        items.sort(key=lambda d: (d["line"], d["char"], d["severity"]))
        return {"diagnostics": items, "counts": counts}

    def _definition(
        self, client: LspClient, uri: str, position: dict[str, int], abs_path: Path
    ) -> dict[str, Any]:
        result = client.request(
            "textDocument/definition",
            {"textDocument": {"uri": uri}, "position": position},
            timeout=self._request_timeout,
        )
        locations, _ = self._locations(result, abs_path.resolve().parent)
        return {"locations": locations}

    def _rename(
        self, client: LspClient, uri: str, position: dict[str, int], new_name: str
    ) -> dict[str, Any]:
        result = client.request(
            "textDocument/rename",
            {
                "textDocument": {"uri": uri},
                "position": position,
                "newName": new_name,
            },
            timeout=self._request_timeout,
        )
        files = _workspace_edit_files(result)
        return {"edits": files, "nameChars": len(new_name)}

    def _references(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        base: Path,
        include_declaration: bool,
        limit: int,
    ) -> dict[str, Any]:
        raw = client.references(uri, position, include_declaration)
        locations, total = self._locations(raw, base, dedupe=True)
        counts: dict[str, int] = {}
        for item in locations:
            if item["outside"]:
                continue
            path = str(item["path"])
            counts[path] = counts.get(path, 0) + 1
        # 按条数降序、路径升序：界面第一眼看到的是「被引用最多的文件」
        files = [
            {"path": path, "count": count}
            for path, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        return {
            "locations": locations[:limit],
            "files": files,
            "total": total,
            "truncated": total > limit,
        }

    def _symbols(
        self,
        client: LspClient,
        uri: str,
        abs_path: Path,
        base: Path,
        limit: int,
    ) -> dict[str, Any]:
        raw = client.document_symbols(uri)
        symbols: list[dict[str, Any]] = []
        self._flatten_symbols(_as_list(raw), abs_path, base, "", 0, symbols)
        return {
            "symbols": symbols[:limit],
            "total": len(symbols),
            "truncated": len(symbols) > limit,
        }

    @staticmethod
    def _flatten_symbols(
        items: list[Any],
        abs_path: Path,
        base: Path,
        container: str,
        depth: int,
        out: list[dict[str, Any]],
    ) -> None:
        """把两种符号形态统一成「逐条、带层级」的平面列表。

        - `DocumentSymbol`：没有 uri，位置取 `selectionRange`，`children` 递归；
        - `SymbolInformation`：自带 `location` 与 `containerName`，没有 children。
        """
        for item in items:
            if not isinstance(item, dict):
                continue
            name = _short_text(item.get("name"))
            kind = _safe_int(item.get("kind"))
            if "location" in item:
                target = _location_of(item.get("location"))
                if target is None:
                    continue
                path, start, end = target
                row_container = _short_text(item.get("containerName") or container)
            else:
                rng = item.get("selectionRange") or item.get("range") or {}
                start = rng.get("start") or {}
                end = rng.get("end") or {}
                path = abs_path
                row_container = container
            out.append(
                {
                    "name": name,
                    "detail": _short_text(item.get("detail")),
                    "kind": kind,
                    "kindLabel": _SYMBOL_KINDS.get(kind, "符号"),
                    "container": row_container,
                    "depth": depth,
                    **_location_api(path, start, end, base),
                }
            )
            children = item.get("children")
            if isinstance(children, list) and children:
                LspManager._flatten_symbols(
                    children, abs_path, base, name or container, depth + 1, out
                )

    def _jump(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        base: Path,
        limit: int,
        method: str,
        capability: str,
    ) -> dict[str, Any]:
        """实现 / 类型定义的公共查询：能力未声明就不发请求。"""
        if not client.supports(capability):
            return {
                "locations": [],
                "total": 0,
                "truncated": False,
                "unsupported": True,
                "reason": f"语言服务器未声明 {capability}",
            }
        raw = client.request(
            method,
            {"textDocument": {"uri": uri}, "position": position},
            timeout=self._request_timeout,
        )
        locations, total = self._locations(raw, base, dedupe=True)
        return {
            "locations": locations[:limit],
            "total": total,
            "truncated": total > limit,
        }

    def _hover(
        self, client: LspClient, uri: str, position: dict[str, int]
    ) -> dict[str, Any]:
        """悬停文档：能力未声明就不发请求（返回不可用而不是空数组冒充成功）。"""
        if not client.supports("hoverProvider"):
            return self._unavailable("语言服务器未声明 hoverProvider")
        raw = client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": position},
            timeout=self._request_timeout,
        )
        contents, total, truncated = _hover_contents(raw)
        return {"contents": contents, "total": total, "truncated": truncated}

    def _signature_help(
        self, client: LspClient, uri: str, position: dict[str, int]
    ) -> dict[str, Any]:
        if not client.supports("signatureHelpProvider"):
            return self._unavailable("语言服务器未声明 signatureHelpProvider")
        raw = client.request(
            "textDocument/signatureHelp",
            {"textDocument": {"uri": uri}, "position": position},
            timeout=self._request_timeout,
        )
        return _signature_result(raw)

    def _highlights(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        limit: int,
    ) -> dict[str, Any]:
        if not client.supports("documentHighlightProvider"):
            return self._unavailable("语言服务器未声明 documentHighlightProvider")
        raw = client.request(
            "textDocument/documentHighlight",
            {"textDocument": {"uri": uri}, "position": position},
            timeout=self._request_timeout,
        )
        ranges, total, truncated = _highlight_ranges(raw, limit)
        return {"ranges": ranges, "total": total, "truncated": truncated}

    def _completion(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        trigger: str,
        include_edits: bool = False,
    ) -> dict[str, Any]:
        """符号补全：能力未声明就不发请求（不拿空数组冒充成功）。"""
        if not client.supports("completionProvider"):
            return self._unavailable("语言服务器未声明 completionProvider")
        trigger_char = str(trigger or "")
        if len(trigger_char) != 1 or trigger_char.isspace():
            context: dict[str, Any] = {"triggerKind": 1}
        else:
            context = {"triggerKind": 2, "triggerCharacter": trigger_char}
        raw = client.request(
            "textDocument/completion",
            {
                "textDocument": {"uri": uri},
                "position": position,
                "context": context,
            },
            timeout=self._request_timeout,
        )
        return _completion_result(raw, include_edits=include_edits)

    def _workspace_symbols(
        self, client: LspClient, base: Path, query: str, limit: int
    ) -> dict[str, Any]:
        if not client.supports("workspaceSymbolProvider"):
            return {
                "symbols": [],
                "total": 0,
                "truncated": False,
                "unsupported": True,
                "reason": "语言服务器未声明 workspaceSymbolProvider",
            }
        raw = client.request(
            "workspace/symbol", {"query": query}, timeout=self._request_timeout
        )
        symbols: list[dict[str, Any]] = []
        for item in _as_list(raw):
            if not isinstance(item, dict):
                continue
            target = _location_of(item.get("location"))
            if target is None:
                continue
            path, start, end = target
            kind = _safe_int(item.get("kind"))
            symbols.append(
                {
                    "name": _short_text(item.get("name")),
                    "kind": kind,
                    "kindLabel": _SYMBOL_KINDS.get(kind, "符号"),
                    "container": _short_text(item.get("containerName")),
                    **_location_api(path, start, end, base),
                }
            )
        # 服务器返回顺序不稳定；按名字排序让同一查询的界面结果可复现。
        symbols.sort(key=lambda row: (row["name"], row["path"], row["line"]))
        total = len(symbols)
        return {
            "symbols": symbols[:limit],
            "total": total,
            "truncated": total > limit,
        }

    def _locations(
        self, result: Any, base: Path, *, dedupe: bool = False
    ) -> tuple[list[dict[str, Any]], int]:
        """把 `Location` / `Location[]` / `LocationLink[]` 归一成位置列表。

        `dedupe=False` 保持服务器返回顺序（`textDocument/definition` 的既有行为）；
        `dedupe=True` 按位置去重并排序（引用 / 实现 / 类型定义）。
        """
        locations: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for item in _as_list(result):
            target = _location_of(item)
            if target is None:
                continue
            path, start, end = target
            api = _location_api(path, start, end, base)
            if dedupe:
                key = (
                    api["path"],
                    api["line"],
                    api["char"],
                    api["endLine"],
                    api["endChar"],
                )
                if key in seen:  # 部分服务器会重复回同一条
                    continue
                seen.add(key)
            locations.append(api)
        if dedupe:
            locations.sort(key=lambda row: (row["path"], row["line"], row["char"]))
        return locations, len(locations)

    def _calls(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        direction: str,
        max_depth: int,
        limit: int,
        base: Path,
    ) -> dict[str, Any]:
        prepared = [
            item
            for item in _as_list(client.prepare_call_hierarchy(uri, position))
            if isinstance(item, dict)
        ]
        if not prepared:
            return {
                "root": None,
                "nodes": [],
                "edges": [],
                "truncated": False,
                "reason": "当前位置没有可分析的调用符号",
            }
        root_item = prepared[0]
        root_id = _call_id(root_item)
        nodes: dict[str, dict[str, Any]] = {
            root_id: _call_node(root_item, base, root=True)
        }
        edges: list[dict[str, str]] = []
        visited: set[str] = set()
        queue: list[tuple[dict[str, Any], str, int]] = [(root_item, root_id, 0)]
        reason = ""
        truncated = False
        while queue:
            item, node_id, depth = queue.pop(0)
            if depth >= max_depth or node_id in visited:
                continue
            visited.add(node_id)
            try:
                if direction == "in":
                    raw = client.incoming_calls(item)
                else:
                    raw = client.outgoing_calls(item)
            except LspError as exc:
                # 调用关系是增强信息：单次子请求失败只降级这一块，不拖垮整次查询
                reason = f"调用关系不可用：{exc}"
                break
            for entry in _as_list(raw):
                if not isinstance(entry, dict):
                    continue
                peer = entry.get("from") if direction == "in" else entry.get("to")
                if not isinstance(peer, dict):
                    continue
                peer_id = _call_id(peer)
                if peer_id not in nodes:
                    if len(nodes) >= limit:
                        truncated = True
                        continue
                    nodes[peer_id] = _call_node(peer, base)
                edge = (
                    {"from": peer_id, "to": node_id}
                    if direction == "in"
                    else {"from": node_id, "to": peer_id}
                )
                if edge not in edges:
                    edges.append(edge)
                    if depth + 1 < max_depth:
                        queue.append((peer, peer_id, depth + 1))
        return {
            "root": root_id,
            "nodes": list(nodes.values()),
            "edges": edges,
            "truncated": truncated,
            "reason": reason,
        }

    def _code_actions(
        self,
        client: LspClient,
        uri: str,
        position: dict[str, int],
        with_edit: bool,
        limit: int,
    ) -> dict[str, Any]:
        zero_width = {"start": position, "end": position}
        raw = client.code_actions(
            uri, zero_width, {"diagnostics": [], "triggerKind": 1}
        )
        actions: list[dict[str, Any]] = []
        for index, item in enumerate(_as_list(raw)):
            if not isinstance(item, dict):
                continue
            title = _short_text(item.get("title"), 300)
            kind = str(item.get("kind") or "")
            has_edit = isinstance(item.get("edit"), dict)
            has_command = isinstance(item.get("command"), dict)
            disabled = item.get("disabled")
            reason = ""
            if isinstance(disabled, dict):
                reason = _short_text(disabled.get("reason")) or "该操作当前不可用"
            elif not has_edit:
                reason = (
                    "该操作需要执行服务端命令，已按安全策略禁用"
                    if has_command
                    else "该操作没有可应用的文本编辑"
                )
            elif has_command:
                reason = "已忽略服务端命令，仅应用文本编辑"
            action = {
                "id": _action_id(title, kind, index),
                "title": title,
                "kind": kind,
                "kindLabel": _action_kind_label(kind),
                "hasEdit": has_edit,
                "isPreferred": bool(item.get("isPreferred")),
                "disabled": isinstance(disabled, dict),
                "reason": reason,
            }
            if with_edit and has_edit:
                # 原始 edit 只在预览内部流转，列表端点会把它剥掉
                action["edit"] = item.get("edit")
                action["commandIgnored"] = has_command
            actions.append(action)
        return {
            "actions": actions[:limit],
            "total": len(actions),
            "truncated": len(actions) > limit,
        }

    @staticmethod
    def _limit(config: Any, name: str, default: int, low: int, high: int) -> int:
        """配置已夹紧，这里再兜一层 —— 测试常直接 `replace()` 注入。"""
        try:
            value = int(getattr(config, name, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    # ------------------------------------------------------------------ 进程池
    def _workspace_key(self, config: Any, abs_path: Path) -> str:
        workspace = getattr(config, "workspace", None)
        if workspace:
            return str(Path(workspace).resolve())
        return str(abs_path.resolve().parent)

    def _acquire(self, config: Any, key: tuple[str, str], info: servers.ServerInfo) -> LspClient:
        with self._lock:
            self._reap()
            entry = self._entries.get(key)
            if entry is not None and not entry.client.closed:
                entry.last_used = self._clock()
                entry.request_count += 1
                return entry.client
            if entry is not None:
                # 客户端死了但条目还在：清掉，走重建
                self._entries.pop(key, None)

        idle = int(getattr(config, "lsp_idle_seconds", self._idle_seconds) or self._idle_seconds)
        if idle > 0:
            with self._lock:
                self._idle_seconds = idle

        client = LspClient(info.argv, key[0], name=info.command or info.language,
                           timeout=self._request_timeout)
        client.start(key[0])
        with self._lock:
            previous = self._entries.get(key)
            self._entries[key] = _Entry(
                client=client,
                language=info.language,
                workspace=key[0],
                last_used=self._clock(),
                restarts=(previous.restarts if previous else 0),
                request_count=1,
            )
        return client

    def _sync(self, client: LspClient, uri: str, language: str, text: str) -> None:
        entry = self._entry_for(client)
        with self._lock:
            already = entry.synced.get(uri) if entry is not None else None
        if already == text:
            return
        language_id = servers.LANGUAGE_IDS.get(language, language)
        if already is None:
            client.open_document(uri, language_id, text)
        else:
            client.change_document(uri, text)
        with self._lock:
            if entry is not None:
                entry.synced[uri] = text

    def _entry_for(self, client: LspClient) -> _Entry | None:
        with self._lock:
            for entry in self._entries.values():
                if entry.client is client:
                    return entry
        return None

    def _reap(self) -> None:
        """空闲回收。调用方必须已持有 `self._lock`。"""
        if self._idle_seconds <= 0:
            return
        now = self._clock()
        expired = [
            key for key, entry in self._entries.items()
            if now - entry.last_used >= self._idle_seconds
        ]
        for key in expired:
            entry = self._entries.pop(key)
            entry.client.stop()

    def _forget(self, key: tuple[str, str], *, reason: str = "") -> None:
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry is not None:
            entry.client.stop()

    def _mark_broken(self, language: str, reason: str) -> None:
        with self._lock:
            self._broken[language] = reason[:200]

    def reset_availability(self) -> None:
        """清掉「不可用」标记（用户装好服务器后不必重启进程）。"""
        with self._lock:
            self._broken.clear()

    # ------------------------------------------------------------------ 收尾
    def running(self) -> list[dict[str, Any]]:
        with self._lock:
            now = self._clock()
            return [entry.to_api(now) for entry in self._entries.values()]

    def shutdown(self) -> None:
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            self._closed = True
        for entry in entries:
            entry.client.stop()


# --------------------------------------------------------------------------- 归一化
def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _location_of(item: Any) -> tuple[Path, dict, dict] | None:
    """兼容 `Location` 与 `LocationLink` 两种形态。"""
    if not isinstance(item, dict):
        return None
    if "targetUri" in item:  # LocationLink
        uri = str(item.get("targetUri") or "")
        start = item.get("targetSelectionRange", {}).get("start") or item.get("targetRange", {}).get("start") or {}
        end = item.get("targetSelectionRange", {}).get("end") or item.get("targetRange", {}).get("end") or {}
    else:  # Location
        uri = str(item.get("uri") or "")
        start = (item.get("range") or {}).get("start") or {}
        end = (item.get("range") or {}).get("end") or {}
    path = _uri_to_path(uri)
    if path is None or not path.is_file():
        return None
    return path, start, end


def _workspace_edit_files(edit: Any) -> list[dict[str, Any]]:
    """把 `WorkspaceEdit` 归一成 `[{uri, edits[]}]`。

    两种形态都要认：`changes`（老的、按 uri 分组）与 `documentChanges`
    （新的、带版本与创建/重命名操作）。这里只处理纯文本编辑 ——
    「重命名文件」这类操作对改名功能是意外情况，忽略比误改更安全。
    """
    if not isinstance(edit, dict):
        return []
    grouped: dict[str, list[dict[str, Any]]] = {}

    changes = edit.get("changes")
    if isinstance(changes, dict):
        for uri, edits in changes.items():
            grouped.setdefault(str(uri), []).extend(_normalize_edits(edits))

    for item in _as_list(edit.get("documentChanges")):
        if not isinstance(item, dict):
            continue
        doc = item.get("textDocument") or {}
        uri = str(doc.get("uri") or "")
        if uri:
            grouped.setdefault(uri, []).extend(_normalize_edits(item.get("edits")))

    return [
        {"uri": uri, "edits": edits}
        for uri, edits in grouped.items()
        if edits
    ]


def _location_api(
    path: Path, start: dict[str, Any], end: dict[str, Any], base: Path
) -> dict[str, Any]:
    """把 `(path, start, end)` 归一成对前端友好的位置。

    行号保持 **0 基**（会话层统一 +1），`char` 是 LSP 的 0 基 UTF-16 列。
    以**工作区根**为基准做相对化：跨文件引用若按「当前文件目录」算，
    兄弟目录会被误判成 outside。
    """
    try:
        rel = str(path.resolve().relative_to(base))
    except (ValueError, OSError):
        rel = ""
    return {
        "path": rel.replace("\\", "/"),
        "outside": not rel,
        "line": _safe_int(start.get("line")),
        "char": _safe_int(start.get("character")),
        "endLine": _safe_int(end.get("line")),
        "endChar": _safe_int(end.get("character")),
    }


def _call_id(item: dict[str, Any]) -> str:
    """调用节点 id：位置 + 名称指纹。不把名称直接当键（同名不同位置是常态）。"""
    rng = item.get("selectionRange") or item.get("range") or {}
    start = rng.get("start") or {}
    raw = "|".join(
        [
            str(item.get("uri") or ""),
            str(_safe_int(start.get("line"))),
            str(_safe_int(start.get("character"))),
            str(item.get("name") or ""),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _call_node(
    item: dict[str, Any], base: Path, *, root: bool = False
) -> dict[str, Any]:
    uri = str(item.get("uri") or "")
    path = _uri_to_path(uri)
    rng = item.get("selectionRange") or item.get("range") or {}
    start = rng.get("start") or {}
    end = rng.get("end") or {}
    if path is None:
        api = {
            "path": "",
            "outside": True,
            "line": _safe_int(start.get("line")),
            "char": _safe_int(start.get("character")),
            "endLine": _safe_int(end.get("line")),
            "endChar": _safe_int(end.get("character")),
        }
    else:
        api = _location_api(path, start, end, base)
    kind = _safe_int(item.get("kind"))
    return {
        "id": _call_id(item),
        "name": _short_text(item.get("name")),
        "detail": _short_text(item.get("detail")),
        "kind": kind,
        "kindLabel": _SYMBOL_KINDS.get(kind, "符号"),
        "root": bool(root),
        **api,
    }


def _action_id(title: str, kind: str, index: int) -> str:
    """代码操作 id：标题 + 种类 + 序号。标题本身来自外部，只用作指纹输入。"""
    raw = f"{title}|{kind}|{index}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _action_kind_label(kind: str) -> str:
    if not kind:
        return "代码操作"
    if kind in _ACTION_KIND_LABELS:
        return _ACTION_KIND_LABELS[kind]
    for key in sorted(_ACTION_KIND_LABELS, key=len, reverse=True):
        if kind.startswith(key + "."):
            return _ACTION_KIND_LABELS[key]
    return "代码操作"


_HIGHLIGHT_KINDS = {1: "read", 2: "write", 3: "text"}


def _hover_part(value: Any) -> tuple[str, str]:
    """把 LSP 的 `MarkupContent` / `MarkedString` / 纯字符串归一成 (kind, text)。"""
    if isinstance(value, str):
        # LSP 规定 `MarkedString` 的纯字符串按 markdown 解释。
        return "markdown", value
    if isinstance(value, dict):
        text = value.get("value")
        if text is None:
            text = value.get("text")
        kind = str(value.get("kind") or "")
        if kind in ("markdown", "plaintext"):
            return kind, str(text or "")
        if value.get("language"):
            return "code", str(text or "")
        return "plaintext", str(text or "")
    return "plaintext", str(value or "")


def _hover_contents(raw: Any) -> tuple[list[dict[str, str]], int, bool]:
    """悬停正文归一化。标题段总数如实计数，正文按浮层上限截断。"""
    if not isinstance(raw, dict):
        return [], 0, False
    contents = raw.get("contents")
    if contents is None:
        return [], 0, False
    items = list(contents) if isinstance(contents, (list, tuple)) else [contents]
    parts: list[dict[str, str]] = []
    used = 0
    truncated = False
    for index, item in enumerate(items):
        kind, text = _hover_part(item)
        if not text:
            continue
        if index >= _HOVER_PARTS or used >= _HOVER_TOTAL_CHARS:
            truncated = True
            break
        cap = min(_HOVER_PART_CHARS, _HOVER_TOTAL_CHARS - used)
        if len(text) > cap:
            text = text[:cap]
            truncated = True
        used += len(text)
        parts.append({"kind": kind, "text": text})
    return parts, len(items), truncated


def _markup_text(value: Any) -> str:
    """`documentation` 可能是字符串或 `MarkupContent`，统一取正文。"""
    if isinstance(value, dict):
        return str(value.get("value") or "")
    return str(value or "")


def _clamp_index(value: Any, high: int) -> int:
    """越界索引钳到合法区间；空列表恒为 0。"""
    index = _safe_int(value)
    if index < 0:
        return 0
    return min(index, high) if high > 0 else 0


def _signature_result(raw: Any) -> dict[str, Any]:
    """参数提示归一化：标签可能是字符串，也可能是签名里的 `[start, end]` 区间。"""
    empty = {
        "signatures": [],
        "activeSignature": 0,
        "activeParameter": 0,
        "total": 0,
        "truncated": False,
    }
    if not isinstance(raw, dict):
        return empty
    material = raw.get("signatures")
    items = list(material) if isinstance(material, (list, tuple)) else []
    signatures: list[dict[str, Any]] = []
    truncated = len(items) > _SIGNATURE_LIMIT
    for item in items[:_SIGNATURE_LIMIT]:
        if not isinstance(item, dict):
            continue
        raw_label = item.get("label")
        label = _short_text(raw_label, _SIGNATURE_LABEL_CHARS)
        if len(str(raw_label or "")) > _SIGNATURE_LABEL_CHARS:
            truncated = True
        parameters: list[dict[str, str]] = []
        raw_parameters = item.get("parameters")
        if isinstance(raw_parameters, (list, tuple)):
            if len(raw_parameters) > _SIGNATURE_PARAMS:
                truncated = True
            for parameter in raw_parameters[:_SIGNATURE_PARAMS]:
                if not isinstance(parameter, dict):
                    continue
                raw_param_label = parameter.get("label")
                if (
                    isinstance(raw_param_label, (list, tuple))
                    and len(raw_param_label) == 2
                ):
                    start = max(0, _safe_int(raw_param_label[0]))
                    end = max(start, _safe_int(raw_param_label[1]))
                    param_label = label[start:end]
                else:
                    param_label = _short_text(raw_param_label, _SIGNATURE_LABEL_CHARS)
                documentation = _markup_text(parameter.get("documentation"))
                if len(documentation) > _SIGNATURE_DOC_CHARS:
                    documentation = documentation[:_SIGNATURE_DOC_CHARS]
                    truncated = True
                parameters.append(
                    {"label": param_label, "documentation": documentation}
                )
        documentation = _markup_text(item.get("documentation"))
        if len(documentation) > _SIGNATURE_DOC_CHARS:
            documentation = documentation[:_SIGNATURE_DOC_CHARS]
            truncated = True
        signatures.append(
            {
                "label": label,
                "documentation": documentation,
                "parameters": parameters,
            }
        )
    active_signature = _clamp_index(raw.get("activeSignature"), len(signatures) - 1)
    active_parameter = 0
    if signatures:
        active_parameter = _clamp_index(
            raw.get("activeParameter"),
            len(signatures[active_signature]["parameters"]) - 1,
        )
    return {
        "signatures": signatures,
        "activeSignature": active_signature,
        "activeParameter": active_parameter,
        "total": len(items),
        "truncated": truncated,
    }


def _highlight_ranges(raw: Any, limit: int) -> tuple[list[dict[str, Any]], int, bool]:
    """同名标记归一化。坐标保持 0 基，行号 +1 在宿主门面统一做。"""
    items = raw if isinstance(raw, (list, tuple)) else []
    ranges: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rng = item.get("range") or {}
        start = rng.get("start") or {}
        end = rng.get("end") or {}
        ranges.append(
            {
                "line": _safe_int(start.get("line")),
                "char": _safe_int(start.get("character")),
                "endLine": _safe_int(end.get("line")),
                "endChar": _safe_int(end.get("character")),
                "kind": _HIGHLIGHT_KINDS.get(_safe_int(item.get("kind")), "text"),
            }
        )
    ranges.sort(
        key=lambda item: (item["line"], item["char"], item["endLine"], item["endChar"])
    )
    total = len(ranges)
    return ranges[:limit], total, total > limit


def _short_text(value: Any, limit: int = 200) -> str:
    """外部文本一律截断后再进内存/界面，避免一条超长标题拖死渲染。"""
    return str(value or "")[:limit]


# ---- 符号补全（M28） -------------------------------------------------------
# snippet 只做「摘要化」：保留占位符里的示例文本，去掉 `$n` / `${n}` 语法。
_SNIPPET_BODY = re.compile(r"\$\{\d+:([^}]*)\}")
_SNIPPET_CHOICE = re.compile(r"\$\{\d+\|([^}]*)\|[^}]*\}")
_SNIPPET_INDEX = re.compile(r"\$\{\d+\}")
_SNIPPET_SHORT = re.compile(r"\$\d+")
_SNIPPET_REST = re.compile(r"\$\{[^}]*\}")


def _snippet_to_plain(text: str) -> str:
    """把 LSP snippet 转成纯文本；不做 tab stop、不展开嵌套占位符。"""
    value = str(text or "")
    value = _SNIPPET_BODY.sub(lambda match: match.group(1), value)
    value = _SNIPPET_CHOICE.sub(lambda match: match.group(1).split(",")[0], value)
    value = _SNIPPET_INDEX.sub("", value)
    value = _SNIPPET_SHORT.sub("", value)
    value = _SNIPPET_REST.sub("", value)
    return value.replace("\\$", "$").replace("\\}", "}").replace("\\\\", "\\")


def _completion_range(value: Any) -> dict[str, int] | None:
    """把 `Range` 归一成 `{line, char, endLine, endChar}`（0 基，宿主再加 1）。"""
    if not isinstance(value, dict):
        return None
    start = value.get("start")
    end = value.get("end")
    if not isinstance(start, dict) or not isinstance(end, dict):
        return None
    return {
        "line": _safe_int(start.get("line")),
        "char": _safe_int(start.get("character")),
        "endLine": _safe_int(end.get("line")),
        "endChar": _safe_int(end.get("character")),
    }


def _completion_doc(value: Any) -> str:
    """`documentation` 可能是字符串、`MarkupContent` 或字符串数组。"""
    if isinstance(value, (list, tuple)):
        return "\n".join(
            part for part in (_markup_text(item) for item in value) if part
        )
    return _markup_text(value)


def _completion_item(
    raw: Any,
    defaults: dict[str, Any] | None = None,
    *,
    include_edits: bool = False,
) -> dict[str, Any] | None:
    """单条候选归一化；缺 label 的整项跳过（不拿空行占位）。"""
    if not isinstance(raw, dict):
        return None
    defaults = defaults or {}
    label = _short_text(raw.get("label"), _COMPLETION_LABEL_CHARS)
    if not label.strip():
        return None

    raw_format = raw.get("insertTextFormat")
    if raw_format is None:
        raw_format = defaults.get("insertTextFormat")
    snippet = _safe_int(raw_format or 1) == 2

    insert_text = ""
    rng: dict[str, int] | None = None
    edit = raw.get("textEdit")
    if isinstance(edit, dict):
        insert_text = str(edit.get("newText") or "")
        # `InsertReplaceEdit` 优先取 insert 区间；普通 `TextEdit` 取 range。
        target = edit.get("insert")
        if not isinstance(target, dict):
            target = edit.get("range")
        rng = _completion_range(target)
    if not insert_text:
        insert_text = str(raw.get("insertText") or "")
    if not insert_text:
        insert_text = label
    if rng is None:
        rng = _completion_range(defaults.get("editRange"))
    if snippet:
        insert_text = _snippet_to_plain(insert_text)

    tags = raw.get("tags")
    deprecated = bool(raw.get("deprecated")) or (
        isinstance(tags, (list, tuple)) and 1 in tags
    )
    kind = _safe_int(raw.get("kind"))
    if kind < 1 or kind > 25:
        kind = 0

    item: dict[str, Any] = {
        "label": label,
        "kind": kind,
        "detail": _short_text(raw.get("detail"), _COMPLETION_DETAIL_CHARS),
        "documentation": _short_text(
            _completion_doc(raw.get("documentation")), _COMPLETION_DOC_CHARS
        ),
        "insertText": insert_text,
        "sortText": _short_text(
            raw.get("sortText") or label, _COMPLETION_META_CHARS
        ),
        "filterText": _short_text(
            raw.get("filterText") or label, _COMPLETION_META_CHARS
        ),
        "deprecated": deprecated,
        "snippet": snippet,
    }
    if rng is not None:
        item["range"] = rng
    if include_edits:
        extra = _completion_text_edits(raw.get("additionalTextEdits"))
        if extra:
            item["additionalEdits"] = extra
    return item


def _completion_text_edits(edits: Any) -> list[dict[str, Any]]:
    """归一化补全候选的 `additionalTextEdits`（M35-E1）。

    `CompletionItem.additionalTextEdits` 按 LSP 规范**只作用于当前文档**，
    因此这里不处理跨文件；坐标保持 0 基，由宿主转成界面用的 1 基。
    """
    out: list[dict[str, Any]] = []
    for entry in _as_list(edits):
        if not isinstance(entry, dict):
            continue
        rng = _completion_range(entry.get("range"))
        if rng is None:
            continue
        out.append({**rng, "newText": str(entry.get("newText") or "")})
    return out


def _completion_result(
    raw: Any, limit: int = _COMPLETION_LIMIT, *, include_edits: bool = False
) -> dict[str, Any]:
    """补全结果归一化：兼容数组与 `CompletionList`，去重后再截断。"""
    if isinstance(raw, dict):
        defaults = raw.get("itemDefaults")
        defaults = defaults if isinstance(defaults, dict) else {}
        is_incomplete = bool(raw.get("isIncomplete"))
        material = _as_list(raw.get("items"))
    else:
        defaults = {}
        is_incomplete = False
        material = _as_list(raw)

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for entry in material:
        item = _completion_item(entry, defaults, include_edits=include_edits)
        if item is None:
            continue
        key = (item["label"], item["kind"], item["insertText"])
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    total = len(items)
    return {
        "items": items[:limit],
        "total": total,
        "truncated": total > limit,
        "isIncomplete": is_incomplete,
    }


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_edits(edits: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in _as_list(edits):
        if not isinstance(item, dict):
            continue
        rng = item.get("range") or {}
        start = rng.get("start") or {}
        end = rng.get("end") or {}
        out.append(
            {
                "startLine": int(start.get("line") or 0),
                "startChar": int(start.get("character") or 0),
                "endLine": int(end.get("line") or 0),
                "endChar": int(end.get("character") or 0),
                "newText": str(item.get("newText") or ""),
            }
        )
    # 从后往前应用才不会互相挪位；这里先排好序，落盘侧就不用再想这件事
    out.sort(key=lambda e: (e["startLine"], e["startChar"]), reverse=True)
    return out


# --------------------------------------------------------------------------- 单例
_DEFAULT: LspManager | None = None
_DEFAULT_LOCK = threading.Lock()


def get_manager() -> LspManager:
    """进程内单例。语言服务器进程是稀缺资源，不该每个端点各起一套。"""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = LspManager()
        return _DEFAULT


def set_manager(manager: LspManager | None) -> None:
    """替换单例（测试用：注入假语言服务器）。`None` = 恢复默认。"""
    global _DEFAULT
    with _DEFAULT_LOCK:
        previous = _DEFAULT
        _DEFAULT = manager
    if previous is not None and previous is not manager:
        previous.shutdown()


__all__ = [
    "DEFAULT_IDLE_SECONDS",
    "LspManager",
    "get_manager",
    "set_manager",
]