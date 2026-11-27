"""企业微信群机器人 / 钉钉自定义机器人发送层（M35 遗留收口）。

两者与飞书的唯一差别在请求体与业务码：

- 请求体同形：``{"msgtype":"text","text":{"content": ...}}``；
- 成功响应同形：``{"errcode":0,"errmsg":"ok"}``；
- 失败 reason 统一为 ``<provider>-code-<n>``（飞书仍是 ``feishu-code-<n>``）。

飞书发送层在 ``connector/feishu.py``，本模块**不**改动它 —— 默认渠道的
payload、成功码判定与 reason 字符串必须与改造前逐字节一致。

纪律与飞书一致：只发通知文本、失败不外溢、返回的 reason 不含 URL 原文与
响应正文。钉钉加签不在本轮范围（仅支持关键词 / IP 白名单）。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

from .feishu import validate_webhook

#: 本模块负责的两个渠道。飞书不在这里，由 ``feishu.py`` 自己处理。
PROVIDERS = ("wecom", "dingtalk")

_MAX_RESPONSE_BYTES = 64 * 1024


def build_payload(text: str) -> dict[str, object]:
    """群机器人文本消息体（企微 / 钉钉同形）。"""
    return {"msgtype": "text", "text": {"content": str(text or "")}}


def send_text(
    webhook: str,
    text: str,
    *,
    timeout: float = 5.0,
    provider: str = "wecom",
) -> tuple[bool, str]:
    """POST 一条文本消息；成功 ``(True, "ok")``，否则 ``(False, reason)``。

    ``reason`` 与飞书保持同一套稳定枚举（``invalid-webhook`` /
    ``http-<code>`` / ``timeout`` / ``network`` / ``bad-response``），
    业务码失败按渠道前缀区分（``wecom-code-<n>`` / ``dingtalk-code-<n>``）。
    """
    if provider not in PROVIDERS:
        return False, "invalid-provider"
    try:
        target = validate_webhook(webhook)
    except ValueError:
        return False, "invalid-webhook"

    payload = json.dumps(build_payload(text), ensure_ascii=False).encode("utf-8")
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
        return True, "ok"
    if not isinstance(data, dict):
        return True, "ok"
    code = data.get("errcode", 0)
    if isinstance(code, bool):
        return False, "bad-response"
    if isinstance(code, int) and code != 0:
        return False, f"{provider}-code-{code}"
    return True, "ok"


__all__ = ["PROVIDERS", "build_payload", "send_text"]
