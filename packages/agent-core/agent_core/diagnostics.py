"""诊断与自愈底座（M20 / ADR-049）。

三件事，全部**只在本机、只进内存**：

1. `TimingRecorder`：关键链路的耗时环形采样（模型 / 工具 / HTTP / LSP /
   测试循环），输出 count / p50 / p95 / max / last，供诊断面板与导出包；
2. `LogRing`：宿主级日志环（本项目没有磁盘日志），超限只丢最旧；
3. 脱敏工具：诊断包离开进程前必须过这一层 —— 密钥、令牌、口令、URL 的
   userinfo/query、家目录前缀全部抹掉。

纪律：

- **零 I/O**：采样与日志都只在内存，不写文件、不发事件、不进审计正文；
- **可整体关闭**：`VIBE_TIMING=0` / `VIBE_DIAGNOSTICS=0` 时外部行为不变；
- **审计只记计数**：导出了多少段、自检几项过、修了几项，不记内容。
"""

from __future__ import annotations

import os
import platform
import re
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any

# 单个 span 的默认环形窗口；最终值由 config.timing_sample_limit 决定。
_DEFAULT_WINDOW = 200
# 日志环最多保留多少行。2000 行足够覆盖一次排障窗口，内存可控。
_LOG_MAX_LINES = 2000


def percentile(sorted_values: list[int], p: float) -> int:
    """最近秩百分位（nearest-rank）。空样本回 0。

    刻意不用 `statistics.quantiles`：样本少于 2 个时它会直接抛错，而且插值
    口径可能算出「p95 > max」这类让排障者困惑的值。最近秩更好解释。
    """
    if not sorted_values:
        return 0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = int(round((p / 100.0) * (len(sorted_values) - 1)))
    rank = max(0, min(len(sorted_values) - 1, rank))
    return sorted_values[rank]


class _Span:
    """`with TIMING.measure("model"):` 的上下文管理器。"""

    __slots__ = ("_recorder", "_name", "_started")

    def __init__(self, recorder: "TimingRecorder", name: str) -> None:
        self._recorder = recorder
        self._name = name
        self._started = 0.0

    def __enter__(self) -> "_Span":
        self._started = time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> None:
        elapsed = (time.perf_counter() - self._started) * 1000.0
        self._recorder.record(self._name, elapsed)


class TimingRecorder:
    """线程安全的耗时环形采样器。

    每个 span 只保留最近 N 个样本：排障关心「刚才慢不慢」，不是「历史上平均
    多快」。保留全量会让常驻进程的内存随运行时长一直涨。
    """

    def __init__(self, window: int = _DEFAULT_WINDOW, enabled: bool = True) -> None:
        self._window = max(1, int(window))
        self._enabled = bool(enabled)
        self._lock = threading.Lock()
        self._samples: dict[str, deque[int]] = {}
        self._last: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def window(self) -> int:
        return self._window

    def configure(self, *, enabled: bool, window: int | None = None) -> None:
        """按配置重配（会话重建时调用）。窗口变小时立刻裁掉最旧样本。"""
        with self._lock:
            self._enabled = bool(enabled)
            if window is not None and int(window) != self._window:
                self._window = max(1, int(window))
                for name, samples in list(self._samples.items()):
                    self._samples[name] = deque(
                        list(samples)[-self._window :], maxlen=self._window
                    )

    def record(self, name: str, ms: float | int) -> None:
        """记一个耗时样本。关闭时只走一次属性判断，不做任何分配。"""
        if not self._enabled:
            return
        try:
            value = max(0, int(ms))
        except (TypeError, ValueError):
            return
        key = str(name)[:40]
        with self._lock:
            bucket = self._samples.get(key)
            if bucket is None:
                bucket = deque(maxlen=self._window)
                self._samples[key] = bucket
            bucket.append(value)
            self._last[key] = value

    def measure(self, name: str) -> _Span:
        return _Span(self, name)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            for name in sorted(self._samples):
                values = sorted(self._samples[name])
                if not values:
                    continue
                items.append(
                    {
                        "name": name,
                        "count": len(values),
                        "p50": percentile(values, 50),
                        "p95": percentile(values, 95),
                        "max": values[-1],
                        "last": self._last.get(name, 0),
                    }
                )
            return items

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()
            self._last.clear()


