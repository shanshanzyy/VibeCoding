"""办公生态连接器（M35-F）测试。

覆盖计划中的七条 + 两处触发点：

1. 门控关闭：`/api/settings` 无 connector 字段、测试端点 400、零外联；
2. 开启未配置：`configured:false`，零外联；
3. 发送成功 / 非 2xx / 飞书业务码非 0：返回可读 reason，不抛；
4. 正文只含白名单字段（`diff` / `prompt` 被忽略）；
5. 审计 `connector.notify` 只记元数据，不含 URL 原文与正文；
6. settings 回显只给 host，不回全 URL；
7. webhook 非法（ftp / 带账号密码 / 超长）被拒；
8. 任务终态与审批决定会触发通知（失败不入主流程）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.connector import build_text, send_text, validate_webhook  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402

WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-123"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-key-456"
DINGTALK = "https://oapi.dingtalk.com/robot/send?access_token=secret-token-789"


class _Client:
    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        return "", "fim"

    def chat(self, messages, tools=None, temperature=None):
        return ChatResponse(content="ok")


class _Resp:
    """最小 urlopen 响应替身（上下文管理器 + read/status）。"""

    def __init__(self, body: bytes = b'{"code":0}', status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self, _size: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class SenderTests(unittest.TestCase):
    def test_validate_webhook_rejects_bad_shapes(self) -> None:
        for bad in (
            "",
            "not-a-url",
            "ftp://host/hook",
            "https://user:pass@host/hook",
            "https://host/" + "a" * 2100,
        ):
            with self.subTest(bad=bad[:32]):
                with self.assertRaises(ValueError):
                    validate_webhook(bad)

    def test_build_text_whitelist(self) -> None:
        text = build_text(
            "task.done",
            "后台任务完成",
            "http://127.0.0.1:8731/?s=1",
            {
                "tool": "write_file",
                "taskId": "t-1",
                "diff": "@@ SECRET DIFF @@",
                "prompt": "SECRET PROMPT",
            },
        )
        self.assertIn("write_file", text)
        self.assertIn("t-1", text)
        self.assertIn("打开：http://127.0.0.1:8731", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("@@", text)

    def test_build_text_drops_non_local_links(self) -> None:
        for link in ("http://10.0.0.5/admin", "file:///etc/passwd", "//evil/x"):
            with self.subTest(link=link):
                self.assertNotIn("打开：", build_text("test", "标题", link))

    def test_build_text_truncates(self) -> None:
        text = build_text(
            "task.failed", "失败", fields={"taskId": "t" * 500}, max_chars=100
        )
        self.assertLessEqual(len(text), 100)
        self.assertTrue(text.endswith("…（已截断）"))

    def test_send_success(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(),
        ):
            self.assertEqual(send_text(WEBHOOK, "hi"), (True, "ok"))

    def test_send_non_json_2xx_is_ok(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(b"", status=204),
        ):
            self.assertEqual(send_text(WEBHOOK, "hi"), (True, "ok"))

    def test_send_feishu_business_code(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(b'{"code":19001,"msg":"bad"}'),
        ):
            self.assertEqual(send_text(WEBHOOK, "hi"), (False, "feishu-code-19001"))

    def test_send_http_error_and_network(self) -> None:
        err = urllib.error.HTTPError(WEBHOOK, 500, "boom", None, None)
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen", side_effect=err
        ):
            self.assertEqual(send_text(WEBHOOK, "hi"), (False, "http-500"))
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            self.assertEqual(send_text(WEBHOOK, "hi"), (False, "network"))

    def test_send_invalid_webhook_no_network(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            side_effect=AssertionError("不应发起网络请求"),
        ):
            self.assertEqual(send_text("ftp://x", "hi"), (False, "invalid-webhook"))

    # ---------------------------------------------- 渠道扩展（M35 遗留收口）
    def test_group_bot_payload_is_identical_for_wecom_and_dingtalk(self) -> None:
        for provider, webhook in (("wecom", WECOM), ("dingtalk", DINGTALK)):
            with self.subTest(provider=provider):
                captured: dict[str, object] = {}

                def fake(request, timeout=None):
                    captured["body"] = json.loads(request.data.decode("utf-8"))
                    return _Resp(b'{"errcode":0,"errmsg":"ok"}')

                with mock.patch(
                    "agent_core.connector.group_bot.urllib.request.urlopen",
                    side_effect=fake,
                ):
                    self.assertEqual(
                        send_text(webhook, "上线通知", provider=provider), (True, "ok")
                    )
                self.assertEqual(
                    captured["body"],
                    {"msgtype": "text", "text": {"content": "上线通知"}},
                )

    def test_group_bot_business_code_prefix(self) -> None:
        for provider, webhook in (("wecom", WECOM), ("dingtalk", DINGTALK)):
            with self.subTest(provider=provider):
                with mock.patch(
                    "agent_core.connector.group_bot.urllib.request.urlopen",
                    return_value=_Resp(b'{"errcode":93000}'),
                ):
                    self.assertEqual(
                        send_text(webhook, "hi", provider=provider),
                        (False, f"{provider}-code-93000"),
                    )

    def test_unknown_provider_is_zero_network(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            side_effect=AssertionError("未知渠道不应走飞书"),
        ), mock.patch(
            "agent_core.connector.group_bot.urllib.request.urlopen",
            side_effect=AssertionError("未知渠道不应发起网络请求"),
        ):
            self.assertEqual(
                send_text(WEBHOOK, "hi", provider="slack"),
                (False, "invalid-provider"),
            )

    def test_effective_provider_precedence_and_fallback(self) -> None:
        from agent_core.host.settings import effective_connector_provider

        self.assertEqual(effective_connector_provider({}, env={}), "feishu")
        self.assertEqual(
            effective_connector_provider({"connector_provider": "wecom"}, env={}),
            "wecom",
        )
        self.assertEqual(
            effective_connector_provider(
                {"connector_provider": "wecom"},
                env={"VIBE_CONNECTOR_PROVIDER": "dingtalk"},
            ),
            "dingtalk",
        )
        self.assertEqual(
            effective_connector_provider(
                {"connector_provider": "wecom"},
                env={"VIBE_CONNECTOR_PROVIDER": "slack"},
            ),
            "feishu",
        )
        self.assertEqual(
            effective_connector_provider({"connector_provider": "SLACK"}, env={}),
            "feishu",
        )


class _Base(unittest.TestCase):
    enabled = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self._env = {
            key: os.environ.get(key)
            for key in (
                "VIBE_SETTINGS",
                "VIBE_CONNECTOR",
                "VIBE_CONNECTOR_WEBHOOK",
                "VIBE_CONNECTOR_TIMEOUT",
                "VIBE_CONNECTOR_MAX_CHARS",
                "VIBE_CONNECTOR_PROVIDER",
            )
        }
        os.environ["VIBE_SETTINGS"] = str(self.ws / "settings.json")
        for key in ("VIBE_CONNECTOR", "VIBE_CONNECTOR_WEBHOOK", "VIBE_CONNECTOR_PROVIDER"):
            os.environ.pop(key, None)
        self.host = HostServer(
            Config.load(self.ws, connector_enabled=self.enabled), port=0, client=_Client()
        )
        self.host.start_background()
        self.session = self.host.ctx.session
        self.base = f"http://127.0.0.1:{self.host.port}"
        self.token = self.host.guard.token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.session.close()
        self.host.shutdown()
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        with self.opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def _status(self, method: str, path: str, body: dict | None = None) -> int:
        try:
            self._request(method, path, body)
        except urllib.error.HTTPError as exc:
            try:
                exc.read()
            finally:
                exc.close()
            return exc.code
        return 200

    def _events(self, name: str) -> list[dict]:
        path = self.session.agent.config.audit_path
        if not path.exists():
            return []
        out: list[dict] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("event") == name:
                out.append(entry)
        return out


class ClosedGateTests(_Base):
    enabled = False

    def test_config_defaults_and_clamp(self) -> None:
        self.assertFalse(self.session.agent.config.connector_enabled)
        os.environ["VIBE_CONNECTOR_TIMEOUT"] = "999"
        os.environ["VIBE_CONNECTOR_MAX_CHARS"] = "1"
        try:
            cfg = Config.load(self.ws)
        finally:
            os.environ.pop("VIBE_CONNECTOR_TIMEOUT", None)
            os.environ.pop("VIBE_CONNECTOR_MAX_CHARS", None)
        self.assertEqual(cfg.connector_timeout, 30)
        self.assertEqual(cfg.connector_max_chars, 100)

    def test_settings_shape_unchanged(self) -> None:
        info = self._request("GET", "/api/settings")
        self.assertNotIn("connectorEnabled", info)
        self.assertNotIn("connectorWebhookSet", info)
        self.assertNotIn("connectorWebhookHost", info)
        self.assertNotIn("connectorProvider", info)
        self.assertNotIn("connectorProviderLocked", info)
        self.assertEqual(
            self.session.connector_state(),
            {"enabled": False, "webhookSet": False, "webhookHost": ""},
        )

    def test_provider_write_rejected(self) -> None:
        self.assertEqual(
            self._status("POST", "/api/settings", {"connectorProvider": "wecom"}), 400
        )

    def test_notify_is_zero_network(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            side_effect=AssertionError("关闭态不应发起网络请求"),
        ):
            self.assertEqual(
                self.session.connector_notify("test", "标题"),
                {"ok": False, "disabled": True},
            )

    def test_endpoints_and_settings_rejected(self) -> None:
        self.assertEqual(self._status("POST", "/api/connector/test"), 400)
        self.assertEqual(
            self._status("POST", "/api/settings", {"connectorWebhook": WEBHOOK}), 400
        )
        self.assertEqual(self._events("connector.notify"), [])


class EnabledTests(_Base):
    enabled = True

    def _configure(self) -> None:
        result = self._request("POST", "/api/settings", {"connectorWebhook": WEBHOOK})
        self.assertTrue(result["ok"])

    def test_unconfigured_is_zero_network(self) -> None:
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            side_effect=AssertionError("未配置不应发起网络请求"),
        ):
            self.assertEqual(
                self.session.connector_notify("test", "标题"),
                {"ok": False, "configured": False},
            )
        self.assertEqual(self._status("POST", "/api/connector/test"), 200)

    def test_settings_exposes_host_only(self) -> None:
        self._configure()
        info = self._request("GET", "/api/settings")
        self.assertTrue(info["connectorEnabled"])
        self.assertTrue(info["connectorWebhookSet"])
        self.assertEqual(info["connectorWebhookHost"], "open.feishu.cn")
        rendered = json.dumps(info, ensure_ascii=False)
        self.assertNotIn("secret-token-123", rendered)

        result = self._request("POST", "/api/settings", {"connectorWebhook": WEBHOOK})
        self.assertNotIn("connector_webhook", result["settings"])

    def test_notify_success_and_audit_metadata_only(self) -> None:
        self._configure()
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(),
        ):
            result = self.session.connector_notify(
                "task.done", "后台任务完成", fields={"taskId": "t-1", "diff": "@@ x @@"}
            )
        self.assertEqual(result, {"ok": True, "reason": "ok"})
        events = self._events("connector.notify")
        self.assertEqual(len(events), 1)
        entry = events[0]
        self.assertEqual(entry["kind"], "task.done")
        self.assertTrue(entry["ok"])
        self.assertGreater(entry["chars"], 0)
        self.assertNotIn("secret-token-123", json.dumps(entry, ensure_ascii=False))
        self.assertNotIn("@@ x @@", json.dumps(entry, ensure_ascii=False))

    def test_test_endpoint_sends(self) -> None:
        self._configure()
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(),
        ) as fake:
            result = self._request("POST", "/api/connector/test")
        self.assertEqual(result, {"ok": True, "reason": "ok"})
        self.assertEqual(fake.call_count, 1)

    def test_invalid_and_env_locked_webhook_rejected(self) -> None:
        self.assertEqual(
            self._status("POST", "/api/settings", {"connectorWebhook": "ftp://x"}), 400
        )
        os.environ["VIBE_CONNECTOR_WEBHOOK"] = WEBHOOK
        try:
            self.assertEqual(
                self._status("POST", "/api/settings", {"connectorWebhook": WEBHOOK}),
                400,
            )
        finally:
            os.environ.pop("VIBE_CONNECTOR_WEBHOOK", None)

    def test_provider_saved_exposed_and_test_uses_it(self) -> None:
        result = self._request(
            "POST",
            "/api/settings",
            {"connectorWebhook": WECOM, "connectorProvider": "wecom"},
        )
        self.assertTrue(result["ok"])
        info = self._request("GET", "/api/settings")
        self.assertEqual(info["connectorProvider"], "wecom")
        self.assertFalse(info["connectorProviderLocked"])
        self.assertEqual(self.session.connector_state()["provider"], "wecom")

        captured: dict[str, object] = {}

        def fake(request, timeout=None):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return _Resp(b'{"errcode":0}')

        with mock.patch(
            "agent_core.connector.group_bot.urllib.request.urlopen", side_effect=fake
        ) as fake_urlopen:
            result = self._request("POST", "/api/connector/test")
        self.assertEqual(result, {"ok": True, "reason": "ok"})
        self.assertEqual(fake_urlopen.call_count, 1)
        self.assertEqual(
            captured["body"],
            {
                "msgtype": "text",
                "text": {"content": "【Vibe】测试通知：连接器测试通知\nstatus: ok"},
            },
        )

    def test_invalid_provider_rejected(self) -> None:
        self.assertEqual(
            self._status("POST", "/api/settings", {"connectorProvider": "slack"}), 400
        )

    def test_provider_env_lock_rejected(self) -> None:
        os.environ["VIBE_CONNECTOR_PROVIDER"] = "dingtalk"
        try:
            self.assertEqual(
                self._status(
                    "POST", "/api/settings", {"connectorProvider": "wecom"}
                ),
                400,
            )
            info = self._request("GET", "/api/settings")
            self.assertEqual(info["connectorProvider"], "dingtalk")
            self.assertTrue(info["connectorProviderLocked"])
        finally:
            os.environ.pop("VIBE_CONNECTOR_PROVIDER", None)

    def test_task_terminal_state_triggers_notify(self) -> None:
        self._configure()
        with mock.patch(
            "agent_core.connector.feishu.urllib.request.urlopen",
            return_value=_Resp(),
        ):
            self.session._on_task_state(
                {"taskId": "t-9", "state": "succeeded", "summary": "SECRET 结论"}
            )
        events = self._events("connector.notify")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "task.done")
        self.assertNotIn("SECRET", json.dumps(events[0], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
