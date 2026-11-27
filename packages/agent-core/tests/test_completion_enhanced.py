"""补全升级（M35-E1）测试。

覆盖：
1. 门控默认关、块行数环境变量夹紧；
2. 关闭态忽略 ``block`` 且返回结构不变；
3. 开启后块补全走 chat、行数受上限约束；
4. 附带编辑 preview 只算不落盘、apply 一次性写入。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.config import Config  # noqa: E402
from agent_core.host import session as session_module  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402


class _Client:
    def __init__(self, block_text: str = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj") -> None:
        self.block_text = block_text
        self.fim_calls = 0
        self.chat_calls = 0

    def complete(self, prefix, suffix="", max_tokens=None, fim=True):
        self.fim_calls += 1
        return "fim-补全", "fim"

    def chat(self, messages, tools=None, temperature=None):
        self.chat_calls += 1
        return ChatResponse(content=self.block_text)


class ConfigGateTests(unittest.TestCase):
    def test_defaults_and_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["VIBE_COMPLETION_BLOCK_LINES"] = "999"
            try:
                cfg = Config.load(Path(tmp))
            finally:
                os.environ.pop("VIBE_COMPLETION_BLOCK_LINES", None)
        self.assertFalse(cfg.completion_enhanced)
        self.assertEqual(cfg.completion_block_lines, 32)

    def test_enhanced_flag_from_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["VIBE_COMPLETION_ENHANCED"] = "1"
            try:
                cfg = Config.load(Path(tmp))
            finally:
                os.environ.pop("VIBE_COMPLETION_ENHANCED", None)
        self.assertTrue(cfg.completion_enhanced)


class CompleteBlockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "a.py").write_text("x = 1\n", encoding="utf-8")
        self.client = _Client()
        self.host = HostServer(Config.load(self.ws), port=0, client=self.client)
        self.host.start_background()
        self.session = self.host.ctx.session

    def tearDown(self) -> None:
        self.host.shutdown()
        self._tmp.cleanup()

    def test_block_ignored_when_gate_off(self) -> None:
        out = self.session.complete("a.py", "x = ", "", block=True)
        self.assertEqual(out["backend"], "fim")
        self.assertNotIn("mode", out)
        self.assertNotIn("lines", out)
        self.assertEqual(self.client.fim_calls, 1)
        self.assertEqual(self.client.chat_calls, 0)

    def test_block_mode_enabled(self) -> None:
        self.session.agent.config = replace(
            self.session.agent.config,
            completion_enhanced=True,
            completion_block_lines=3,
        )
        self.session.invalidate_completion_cache()
        out = self.session.complete("a.py", "x = ", "", block=True)
        self.assertEqual(out["backend"], "chat")
        self.assertEqual(out["mode"], "block")
        self.assertEqual(out["lines"], 3)
        self.assertEqual(self.client.chat_calls, 1)


class _FakeLsp:
    def completion(self, *args, **kwargs):
        return {
            "available": True,
            "items": [
                {
                    "label": "print",
                    "additionalEdits": [
                        {
                            "line": 0,
                            "char": 0,
                            "endLine": 0,
                            "endChar": 0,
                            "newText": "import os\n",
                        }
                    ],
                }
            ],
        }


class CompletionEditsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        self.file = self.ws / "a.py"
        self.file.write_text("x = 1\n", encoding="utf-8", newline="")
        self.host = HostServer(
            Config.load(self.ws, completion_enhanced=True), port=0, client=_Client()
        )
        self.host.start_background()
        self.session = self.host.ctx.session
        self._orig = session_module.get_manager
        session_module.get_manager = lambda: _FakeLsp()

    def tearDown(self) -> None:
        session_module.get_manager = self._orig
        self.host.shutdown()
        self._tmp.cleanup()

    def test_preview_does_not_write_then_apply_commits(self) -> None:
        preview = self.session.completion_edits_preview("a.py", 1, 0, "print")
        self.assertTrue(preview["available"])
        self.assertTrue(preview["token"])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "x = 1\n")

        result = self.session.completion_edits_apply(preview["token"])
        self.assertTrue(result["ok"])
        self.assertEqual(
            self.file.read_text(encoding="utf-8"), "import os\nx = 1\n"
        )

    def test_unknown_label_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.session.completion_edits_preview("a.py", 1, 0, "nope")


if __name__ == "__main__":
    unittest.main()
