"""诊断与自愈（M20 / ADR-049）测试。

三块必须锁死：

1. **采样与日志环的边界** —— 环形上限、百分位口径、关闭时零副作用；
2. **脱敏** —— 诊断包会离开进程，密钥 / URL userinfo / 家目录不能漏；
3. **端点契约** —— 关闭时如实降级，动作端点只记计数进审计。

自检里的模型探测用 stub 替掉：测试不该依赖本机是否跑着推理服务。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.diagnostics import (  # noqa: E402
    LogRing,
    TimingRecorder,
    percentile,
    safe_config,
    safe_path,
    safe_url,
    scrub_text,
)
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.host.session import Session  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402


class TimingTests(unittest.TestCase):
    def test_percentile_empty_is_zero(self) -> None:
        self.assertEqual(percentile([], 50), 0)

    def test_percentile_single(self) -> None:
        self.assertEqual(percentile([42], 95), 42)

    def test_percentile_nearest_rank(self) -> None:
        values = list(range(1, 101))
        self.assertEqual(percentile(values, 95), 95)
        self.assertEqual(percentile(values, 100), 100)
        self.assertIn(percentile(values, 50), (50, 51))

    def test_ring_keeps_only_recent_window(self) -> None:
        rec = TimingRecorder(window=10)
        for value in range(20):
            rec.record("tool", value)
        span = rec.snapshot()[0]
        self.assertEqual(span["count"], 10)
        self.assertEqual(span["max"], 19)
        self.assertEqual(span["last"], 19)

    def test_disabled_records_nothing(self) -> None:
        rec = TimingRecorder(window=10, enabled=False)
        rec.record("model", 100)
        self.assertEqual(rec.snapshot(), [])

    def test_measure_context_records_one_sample(self) -> None:
        rec = TimingRecorder(window=5)
        with rec.measure("http"):
            pass
        self.assertEqual(rec.snapshot()[0]["count"], 1)

    def test_configure_shrinks_window(self) -> None:
        rec = TimingRecorder(window=10)
        for value in range(10):
            rec.record("lsp", value)
        rec.configure(enabled=True, window=3)
        span = rec.snapshot()[0]
        self.assertEqual(span["count"], 3)
        self.assertEqual(span["max"], 9)


class LogRingTests(unittest.TestCase):
    def test_ring_drops_oldest_and_flags(self) -> None:
        ring = LogRing(max_lines=5)
        for i in range(8):
            ring.add("info", "host", f"line-{i}")
        snap = ring.snapshot(10_000)
        self.assertEqual(len(snap["lines"]), 5)
        self.assertTrue(snap["truncated"])
        self.assertEqual(snap["dropped"], 3)
        self.assertIn("line-7", snap["lines"][-1])

    def test_char_budget_keeps_newest(self) -> None:
        ring = LogRing(max_lines=10)
        for i in range(5):
            ring.add("info", "host", f"{i:010d}")
        snap = ring.snapshot(70)
        self.assertEqual(len(snap["lines"]), 2)
        self.assertTrue(snap["truncated"])
        self.assertIn("0000000004", snap["lines"][-1])

    def test_zero_budget_returns_no_lines(self) -> None:
        ring = LogRing(max_lines=10)
        ring.add("info", "host", "hello")
        snap = ring.snapshot(0)
        self.assertEqual(snap["lines"], [])

    def test_snapshot_scrubs_secrets(self) -> None:
        ring = LogRing(max_lines=10)
        ring.add("warn", "http", "api_key=SUPERSECRET123 sk-ABCDEFGH1234")
        text = "\n".join(ring.snapshot(10_000)["lines"])
        self.assertNotIn("SUPERSECRET123", text)
        self.assertNotIn("ABCDEFGH1234", text)
        self.assertIn("***", text)


class ScrubTests(unittest.TestCase):
    def test_scrub_known_secret_shapes(self) -> None:
        raw = "Authorization: Bearer abcdefghijkl token=abcd1234 sk-12345678"
        out = scrub_text(raw)
        for secret in ("abcdefghijkl", "abcd1234", "12345678"):
            self.assertNotIn(secret, out)
        self.assertIn("***", out)

    def test_safe_url_strips_userinfo_and_query(self) -> None:
        url = "https://user:pass@example.com:8443/v1?api_key=SECRET#frag"
        self.assertEqual(safe_url(url), "https://example.com:8443/v1")

    def test_safe_url_keeps_local_endpoint(self) -> None:
        self.assertEqual(
            safe_url("http://127.0.0.1:11434/v1"), "http://127.0.0.1:11434/v1"
        )

    def test_safe_path_replaces_home(self) -> None:
        home = str(Path.home())
        out = safe_path(str(Path(home) / "repo" / "a.py"))
        self.assertTrue(out.startswith("~"))
        self.assertNotIn(home, out)

    def test_safe_config_never_exposes_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = replace(Config.load(Path(tmp)), api_key="TOP-SECRET-KEY")
            text = json.dumps(safe_config(cfg), ensure_ascii=False)
        self.assertNotIn("TOP-SECRET-KEY", text)
        self.assertIn("diagnosticsEnabled", text)


class ConfigWiringTests(unittest.TestCase):
    def test_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config.load(Path(tmp))
        self.assertTrue(cfg.diagnostics_enabled)
        self.assertEqual(cfg.diagnostics_audit_entries, 200)
        self.assertEqual(cfg.diagnostics_log_chars, 32_000)
        self.assertTrue(cfg.timing_enabled)
        self.assertEqual(cfg.timing_sample_limit, 200)

    def test_clamps(self) -> None:
        env = {
            "VIBE_DIAG_AUDIT_MAX": "99999",
            "VIBE_DIAG_LOG_CHARS": "-5",
            "VIBE_TIMING_SAMPLES": "1",
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
            cfg = Config.load(Path(tmp))
        self.assertEqual(cfg.diagnostics_audit_entries, 2000)
        self.assertEqual(cfg.diagnostics_log_chars, 0)
        self.assertEqual(cfg.timing_sample_limit, 10)

    def test_disable_switches(self) -> None:
        env = {"VIBE_DIAGNOSTICS": "0", "VIBE_TIMING": "0"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env):
            cfg = Config.load(Path(tmp))
        self.assertFalse(cfg.diagnostics_enabled)
        self.assertFalse(cfg.timing_enabled)


class _SessionCase(unittest.TestCase):
    # AuditLog.record() 把 payload 平铺进条目（见 audit.py），这七个是链自身的字段。
    _AUDIT_BASE = {"ts", "seq", "session", "event", "pid", "prev", "hash"}

    def _payload(self, entry: dict) -> dict:
        return {k: v for k, v in entry.items() if k not in self._AUDIT_BASE}

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "a.txt").write_text("hi\n", encoding="utf-8", newline="")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _config(self, **overrides) -> Config:
        cfg = Config.load(self.ws)
        # 会话库指到临时目录，绝不碰 ~/.vibe。
        cfg = replace(cfg, session_db=str(self.ws / "sessions.db"))
        return replace(cfg, **overrides) if overrides else cfg

    def _session(self, **overrides) -> Session:
        return Session(self._config(**overrides), client=FakeClient([]))

    def _audit_events(self, session: Session) -> list[dict]:
        path = session.agent.config.audit_path
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class SessionDiagnosticsTests(_SessionCase):
    def test_overview_shape_and_redaction(self) -> None:
        session = self._session(api_key="LEAK-ME-NOT")
        try:
            info = session.diagnostics_overview()
        finally:
            session.close()
        for key in ("enabled", "app", "session", "config", "subsystems", "audit", "timing", "logs"):
            self.assertIn(key, info)
        self.assertTrue(info["enabled"])
        text = json.dumps(info, ensure_ascii=False)
        self.assertNotIn("LEAK-ME-NOT", text)
        self.assertIn("workspace", info["session"])

    def test_overview_disabled(self) -> None:
        session = self._session(diagnostics_enabled=False)
        try:
            info = session.diagnostics_overview()
        finally:
            session.close()
        self.assertFalse(info["enabled"])
        self.assertIn("VIBE_DIAGNOSTICS", info["reason"])

    def test_bundle_records_counts_only(self) -> None:
        session = self._session()
        try:
            res = session.diagnostics_bundle()
            events = self._audit_events(session)
        finally:
            session.close()
        self.assertTrue(res["ok"])
        self.assertTrue(res["filename"].endswith(".json"))
        self.assertGreater(res["bytes"], 0)
        self.assertIn("bundle", res)
        entry = [e for e in events if e.get("event") == "diagnostics.export"][-1]
        self.assertEqual(
            set(self._payload(entry)),
            {"sections", "chars", "audit_entries", "log_lines"},
        )
        self.assertGreater(entry["chars"], 0)

    def test_selfcheck_with_stub_probe(self) -> None:
        session = self._session()
        try:
            with mock.patch(
                "agent_core.llm.openai_compat.probe_endpoint",
                return_value=(True, "stub ok"),
            ):
                res = session.diagnostics_selfcheck()
            events = self._audit_events(session)
        finally:
            session.close()
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["checks"]), 9)
        statuses = {c["status"] for c in res["checks"]}
        self.assertTrue(statuses <= {"pass", "warn", "fail", "skip"})
        entry = [e for e in events if e.get("event") == "diagnostics.selfcheck"][-1]
        self.assertEqual(
            set(self._payload(entry)), {"checks", "passed", "warned", "failed", "ms"}
        )

    def test_repair_is_whitelisted(self) -> None:
        session = self._session(lsp_mode="off")
        try:
            res = session.diagnostics_repair()
            events = self._audit_events(session)
        finally:
            session.close()
        ids = [a["id"] for a in res["actions"]]
        self.assertEqual(
            ids,
            ["lsp.reset", "mcp.reload", "index.restart", "audit.reverify", "store.reopen"],
        )
        self.assertTrue(all(a["ok"] for a in res["actions"]))
        entry = [e for e in events if e.get("event") == "diagnostics.repair"][-1]
        self.assertEqual(set(self._payload(entry)), {"actions", "ok", "failed", "ms"})


class HttpDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "a.txt").write_text("hi\n", encoding="utf-8", newline="")
        self._host = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        if self._host is not None:
            self._host.shutdown()
        self._tmp.cleanup()

    def _start(self, **overrides) -> None:
        cfg = Config.load(self.ws)
        cfg = replace(cfg, session_db=str(self.ws / "sessions.db"))
        if overrides:
            cfg = replace(cfg, **overrides)
        self._host = HostServer(cfg, port=0, client=FakeClient([]))
        self._host.start_background()
        self.base = f"http://127.0.0.1:{self._host.port}"
        self.token = self._host.guard.token

    def _get(self, path: str) -> dict:
        request = urllib.request.Request(self.base + path)
        request.add_header("X-Vibe-Token", self.token)
        with self._opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def _post(self, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body or {}).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Vibe-Token", self.token)
        with self._opener.open(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_get_overview(self) -> None:
        self._start()
        info = self._get("/api/diagnostics")
        self.assertTrue(info["enabled"])
        self.assertIn("timing", info)
        self.assertIn("logs", info)

    def test_export_returns_bundle(self) -> None:
        self._start()
        res = self._post("/api/diagnostics/export")
        self.assertTrue(res["ok"])
        self.assertIn("bundle", res)
        self.assertIn("audit", res["bundle"])
        self.assertTrue(res["filename"].startswith("vibe-diagnostics-"))

    def test_selfcheck_endpoint(self) -> None:
        self._start()
        with mock.patch(
            "agent_core.llm.openai_compat.probe_endpoint",
            return_value=(False, "connection refused"),
        ):
            res = self._post("/api/diagnostics/selfcheck")
        self.assertTrue(res["ok"])
        model = [c for c in res["checks"] if c["id"] == "model"][0]
        self.assertEqual(model["status"], "fail")
        self.assertGreaterEqual(res["failed"], 1)

    def test_repair_endpoint(self) -> None:
        self._start(lsp_mode="off")
        res = self._post("/api/diagnostics/repair")
        self.assertEqual(len(res["actions"]), 5)

    def test_disabled_get_and_post(self) -> None:
        self._start(diagnostics_enabled=False)
        info = self._get("/api/diagnostics")
        self.assertFalse(info["enabled"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/api/diagnostics/export")
        self.assertEqual(ctx.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
