"""飞书自定义机器人发送层（M35-F）。

三条纪律：

1. **只发通知与链接**：``build_text`` 只接受 kind / title / link / 四个白名单
   字段；调用方无法把 diff、prompt、代码正文塞进来。
2. **失败不外溢**：``send_text`` 永不抛穿 —— 网络错误、非 2xx、飞书业务码
   非 0 都折成 ``(False, reason)``，通知失败绝不影响审批与任务主流程。
3. **密钥不外泄**：webhook 是用户级密钥；审计只记 digest / host，日志与本模块
   的返回 reason 都不含完整 URL。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

#: 通知类型（接口层只收这四种，别的一律拒绝）。
KINDS = ("task.done", "task.failed", "approval.decided", "test")

#: 允许进入通知正文的字段。刻意很小：只够说清「哪件事、什么状态、在哪」。
FIELD_KEYS = ("status", "taskId", "tool", "workspace")

_KIND_LABELS = {
    "task.done": "任务完成",
    "task.failed": "任务失败",
    "approval.decided": "审批结果",
    "test": "测试通知",
}

#: 本地链接只允许 loopback —— 通知是给「在本机的人」看的，不把内网地址外发。
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

_MAX_WEBHOOK_LEN = 2048
_MAX_RESPONSE_BYTES = 64 * 1024


def validate_webhook(url: str) -> str:
    """校验并返回 webhook 原文；非法抛 ``ValueError``（不带原文，避免泄密）。"""
    text = str(url or "").strip()
    if not text or len(text) > _MAX_WEBHOOK_LEN or any(ch.isspace() for ch in text):
        raise ValueError("webhook 地址为空 / 过长 / 含空白字符")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("webhook 只支持 http / https 地址")
    if not parsed.hostname:
        raise ValueError("webhook 缺少主机名")
    if parsed.username or parsed.password:
        raise ValueError("webhook 不应内嵌账号密码")
    return text


def webhook_host(url: str) -> str:
    """只取主机名（审计与界面回显用）；解析失败回空串。"""
    try:
        return (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def _safe_local_link(link: str) -> str:
    """只保留本机 HTTP 链接；其它（含内网地址、file://）一律丢弃。"""
    text = str(link or "").strip()
    if not text:
        return ""
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return ""
    return text


def _one_line(text: Any, limit: int) -> str:
    """标题类文本压成单行并截断，避免把多行内容伪装成通知。"""
    value = " ".join(str(text or "").split())
    return value[:limit]


def build_text(
    kind: str,
    title: str,
    link: str = "",
    fields: Mapping[str, Any] | None = None,
    *,
    max_chars: int = 600,
) -> str:
    """按白名单拼装通知正文。

    白名单之外的键（例如调用方误传的 ``diff`` / ``prompt``）被**静默忽略**，
    不是报错 —— 通知永远不该因为多传了一个字段而失败或带出正文。
    """
    if kind not in KINDS:
        raise ValueError(f"未知通知类型: {kind}")
    head = _KIND_LABELS[kind]
    subject = _one_line(title, 120)
    lines = [f"【Vibe】{head}：{subject}" if subject else f"【Vibe】{head}"]
    for key in FIELD_KEYS:
        raw = (fields or {}).get(key)
        if raw is None:
            continue
        value = _one_line(raw, 200)
        if not value:
            continue
        if key == "workspace":
            # 只发目录名，不发绝对路径（路径本身属于本机信息）。
            value = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        lines.append(f"{key}: {value}")
    local = _safe_local_link(link)
    if local:
        lines.append(f"打开：{local}")
    text = "\n".join(lines)
    limit = max(100, int(max_chars))
    if len(text) > limit:
        text = text[: max(1, limit - 6)] + "…（已截断）"
    return text


def send_text(webhook: str, text: str, *, timeout: float = 5.0) -> tuple[bool, str]:
    """POST 一条文本消息；成功 ``(True, "ok")``，否则 ``(False, reason)``。

    ``reason`` 是稳定的枚举串（``invalid-webhook`` / ``http-<code>`` /
    ``feishu-code-<n>`` / ``network`` / ``timeout`` / ``bad-response``），
    不含 URL 原文与响应正文 —— 便于审计又不泄密。
    """
    try:
        target = validate_webhook(webhook)
    except ValueError:
        return False, "invalid-webhook"
    payload = json.dumps(
        {"msg_type": "text", "content": {"text": str(text or "")}},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        target,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "vibe-connector/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(0.5, float(timeout))) as resp:
            body = resp.read(_MAX_RESPONSE_BYTES)
            status = int(getattr(resp, "status", 0) or 0)
    except urllib.error.HTTPError as exc:
        return False, f"http-{int(getattr(exc, 'code', 0) or 0)}"
    except (socket.timeout, TimeoutError):
        return False, "timeout"
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            return False, "timeout"
        return False, "network"
    except Exception:  # noqa: BLE001 —— 通知失败绝不影响主流程
        return False, "network"
    if status and not (200 <= status < 300):
        return False, f"http-{status}"
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError):
        # 非 JSON（例如自建网关只回 204/空体）：状态码 2xx 即视为成功。
        return True, "ok"
    if not isinstance(data, dict):
        return True, "ok"
    code = data.get("code", data.get("StatusCode", 0))
    if isinstance(code, bool):
        return False, "bad-response"
    if isinstance(code, int) and code != 0:
        return False, f"feishu-code-{code}"
    return True, "ok"