class LogRing:
    """宿主级内存日志环（**不落盘**）。

    存在的理由：宿主目前只在 verbose 时往 stderr 打，桌面壳也只留最后 8000
    字符且仅进程退出时可见。排障需要「刚才发生了什么」，所以留一个上限固定
    的内存环，随诊断包导出。
    """

    def __init__(self, max_lines: int = _LOG_MAX_LINES) -> None:
        self._max_lines = max(1, int(max_lines))
        self._lock = threading.Lock()
        self._lines: deque[str] = deque(maxlen=self._max_lines)
        self._dropped = 0

    def add(self, level: str, source: str, text: str) -> None:
        one_line = " ".join(str(text).split())
        stamp = time.strftime("%H:%M:%S", time.localtime())
        entry = f"{stamp} {str(level).upper():<5} [{str(source)[:32]}] {one_line}"
        with self._lock:
            if len(self._lines) == self._max_lines:
                self._dropped += 1
            self._lines.append(entry[:2000])

    def snapshot(self, chars: int = 32_000) -> dict[str, Any]:
        """按字符预算从**最新**往回取，返回时恢复正序。"""
        with self._lock:
            lines = list(self._lines)
            dropped = self._dropped
        if chars <= 0:
            return {"lines": [], "truncated": dropped > 0, "dropped": dropped}
        kept: list[str] = []
        used = 0
        for line in reversed(lines):
            # 出口统一脱敏：日志可能带着接入地址或命令行参数进来，
            # 诊断包会离开进程，不能指望每个写入点都记得擦干净。
            line = scrub_text(line)
            cost = len(line) + 1
            if used + cost > chars:
                break
            kept.append(line)
            used += cost
        kept.reverse()
        return {
            "lines": kept,
            "truncated": dropped > 0 or len(kept) < len(lines),
            "dropped": dropped,
        }

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._dropped = 0


# --------------------------------------------------------------------------- 脱敏
# 可识别的密钥形态：前缀明确的一律整段抹掉。宁可多抹，不可漏。
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"), r"\1 ***"),
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}"), "sk-***"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|password|passwd|secret)\b"
            r"\s*[:=]\s*[\"']?[^\s\"',;}]{4,}"
        ),
        r"\1=***",
    ),
    (re.compile(r"(?i)x-api-key\s*:\s*\S+"), "x-api-key: ***"),
    (re.compile(r"(?i)authorization\s*:\s*\S+"), "authorization: ***"),
    (re.compile(r"(?i)cookie\s*:\s*\S+"), "cookie: ***"),
)


def _home_root() -> str:
    try:
        return str(Path.home())
    except (RuntimeError, OSError):
        return ""


def scrub_text(text: str, *, home: str | None = None) -> str:
    """抹掉密钥类文本与家目录前缀。诊断包离开进程前的最后一道闸。"""
    value = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        value = pattern.sub(repl, value)
    root = home if home is not None else _home_root()
    if root:
        # Windows 反斜杠与 POSIX 斜杠两种写法都要覆盖。
        for variant in {root, root.replace("\\", "/"), root.replace("/", "\\")}:
            if variant:
                value = value.replace(variant, "~")
    return value


def scrub_obj(value: Any, *, home: str | None = None) -> Any:
    """递归脱敏：字符串走 `scrub_text`，容器逐项处理，其它原样返回。"""
    if isinstance(value, str):
        return scrub_text(value, home=home)
    if isinstance(value, dict):
        return {str(k): scrub_obj(v, home=home) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_obj(v, home=home) for v in value]
    return value


