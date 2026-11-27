"""办公生态连接器（M35-F，可选，默认关）。

支持三种群机器人 webhook：飞书、企业微信、钉钉。全部是纯 ``urllib``、无
SDK、不建长连接、不收回调。发送内容只由白名单字段拼装 —— 代码正文、diff、
prompt 没有任何入口（ADR-006：治理面/外部通道只收元数据）。

默认渠道是 ``feishu``：``send_text`` 直接转给 ``connector/feishu.py``，
payload、成功码与 reason 与改造前逐字节一致。关闭态由
``Config.connector_enabled`` 控制：关着时宿主不会构造本模块，更不会发起
任何网络请求。
"""

from . import group_bot
from .feishu import (
    FIELD_KEYS,
    KINDS,
    build_text,
    validate_webhook,
    webhook_host,
)
from .feishu import send_text as _send_feishu

#: 渠道枚举。顺序即界面展示顺序，``feishu`` 必须排第一（默认渠道）。
PROVIDERS = ("feishu", "wecom", "dingtalk")


def send_text(
    webhook: str,
    text: str,
    *,
    timeout: float = 5.0,
    provider: str = "feishu",
) -> tuple[bool, str]:
    """按渠道发送一条文本消息。

    未知渠道返回 ``(False, "invalid-provider")`` 且**不发任何网络请求**。
    这是刻意的前置校验：配置写错时宁可零外联报错，也不要把通知发到
    一个来路不明的地址上。
    """
    if provider == "feishu":
        return _send_feishu(webhook, text, timeout=timeout)
    if provider in group_bot.PROVIDERS:
        return group_bot.send_text(
            webhook, text, timeout=timeout, provider=provider
        )
    return False, "invalid-provider"


__all__ = [
    "FIELD_KEYS",
    "KINDS",
    "PROVIDERS",
    "build_text",
    "group_bot",
    "send_text",
    "validate_webhook",
    "webhook_host",
]