def safe_url(url: str) -> str:
    """只保留 `scheme://host[:port]/path`，去掉 userinfo 与 query/fragment。

    接入地址可能写成 `https://user:pass@host/v1?key=...`，这些都不是诊断
    需要的信息。
    """
    raw = str(url or "")
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return "***"
    if not parts.scheme or not parts.netloc:
        return scrub_text(raw)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host if port is None else f"{host}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def safe_path(path: Any) -> str:
    """路径只做家目录替换，不做其它改写（排障需要目录结构）。"""
    return "" if path is None else scrub_text(str(path))


def safe_config(config: Any) -> dict[str, Any]:
    """诊断包里的配置视图：**只列排障需要的开关与上限**。

    白名单而不是黑名单：`api_key`、MCP 配置里的密钥、`base_url` 的 userinfo
    都不会因为将来新增字段而意外泄漏。
    """

    def pick(name: str, default: Any = None) -> Any:
        return getattr(config, name, default)

    return {
        "model": scrub_text(str(pick("model", ""))),
        "baseUrl": safe_url(str(pick("base_url", ""))),
        "allowWrite": bool(pick("allow_write", True)),
        "allowShell": bool(pick("allow_shell", True)),
        "allowNetworkCommands": bool(pick("allow_network_commands", False)),
        "allowSensitiveRead": bool(pick("allow_sensitive_read", False)),
        "stream": bool(pick("stream_enabled", True)),
        "maxIterations": int(pick("max_iterations", 0) or 0),
        "maxContextChars": int(pick("max_context_chars", 0) or 0),
        "contextBudgetTokens": int(pick("context_budget_tokens", 0) or 0),
        "toolOutputLimit": int(pick("tool_output_limit", 0) or 0),
        "auditEnabled": bool(pick("audit_enabled", True)),
        "sessionPersist": bool(pick("session_persist", True)),
        "lspMode": str(pick("lsp_mode", "auto")),
        "mcpEnabled": bool(pick("mcp_enabled", False)),
        "indexWatch": bool(pick("index_watch", False)),
        "terminalEnabled": bool(pick("terminal_enabled", True)),
        "memoryEnabled": bool(pick("memory_enabled", True)),
        "fimEnabled": bool(pick("fim_enabled", True)),
        "remoteEnabled": bool(pick("remote_enabled", False)),
        "previewExternal": bool(pick("preview_external", False)),
        "debugEnabled": bool(pick("debug_enabled", False)),
        "extensionsEnabled": bool(pick("extensions_enabled", False)),
        "diagnosticsEnabled": bool(pick("diagnostics_enabled", True)),
        "timingEnabled": bool(pick("timing_enabled", True)),
        "timingSamples": int(pick("timing_sample_limit", _DEFAULT_WINDOW) or _DEFAULT_WINDOW),
    }


def app_info() -> dict[str, Any]:
    """进程级信息：版本、PID、Python、平台、当前目录（已脱敏）。"""
    try:
        from . import __version__ as version
    except Exception:  # noqa: BLE001 — 版本号缺失不该让诊断整体不可用
        version = ""
    return {
        "version": str(version),
        "pid": os.getpid(),
        "python": platform.python_version(),
        "platform": f"{platform.system()}-{platform.release()}",
        "cwd": safe_path(os.getcwd()),
    }


def configure_timing(config: Any) -> None:
    """按当前配置重配全局采样器（会话重建 / 工作区切换时调用）。"""
    TIMING.configure(
        enabled=bool(getattr(config, "timing_enabled", True)),
        window=int(
            getattr(config, "timing_sample_limit", _DEFAULT_WINDOW) or _DEFAULT_WINDOW
        ),
    )


# 全局单例：宿主线程、Agent 工作线程、LSP 线程共用同一份窗口。
TIMING = TimingRecorder()
LOGS = LogRing()
