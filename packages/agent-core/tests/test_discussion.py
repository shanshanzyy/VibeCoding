"""M14-B1：圆桌讨论引擎（无 UI）。

覆盖 `docs/M14-PLAN.md` §2-B1 要求的七条路径：

    达成 / 未达成 / 超轮 / 超时(失败) / 中断 / 解析失败 / 主持人失联

外加：逐 Turn 落盘与 resume、`requestId` 幂等、`evidence` 本地核验、
可插拔发言顺序。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

os.environ.setdefault("VIBE_MEMORY", "0")

from agent_core.agents.bus import DiscussionBus  # noqa: E402
from agent_core.agents.context_pack import (  # noqa: E402
    build_context_pack,
    resolve_evidence_ids,
)
from agent_core.agents.store import default_store_path  # noqa: E402
from agent_core.agents.discussion import (  # noqa: E402
    Discussion,
    DiscussionEngine,
    DiscussionError,
    DiscussionStore,
    Evidence,
    conclusion_prompt,
    parse_turn,
    verify_evidence,
)
from agent_core.agents.observer import (  # noqa: E402
    DEFAULT_BUDGET,
    Observer,
    observation_budget,
)
from agent_core.agents.profile import AgentProfile  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.errors import LLMError  # noqa: E402
from agent_core.llm import ChatResponse  # noqa: E402
from agent_core.loop import Agent, AgentHooks  # noqa: E402
from agent_core.tools import build_readonly_registry  # noqa: E402
from agent_core.tools.base import UNTRUSTED_BEGIN, UNTRUSTED_END  # noqa: E402


class ScriptedClient:
    """按剧本返回。剧本元素可以是字符串（终答）或异常实例（抛出）。"""

    supports_native_tools = True

    def __init__(self, steps) -> None:
        self.steps = list(steps)
        self.calls = 0

    def chat(self, messages, tools=None, temperature=None):
        self.calls += 1
        if not self.steps:
            return ChatResponse(content="（剧本已空）")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return ChatResponse(content=step)


def _json_turn(stance: str, points: list[str], **extra) -> str:
    payload = {"stance": stance, "points": points}
    payload.update(extra)
    return "我的发言。\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


def _profiles() -> list[AgentProfile]:
    return [
        AgentProfile(id="a", name="甲", role="架构师", system_prompt="你关注结构。"),
        AgentProfile(id="b", name="乙", role="审查员", system_prompt="你关注风险。"),
        AgentProfile(id="m", name="主持", role="会议主持人", system_prompt="保持中立。"),
    ]


class DiscussionHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name).resolve()
        (self.ws / "notes.md").write_text(
            "关键结论：采用方案 A。\n第二行。\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _config(self) -> Config:
        return Config.load(self.ws, multi_agent_enabled=True, audit_enabled=False)

    def _engine(self, steps, **kwargs) -> tuple[DiscussionEngine, ScriptedClient]:
        client = ScriptedClient(steps)
        engine = DiscussionEngine(
            self._config(), _profiles(), client, **kwargs
        )
        return engine, client

    def _start(self, engine: DiscussionEngine, **overrides) -> Discussion:
        params = dict(
            topic="选一个实现方案",
            participants=["a", "b"],
            moderator="m",
            max_rounds=1,
        )
        params.update(overrides)
        return engine.start(**params)


class TerminationTests(DiscussionHarness):
    def test_first_round_agreement_is_not_consensus(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["采用方案 A"]),
                _json_turn("agree", ["同意方案 A"]),
                "最终结论：达成一致，采用方案 A。",
            ]
        )
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(discussion.termination_reason, "max_rounds")
        self.assertEqual(discussion.final_answer, "最终结论：达成一致，采用方案 A。")
        self.assertEqual(len(discussion.basis), 2)
        self.assertFalse(discussion.summary_degraded)
        self.assertTrue(DiscussionStore(self.ws).path_for(discussion.id).is_file())

    def test_max_rounds_without_consensus(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["方案 A 更快"]),
                _json_turn("disagree", ["但缺少回滚"], rebuttals=["回滚缺失"]),
                _json_turn("agree", ["仍推荐方案 A"]),
                _json_turn("disagree", ["风险仍未解决"], rebuttals=["风险未解决"]),
                "最终结论：未达成一致。",
            ]
        )
        discussion = self._start(engine, max_rounds=2)
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(discussion.termination_reason, "max_rounds")
        self.assertTrue(discussion.disagreements)
        self.assertIn("回滚", discussion.disagreements[0])

    def test_first_round_with_bad_evidence_is_not_consensus(self) -> None:
        bad = [{"path": "missing.py", "line": 1, "quote": "不存在的话"}]
        engine, _ = self._engine(
            [
                _json_turn("agree", ["文件里有依据"], evidence=bad),
                _json_turn("agree", ["我也同意"], evidence=bad),
                "不该被调用",
            ]
        )
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(discussion.termination_reason, "max_rounds")
        self.assertFalse(discussion.turns[0].evidence[0].verified)
        self.assertEqual(discussion.turns[0].evidence[0].reason, "unreadable")

    def test_stalled_when_points_repeat(self) -> None:
        same_a = _json_turn("disagree", ["方案 A 不安全"])
        same_b = _json_turn("disagree", ["同意不安全"])
        engine, _ = self._engine([same_a, same_b, same_a, same_b, "汇总"])
        discussion = self._start(engine, max_rounds=3)
        self.assertEqual(discussion.termination_reason, "stalled")
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(discussion.rounds(), 2)

    def test_user_stop_before_any_turn(self) -> None:
        engine, client = self._engine(["不该被调用"], should_stop=lambda: True)
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "stopped")
        self.assertEqual(discussion.termination_reason, "user_stop")
        self.assertEqual(discussion.turns, [])
        self.assertTrue(discussion.summary_degraded)
        self.assertIn("规则汇总", discussion.final_answer)
        self.assertEqual(client.calls, 0)

    def test_stop_during_turn_is_not_a_failure(self) -> None:
        # 用户停止会打断正在生成的发言，此时落盘可能抛错；这不是失败，
        # 引擎要走 user_stop 出口（stopped + finished），而不是 interrupted + failed。
        stopped = {"value": False}
        engine, _ = self._engine(
            [_json_turn("agree", ["方案 A"]), _json_turn("agree", ["同意"])],
            should_stop=lambda: stopped["value"],
        )
        original = engine.store.save
        calls = {"n": 0}

        def flaky_save(discussion):
            calls["n"] += 1
            if calls["n"] == 2:
                stopped["value"] = True
                raise RuntimeError("disk busy")
            return original(discussion)

        engine.store.save = flaky_save  # type: ignore[assignment]
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "stopped")
        self.assertEqual(discussion.termination_reason, "user_stop")
        self.assertTrue(discussion.summary_degraded)

    def test_parse_failure_degrades_to_unknown(self) -> None:
        engine, _ = self._engine(
            ["我只说自然语言，不给结构化块。", _json_turn("disagree", ["不同意"]), "汇总"]
        )
        discussion = self._start(engine, max_rounds=1)
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(discussion.turns[0].stance, "unknown")
        self.assertTrue(discussion.turns[0].ok)
        self.assertIn("自然语言", discussion.turns[0].points[0])

    def test_error_budget_marks_failed(self) -> None:
        engine, _ = self._engine(
            [LLMError("upstream down"), LLMError("upstream down")]
        )
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "failed")
        self.assertEqual(discussion.termination_reason, "error_budget")
        self.assertTrue(all(not turn.ok for turn in discussion.turns))
        self.assertTrue(discussion.summary_degraded)

    def test_moderator_failure_falls_back_to_rule_summary(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                LLMError("moderator down"),
            ]
        )
        discussion = self._start(engine)
        self.assertEqual(discussion.state, "no_consensus")
        self.assertTrue(discussion.summary_degraded)
        self.assertIn("规则汇总", discussion.final_answer)


class PersistenceTests(DiscussionHarness):
    def test_persist_each_turn_and_resume(self) -> None:
        stopped = {"value": False}

        def on_event(event: dict) -> None:
            if event["type"] == "turn.done" and event["seq"] == 1:
                stopped["value"] = True

        engine, _ = self._engine(
            [_json_turn("agree", ["方案 A"])],
            on_event=on_event,
            should_stop=lambda: stopped["value"],
        )
        discussion = self._start(engine, max_rounds=1)
        self.assertEqual(discussion.state, "stopped")
        self.assertEqual(len(discussion.turns), 1)

        stored = DiscussionStore(self.ws).load(discussion.id)
        self.assertEqual(len(stored.turns), 1)
        self.assertEqual(stored.turns[0].agent_id, "a")

        resumed, _client = self._engine(
            [
                _json_turn("agree", ["同意方案 A"]),
                "最终结论：达成一致。",
            ]
        )
        final = resumed.resume(discussion.id)
        self.assertEqual(final.state, "no_consensus")
        self.assertEqual([turn.agent_id for turn in final.turns], ["a", "b"])
        self.assertEqual(final.turns[0].turn_id, stored.turns[0].turn_id)

    def test_request_id_is_idempotent(self) -> None:
        engine, client = self._engine(
            [
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                "汇总",
            ]
        )
        first = self._start(engine, request_id="req-1")
        calls_after_first = client.calls
        second = self._start(engine, request_id="req-1")
        self.assertEqual(first.id, second.id)
        self.assertEqual(client.calls, calls_after_first)

    def test_resume_rejects_finished_discussion(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                "汇总",
            ]
        )
        discussion = self._start(engine)
        with self.assertRaises(DiscussionError):
            engine.resume(discussion.id)


class SpeakerPolicyTests(DiscussionHarness):
    def test_moderator_selects_order(self) -> None:
        engine, client = self._engine(
            [
                "b,a",
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                "汇总",
            ]
        )
        discussion = self._start(engine, speaker_policy="moderator_selects")
        self.assertEqual(discussion.turns[0].agent_id, "b")
        self.assertEqual(discussion.state, "no_consensus")
        self.assertEqual(client.calls, 4)

    def test_select_falls_back_to_fixed_order(self) -> None:
        engine, _ = self._engine(
            [
                LLMError("selector down"),
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                "汇总",
            ]
        )
        discussion = self._start(engine, speaker_policy="moderator_selects")
        self.assertEqual([turn.agent_id for turn in discussion.turns], ["a", "b"])


class ValidationTests(DiscussionHarness):
    def test_rejects_bad_parameters(self) -> None:
        engine, _ = self._engine([])
        cases = [
            dict(topic="", participants=["a", "b"], moderator="m"),
            dict(topic="t", participants=["a"], moderator="m"),
            dict(topic="t", participants=["a", "b", "a"], moderator="m"),
            dict(topic="t", participants=["a", "nope"], moderator="m"),
            dict(topic="t", participants=["a", "b"], moderator="nope"),
            dict(topic="t", participants=["a", "b"], moderator=""),
            dict(topic="t", participants=["a", "b"], moderator="m", max_rounds=0),
            dict(topic="t", participants=["a", "b"], moderator="m", max_rounds=9),
            dict(topic="t", participants=["a", "b"], moderator="m", speaker_policy="raise_hand"),
        ]
        for params in cases:
            with self.subTest(params=params):
                with self.assertRaises(DiscussionError):
                    engine.start(**params)

    def test_gate_off_rejected(self) -> None:
        config = Config.load(self.ws, audit_enabled=False)
        with self.assertRaises(DiscussionError):
            DiscussionEngine(config, _profiles(), ScriptedClient([]))


class EvidenceTests(DiscussionHarness):
    def test_verified_quote(self) -> None:
        result = verify_evidence(
            [Evidence(path="notes.md", line=1, quote="采用方案 A")], self.ws
        )
        self.assertTrue(result[0].verified)

    def test_quote_mismatch(self) -> None:
        result = verify_evidence(
            [Evidence(path="notes.md", line=1, quote="并不存在")], self.ws
        )
        self.assertFalse(result[0].verified)
        self.assertEqual(result[0].reason, "quote_mismatch")

    def test_line_out_of_range(self) -> None:
        result = verify_evidence(
            [Evidence(path="notes.md", line=99, quote="")], self.ws
        )
        self.assertFalse(result[0].verified)
        self.assertEqual(result[0].reason, "missing")

    def test_path_escape_rejected(self) -> None:
        result = verify_evidence(
            [Evidence(path="../outside.txt", line=0, quote="")], self.ws
        )
        self.assertFalse(result[0].verified)
        self.assertEqual(result[0].reason, "missing")

    def test_internal_dir_rejected(self) -> None:
        (self.ws / ".vibe").mkdir(exist_ok=True)
        (self.ws / ".vibe" / "x.md").write_text("x", encoding="utf-8")
        result = verify_evidence(
            [Evidence(path=".vibe/x.md", line=1, quote="x")], self.ws
        )
        self.assertFalse(result[0].verified)
        self.assertEqual(result[0].reason, "missing")

    def test_parse_turn_without_json(self) -> None:
        parsed = parse_turn("没有结构化块")
        self.assertEqual(parsed.stance, "unknown")
        self.assertEqual(parsed.points, ["没有结构化块"])


class ObservationBudgetTests(unittest.TestCase):
    """预算推导：未知窗口用默认值，已知窗口按比例并钳制在 400–1200。"""

    def test_default_when_window_unknown(self) -> None:
        self.assertEqual(observation_budget(0), DEFAULT_BUDGET)

    def test_scales_with_window_and_clamps(self) -> None:
        self.assertEqual(observation_budget(131072), 655)
        self.assertEqual(observation_budget(10_000_000), 1200)
        self.assertEqual(observation_budget(1000), 400)

    def test_non_positive_ratio_falls_back(self) -> None:
        self.assertEqual(observation_budget(131072, ratio=0), DEFAULT_BUDGET)


class BusTests(unittest.TestCase):
    def test_seq_is_monotonic_and_cursor_drains_once(self) -> None:
        bus = DiscussionBus()
        bus.publish("turn.delta", agent="a", turn_id="t1", round_no=1, text="x")
        bus.publish("turn.point", agent="a", turn_id="t1", round_no=1, points=["p"])
        cursor = bus.cursor("b")
        first = cursor.drain()
        self.assertEqual([event.seq for event in first], [1, 2])
        self.assertEqual(cursor.drain(), [], "同一批事件不该被重复取走")
        bus.publish("turn.done", agent="a", turn_id="t1", round_no=1)
        self.assertEqual([event.seq for event in cursor.drain()], [3])

    def test_unknown_kind_is_rejected(self) -> None:
        bus = DiscussionBus()
        with self.assertRaises(ValueError):
            bus.publish("chat", agent="a")


class ObserverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = DiscussionBus()
        self.names = {"a": "甲", "b": "乙"}

    def _observer(self, owner: str = "b", **overrides) -> Observer:
        params = dict(agent_id=owner, names=self.names)
        params.update(overrides)
        return Observer(self.bus, **params)

    def _delta(self, agent: str = "a", text: str = "正文", round_no: int = 2) -> None:
        self.bus.publish(
            "turn.delta", agent=agent, turn_id="t1", round_no=round_no, text=text
        )

    def test_status_mode_shows_tools_but_no_body(self) -> None:
        self._delta(text="这段正文不该出现")
        self.bus.publish(
            "tool.call", agent="a", turn_id="t1", round_no=2, name="read_file", risk="safe"
        )
        text = self._observer(monitor="status").build(round_no=2)
        self.assertIn("read_file", text)
        self.assertNotIn("这段正文不该出现", text)
        self.assertIn(UNTRUSTED_BEGIN, text, "他人状态同样是不可信文本")

    def test_live_mode_folds_body_and_wraps_untrusted(self) -> None:
        for _ in range(4):
            self._delta(text="甲" * 100)  # 累计 400 字，触发一次折叠
        text = self._observer(monitor="live").build(round_no=2)
        self.assertIn("发言片段", text)
        self.assertIn(UNTRUSTED_BEGIN, text)
        self.assertIn("source=agent:甲", text)

    def test_full_mode_keeps_raw_delta(self) -> None:
        self._delta(text="原始增量片段")
        text = self._observer(monitor="full").build(round_no=2)
        self.assertIn("原始增量片段", text)

    def test_first_round_hides_completed_points(self) -> None:
        self._delta(text="首轮正文" * 80, round_no=1)
        self.bus.publish(
            "turn.done",
            agent="a",
            turn_id="t1",
            round_no=1,
            points=["采用方案 A"],
            ok=True,
        )
        text = self._observer(monitor="live").build(round_no=1)
        self.assertNotIn("首轮正文", text, "首轮不该看到他人正文")
        self.assertNotIn("采用方案 A", text, "首轮必须隐藏已完成要点")

    def test_first_round_live_switch_opens_body(self) -> None:
        self._delta(text="首轮正文" * 80, round_no=1)
        text = self._observer(monitor="live").build(round_no=1, first_round_live=True)
        self.assertIn("首轮正文", text)

    def test_budget_truncates(self) -> None:
        for _ in range(6):
            self._delta(text="很长的一段正文" * 30)
            self.bus.publish(
                "turn.done",
                agent="a",
                turn_id="t1",
                round_no=2,
                points=["要点一", "要点二", "要点三", "要点四", "要点五"],
            )
        text = self._observer(monitor="live", budget=400).build(round_no=2)
        self.assertLessEqual(len(text), 400)
        self.assertIn(UNTRUSTED_BEGIN, text)

    def test_only_latest_three_points_kept(self) -> None:
        self.bus.publish(
            "turn.done",
            agent="a",
            turn_id="t1",
            round_no=2,
            points=["p1", "p2", "p3", "p4", "p5"],
        )
        text = self._observer().build(round_no=2)
        self.assertNotIn("p1", text)
        self.assertNotIn("p2", text)
        for kept in ("p3", "p4", "p5"):
            self.assertIn(kept, text)

    def test_own_events_are_ignored(self) -> None:
        self._delta(agent="b", text="乙" * 400)
        self.assertEqual(self._observer(owner="b").build(round_no=2), "")


class _RecordingClient:
    supports_native_tools = True

    def __init__(self, steps) -> None:
        self.steps = list(steps)
        self.seen: list[list[dict]] = []

    def chat(self, messages, tools=None, temperature=None):
        self.seen.append([dict(item) for item in messages])
        step = self.steps.pop(0) if self.steps else "（剧本已空）"
        if isinstance(step, BaseException):
            raise step
        return ChatResponse(content=step)


class ObservationInjectionTests(DiscussionHarness):
    """观测块是临时消息：模型看得到，会话历史与最终答案里留不下。"""

    def _agent(self, client, provider) -> Agent:
        return Agent(
            self._config(),
            registry=build_readonly_registry(lsp=False),
            client=client,
            hooks=AgentHooks(),
            approver=lambda request: "deny",
            observation_provider=provider,
        )

    def test_observation_is_present_for_model_but_absent_after_run(self) -> None:
        client = _RecordingClient(["结论：没问题"])
        agent = self._agent(client, lambda: "OBS-MARK 他人动态")
        agent.run("看一下")
        self.assertTrue(
            any("OBS-MARK" in str(item.get("content", "")) for item in client.seen[0])
        )
        self.assertFalse(
            any("OBS-MARK" in str(item.get("content", "")) for item in agent.messages),
            "观测块不该留在会话历史里",
        )

    def test_provider_failure_does_not_break_the_turn(self) -> None:
        def boom() -> str:
            raise RuntimeError("观测源坏了")

        client = _RecordingClient(["结论：照常完成"])
        agent = self._agent(client, boom)
        self.assertEqual(agent.run("看一下"), "结论：照常完成")
        self.assertEqual(len(client.seen), 1)


class InterjectionTests(DiscussionHarness):
    def test_per_agent_cap_and_persisted_queue(self) -> None:
        steps = [
            _json_turn("disagree", ["r1a"], interject="甲想插话一"),
            _json_turn("disagree", ["r1b"], interject="乙想插话一"),
            _json_turn("revise", ["r2a"], interject="甲想插话二"),
            _json_turn("revise", ["r2b"], interject="乙想插话二"),
            _json_turn("disagree", ["r3a"], interject="甲想插话三"),
            _json_turn("disagree", ["r3b"], interject="乙想插话三"),
            "汇总：分歧集中在落地节奏。",
        ]
        engine, _ = self._engine(steps)
        discussion = self._start(engine, max_rounds=3)

        self.assertEqual(len(discussion.interjections), 6)
        accepted = [item for item in discussion.interjections if item["accepted"]]
        self.assertEqual(len(accepted), 4, "每人最多受理 2 次")
        rejected = [item for item in discussion.interjections if not item["accepted"]]
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all(item["reason"] == "已达举手上限" for item in rejected))

        reloaded = DiscussionStore(self.ws).load(discussion.id)
        self.assertEqual(len(reloaded.interjections), 6, "举手队列必须逐 Turn 落盘")


class StalledPointRepeatTests(DiscussionHarness):
    def test_same_point_three_times_without_new_evidence_stalls(self) -> None:
        """立场在变、论点不变 → 旧规则看不出来，按「同一论点 ≥3 次」判定停滞。"""
        steps = [
            _json_turn("disagree", ["整体延后"]),
            _json_turn("disagree", ["整体延后"]),
            _json_turn("revise", ["整体延后"]),
            _json_turn("revise", ["整体延后"]),
            "汇总：未达成一致。",
        ]
        engine, _ = self._engine(steps)
        discussion = self._start(engine, max_rounds=3)
        self.assertEqual(discussion.termination_reason, "stalled")
        self.assertEqual(discussion.rounds(), 2)


class AbortedSettlementTests(DiscussionHarness):
    """执行线程异常退出后，记录不能永久停在 running。

    这类收尾以前完全缺失：线程一挂，界面就永远显示「进行中」，
    用户既拿不到结论，也没法 resume。
    """

    def test_settle_aborted_marks_running_as_interrupted(self) -> None:
        engine, _ = self._engine([])
        store = DiscussionStore(self.ws)
        store.save(
            Discussion(id="d-abort", topic="t", participants=["a"], moderator="m")
        )

        self.assertTrue(engine.settle_aborted("d-abort"))

        reloaded = store.load("d-abort")
        self.assertEqual(reloaded.state, "interrupted")
        self.assertEqual(reloaded.termination_reason, "interrupted")

    def test_settle_aborted_leaves_terminal_state_alone(self) -> None:
        engine, _ = self._engine([])
        store = DiscussionStore(self.ws)
        store.save(
            Discussion(
                id="d-done",
                topic="t",
                participants=["a"],
                moderator="m",
                state="stopped",
                termination_reason="user_stop",
            )
        )

        self.assertFalse(engine.settle_aborted("d-done"))
        self.assertEqual(store.load("d-done").termination_reason, "user_stop")

    def test_settle_aborted_ignores_missing_record(self) -> None:
        engine, _ = self._engine([])
        self.assertFalse(engine.settle_aborted("d-missing"))


class ConclusionPromptTests(unittest.TestCase):
    """结论出口（M14-E）：插入对话 / 下发任务共用同一个包装器。

    验收要求只有一条：结论正文必须带来源标注，且被 `wrap_untrusted` 包裹 ——
    讨论是模型产出，和网页、命令输出一样属于不可信文本，进上下文前必须隔离。
    """

    def _discussion(self, **overrides) -> Discussion:
        data = dict(
            id="d-e",
            topic="选一个实现方案",
            participants=["a", "b"],
            moderator="m",
            state="consensus",
            termination_reason="unanimous",
            final_answer="采用方案 A。",
            basis=["a: 结构更简单", "b: 风险可控"],
        )
        data.update(overrides)
        return Discussion(**data)

    def test_body_is_wrapped_with_source_label(self) -> None:
        text = conclusion_prompt(self._discussion())
        self.assertIn(f"{UNTRUSTED_BEGIN} source=discussion:d-e>>>", text)
        self.assertIn(f"<<<{UNTRUSTED_END}", text)
        self.assertIn("采用方案 A。", text)
        # 来源标注同时写在头部，界面上不看包裹标记也能认出这是讨论结论
        self.assertIn("多智能体讨论结论", text)
        self.assertIn("议题：选一个实现方案", text)
        self.assertIn("已达成一致", text)
        self.assertIn("全员一致", text)

    def test_insert_and_dispatch_differ_in_lead(self) -> None:
        insert = conclusion_prompt(self._discussion(), as_task=False)
        dispatch = conclusion_prompt(self._discussion(), as_task=True)
        self.assertIn("插入对话", insert)
        self.assertIn("请据此继续推进", dispatch)
        self.assertIn("审批", dispatch)
        # 两种出口的正文与包裹完全一致，只有引导语不同
        self.assertIn("采用方案 A。", insert)
        self.assertIn("采用方案 A。", dispatch)

    def test_without_final_answer_falls_back_to_basis(self) -> None:
        text = conclusion_prompt(
            self._discussion(
                state="no_consensus",
                termination_reason="max_rounds",
                final_answer="",
            )
        )
        self.assertIn("没有产出汇总结论", text)
        self.assertIn("a: 结构更简单", text)
        self.assertIn("未达成一致", text)
        self.assertIn("轮次用完", text)
        self.assertIn(f"{UNTRUSTED_BEGIN} source=discussion:d-e>>>", text)

    def test_degraded_summary_is_flagged(self) -> None:
        text = conclusion_prompt(self._discussion(summary_degraded=True))
        self.assertIn("主持人汇总失败", text)


if __name__ == "__main__":
    unittest.main()


class ConsensusRevisionTests(DiscussionHarness):
    def _confirmation(self, proposal, **extra):
        return _json_turn("agree", ["采用已有方案"], proposalId=proposal, claimType="judgment", **extra)

    def test_same_proposal_after_independent_round_reaches_consensus(self):
        engine, _ = self._engine([
            _json_turn("agree", ["方案 A"]), _json_turn("agree", ["方案 B"]),
            self._confirmation("fixed/r1/a"), self._confirmation("fixed/r1/a"), "汇总",
        ])
        result = self._start(engine, discussion_id="fixed", max_rounds=2)
        self.assertEqual(result.state, "consensus")
        self.assertEqual(len(result.turns), 4)

    def test_different_proposals_do_not_reach_consensus(self):
        engine, _ = self._engine([
            _json_turn("agree", ["方案 A"]), _json_turn("agree", ["方案 B"]),
            self._confirmation("fixed/r1/a"), self._confirmation("fixed/r1/b"), "汇总",
        ])
        self.assertEqual(self._start(engine, discussion_id="fixed", max_rounds=2).state, "no_consensus")

    def test_fact_without_evidence_blocks_consensus(self):
        engine, _ = self._engine([
            _json_turn("agree", ["A"]), _json_turn("agree", ["B"]),
            _json_turn("agree", ["事实"], proposalId="fixed/r1/a"),
            _json_turn("agree", ["事实"], proposalId="fixed/r1/a"), "汇总",
        ])
        self.assertEqual(self._start(engine, discussion_id="fixed", max_rounds=2).termination_reason, "unverified_basis")

    def test_user_constraints_reach_every_speaker(self):
        engine, _ = self._engine([self._confirmation("x"), self._confirmation("x")])
        discussion = Discussion(id="fixed", topic="test", participants=["a", "b"], moderator="m")
        engine._active = discussion
        engine.interject("必须兼容 Python 3.10")
        engine._run_turn(discussion, "a", 1)
        self.assertFalse(discussion.user_messages[0]["delivered"])
        engine._run_turn(discussion, "b", 1)
        self.assertEqual(discussion.user_messages[0]["deliveredTo"], ["a", "b"])
        self.assertTrue(discussion.user_messages[0]["delivered"])

    def test_resume_uses_deleted_profile_snapshot(self):
        engine, _ = self._engine([_json_turn("agree", ["A"])], should_stop=lambda: True)
        discussion = self._start(engine)
        resumed, _ = self._engine([_json_turn("agree", ["A"]), _json_turn("agree", ["B"]), "汇总"])
        resumed.profiles.clear()
        result = resumed.resume(discussion.id)
        self.assertEqual(result.state, "no_consensus")
        self.assertEqual(resumed.profiles["a"].name, "甲")

    def test_call_budget_ends_without_summary_request(self):
        from unittest.mock import patch
        engine, client = self._engine([_json_turn("agree", ["A"])])
        with patch("agent_core.agents.discussion.MAX_MODEL_CALLS", 1):
            result = self._start(engine)
        self.assertEqual(result.termination_reason, "call_budget")
        self.assertEqual(client.calls, 1)


class IssueRevisionTests(DiscussionHarness):
    def test_only_owner_can_resolve_objection_with_reason(self):
        from agent_core.agents.discussion import Turn
        discussion = Discussion(id="d", topic="t", participants=["a", "b"])
        discussion.turns = [
            Turn("d/r1/a", "a", 1, rebuttals=["缺少回滚"]),
            Turn("d/r2/b", "b", 2, changed_by=["已修复"], resolved_issues=["d/r1/a/issue1"]),
        ]
        self.assertEqual(discussion.issues()[0]["state"], "open")
        discussion.turns.append(Turn("d/r2/a", "a", 2, stance="agree"))
        self.assertEqual(discussion.issues()[0]["state"], "open")
        discussion.turns[-1].changed_by = ["已补充回滚设计"]
        discussion.turns[-1].resolved_issues = ["d/r1/a/issue1"]
        self.assertEqual(discussion.issues()[0]["state"], "resolved")

    def test_evidence_wrong_line_and_empty_quote_are_unverified(self):
        result = verify_evidence([
            Evidence("notes.md", 2, "采用方案 A"), Evidence("notes.md", 1, "")
        ], self.ws)
        self.assertFalse(any(item.verified for item in result))


class BudgetAndSummaryTests(DiscussionHarness):
    def test_zero_time_budget_stops_before_model_call(self):
        from unittest.mock import patch
        engine, client = self._engine([])
        with patch("agent_core.agents.discussion.DISCUSSION_TIMEOUT", 0):
            result = self._start(engine)
        self.assertEqual(result.termination_reason, "timeout")
        self.assertEqual(client.calls, 0)

    def test_moderator_receives_rule_and_objections(self):
        engine, client = self._engine([
            _json_turn("disagree", ["A"], rebuttals=["缺少回滚"]),
            _json_turn("agree", ["B"]), "汇总",
        ])
        captured = []
        original = client.chat
        def chat(messages, **kwargs):
            captured.append(str(messages))
            return original(messages, **kwargs)
        client.chat = chat
        result = self._start(engine)
        self.assertIn("no_consensus", captured[-1])
        self.assertIn("max_rounds", captured[-1])
        self.assertIn("缺少回滚", captured[-1])
        self.assertTrue(result.disagreements)


class ExtraProfileTests(DiscussionHarness):
    """M35-A：按议题识别的临时角色可注入，且只随快照还原。"""

    def _extra(self) -> list[AgentProfile]:
        return [
            AgentProfile(
                id="auto-1", name="限流算法", role="选择限流算法",
                system_prompt="你负责限流算法。",
            ),
            AgentProfile(
                id="auto-2", name="存储与并发", role="评估计数存储",
                system_prompt="你负责存储与并发。",
            ),
            AgentProfile(
                id="auto-host", name="主持人", role="归纳分歧并裁决",
                system_prompt="你负责主持。",
            ),
        ]

    def test_extra_profiles_can_speak_and_are_snapshotted(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["用令牌桶"]),
                _json_turn("agree", ["同意令牌桶"]),
                "结论：采用令牌桶。",
            ]
        )
        discussion = self._start(
            engine,
            participants=["auto-1", "auto-2"],
            moderator="auto-host",
            extra_profiles=self._extra(),
        )
        self.assertEqual(discussion.final_answer, "结论：采用令牌桶。")
        self.assertEqual([turn.agent_id for turn in discussion.turns], ["auto-1", "auto-2"])
        self.assertEqual(discussion.profile_snapshot["auto-1"]["name"], "限流算法")
        self.assertEqual(discussion.profile_snapshot["auto-host"]["name"], "主持人")

    def test_resume_restores_extra_profiles_from_snapshot(self) -> None:
        engine, _ = self._engine(
            [
                _json_turn("agree", ["用令牌桶"]),
                _json_turn("agree", ["同意令牌桶"]),
                "结论：采用令牌桶。",
            ]
        )
        discussion = self._start(
            engine,
            participants=["auto-1", "auto-2"],
            moderator="auto-host",
            extra_profiles=self._extra(),
        )
        store = DiscussionStore(self.ws)
        record = store.load(discussion.id)
        record.state = "interrupted"
        record.termination_reason = "interrupted"
        store.save(record)

        # 新引擎的档案库里没有任何 auto-*：只能靠快照还原。
        resumed = DiscussionEngine(
            self._config(), [], ScriptedClient([_json_turn("agree", ["补充"])])
        )
        resumed.resume(discussion.id)
        self.assertEqual(resumed.profiles["auto-1"].name, "限流算法")
        self.assertEqual(resumed.profiles["auto-host"].role, "归纳分歧并裁决")

    def test_seed_helper_is_gone(self) -> None:
        """默认三角色不再播种：连辅助函数都不再导出。"""
        import agent_core.agents.store as store_module

        self.assertFalse(hasattr(store_module, "seed_default_profiles"))
        self.assertEqual(default_store_path(self.ws).name, "agents.json")
        self.assertFalse(default_store_path(self.ws).exists())


class ContextPackTests(DiscussionHarness):
    """M31-B：共同事实包与 evidenceId。"""

    def test_builds_items_with_stable_ids(self):
        pack = build_context_pack(self.ws, "采用方案 A")
        self.assertTrue(pack.items)
        self.assertIn("notes.md", [item.path for item in pack.items])
        first = pack.items[0]
        self.assertTrue(first.evidence_id.startswith("ev-"))
        again = build_context_pack(self.ws, "采用方案 A")
        self.assertEqual(
            [item.evidence_id for item in pack.items],
            [item.evidence_id for item in again.items],
        )
        self.assertIn("共同事实包", pack.render())

    def test_attachment_escape_is_rejected(self):
        outside = self.ws.parent / "secret.txt"
        outside.write_text("绝不能带进事实包\n", encoding="utf-8")
        pack = build_context_pack(self.ws, "secret", ["../secret.txt"])
        self.assertFalse(any("secret" in item.path for item in pack.items))

    def test_unknown_evidence_id_is_unverified(self):
        pack = build_context_pack(self.ws, "采用方案 A")
        resolved, unknown = resolve_evidence_ids(["ev-nope"], pack)
        self.assertEqual(unknown, ["ev-nope"])
        self.assertFalse(resolved[0].verified)
        good = pack.items[0].evidence_id
        resolved, unknown = resolve_evidence_ids([good], pack)
        self.assertEqual(unknown, [])
        self.assertTrue(resolved[0].verified)


class StructuredTurnTests(DiscussionHarness):
    """M31-C：claim / reasoning / evidenceIds / confidence。"""

    def test_parse_new_fields(self):
        parsed = parse_turn(
            _json_turn(
                "agree",
                ["采用 A"],
                claim="采用方案 A",
                reasoning=["改动小", "可回滚"],
                evidenceIds=["ev-12345678"],
                confidence=0.83,
            )
        )
        self.assertEqual(parsed.claim, "采用方案 A")
        self.assertEqual(parsed.reasoning, ["改动小", "可回滚"])
        self.assertEqual(parsed.evidence_ids, ["ev-12345678"])
        self.assertAlmostEqual(parsed.confidence, 0.83)

    def test_fact_claim_without_evidence_is_unsupported(self):
        engine, _ = self._engine(
            [
                _json_turn("agree", ["直接上线"], claim="直接上线", confidence=0.9),
                _json_turn("agree", ["同意"], claim="同意", confidence=0.8),
                "汇总",
            ]
        )
        discussion = self._start(engine)
        self.assertTrue(discussion.turns[0].unsupported)
        self.assertEqual(discussion.turns[0].claim, "直接上线")


class _ThreeAgentHarness(DiscussionHarness):
    def _engine3(self, steps, **config_overrides):
        client = ScriptedClient(steps)
        overrides = {"multi_agent_parallel_first_round": False}
        overrides.update(config_overrides)
        config = Config.load(
            self.ws,
            multi_agent_enabled=True,
            audit_enabled=False,
            **overrides,
        )
        profiles = [
            AgentProfile(id="a", name="甲", role="架构师", system_prompt="你关注结构。"),
            AgentProfile(id="b", name="乙", role="审查员", system_prompt="你关注风险。"),
            AgentProfile(id="c", name="丙", role="务实派", system_prompt="你关注落地。"),
            AgentProfile(id="m", name="主持", role="会议主持人", system_prompt="保持中立。"),
        ]
        return DiscussionEngine(config, profiles, client), client

    def _start3(self, engine, **overrides):
        params = dict(
            topic="选一个实现方案",
            participants=["a", "b", "c"],
            moderator="m",
            max_rounds=2,
            discussion_id="d1",
        )
        params.update(overrides)
        return engine.start(**params)


class WeightedVoteTests(_ThreeAgentHarness):
    """M31-D：加权收敛产出 consensus / majority / no_consensus。"""

    def test_two_against_one_is_majority(self):
        engine, _ = self._engine3(
            [
                _json_turn("agree", ["A 方案"], claimType="judgment", confidence=0.9),
                _json_turn("agree", ["A 也行"], claimType="judgment", confidence=0.8),
                _json_turn("agree", ["C 方案"], claimType="judgment", confidence=0.5),
                _json_turn(
                    "agree", ["确认 A"], proposalId="d1/r1/a",
                    claimType="judgment", confidence=0.9,
                ),
                _json_turn(
                    "agree", ["同意 A"], proposalId="d1/r1/a",
                    claimType="judgment", confidence=0.8,
                ),
                _json_turn(
                    "agree", ["保留 C"], proposalId="d1/r1/c",
                    claimType="judgment", confidence=0.5,
                ),
                "最终结论：多数支持 A。",
            ]
        )
        discussion = self._start3(engine)
        self.assertEqual(discussion.state, "majority")
        self.assertEqual(discussion.termination_reason, "majority")
        self.assertEqual(discussion.vote["winner"], "d1/r1/a")
        self.assertGreaterEqual(discussion.vote["share"], 0.6)
        self.assertIsNotNone(discussion.decision)
        self.assertEqual(discussion.decision.state, "majority")
        self.assertTrue(discussion.decision.degraded)

    def test_evidence_weight_can_outvote_headcount(self):
        verified = [{"path": "notes.md", "line": 1, "quote": "关键结论：采用方案 A。"}]
        engine, _ = self._engine3(
            [
                _json_turn("agree", ["A 方案"], claimType="fact", confidence=0.2),
                _json_turn("agree", ["B 方案"], claimType="fact", confidence=0.2),
                _json_turn("agree", ["先验证"], claimType="fact", confidence=0.9),
                _json_turn(
                    "agree", ["仍选 A"], proposalId="d1/r1/a",
                    claimType="fact", confidence=0.2,
                ),
                _json_turn(
                    "agree", ["仍选 B"], proposalId="d1/r1/b",
                    claimType="fact", confidence=0.2,
                ),
                _json_turn(
                    "agree", ["按证据先验证"], proposalId="d1/r1/c",
                    claimType="fact", confidence=0.9, evidence=verified,
                ),
                "最终结论：按证据多数通过。",
            ]
        )
        discussion = self._start3(engine)
        self.assertEqual(discussion.state, "majority")
        self.assertEqual(discussion.vote["winner"], "d1/r1/c")
        self.assertGreater(discussion.vote["share"], 0.6)


class TargetedIssueTests(_ThreeAgentHarness):
    """M31-C：第 2 轮只追问 Top-2 未解决分歧。"""

    def test_second_round_prompt_contains_top_two_issues(self):
        engine, client = self._engine3(
            [
                _json_turn("disagree", ["甲说"], rebuttals=["风险一", "成本一"]),
                _json_turn("disagree", ["乙说"], rebuttals=["风险二", "成本二"]),
                _json_turn("disagree", ["丙说"], rebuttals=["风险三", "成本三"]),
                _json_turn("disagree", ["仍在"], rebuttals=["未解决"]),
                _json_turn("disagree", ["仍在"], rebuttals=["未解决"]),
                _json_turn("disagree", ["仍在"], rebuttals=["未解决"]),
                "汇总",
            ]
        )
        captured = []
        original = client.chat
        client.chat = lambda messages, **kw: (
            captured.append(json.dumps(messages, ensure_ascii=False))
            or original(messages, **kw)
        )
        discussion = self._start3(engine)
        self.assertEqual(len(discussion.targeted_issues), 2)
        targeted_prompts = [text for text in captured if "本轮定向质询" in text]
        self.assertEqual(len(targeted_prompts), 3)
        for text in targeted_prompts:
            for issue in discussion.targeted_issues:
                self.assertIn(issue["id"], text)


class InterjectionTargetTests(_ThreeAgentHarness):
    """M31-E：@名称 只投递给被点名者。"""

    def test_mention_only_delivers_to_target(self):
        engine, _ = self._engine3(
            [
                _json_turn("agree", ["甲说"]),
                _json_turn("agree", ["乙说"]),
                _json_turn("agree", ["丙说"]),
                "汇总",
            ]
        )

        def on_event(event):
            if event.get("type") == "turn.done":
                turn = event.get("turn")
                if turn is not None and turn.agent_id == "a":
                    engine.interject("@乙 请回答我")

        engine.on_event = on_event
        discussion = self._start3(engine, max_rounds=1)
        self.assertEqual(len(discussion.user_messages), 1)
        record = discussion.user_messages[0]
        self.assertEqual(record["targets"], ["b"])
        self.assertEqual(record["deliveredTo"], ["b"])
        self.assertTrue(record["delivered"])


class _BarrierClient:
    """三位参与者必须同时进入模型调用，否则 2 秒后闸门报错。"""

    supports_native_tools = True

    def __init__(self, expected: int) -> None:
        self.barrier = threading.Barrier(expected, timeout=2)
        self.calls = 0
        self.lock = threading.Lock()

    def chat(self, messages, tools=None, temperature=None):
        with self.lock:
            self.calls += 1
        self.barrier.wait()
        return ChatResponse(content=_json_turn("agree", ["并行发言"], claimType="judgment"))


class ParallelFirstRoundTests(_ThreeAgentHarness):
    """M31-C：≥3 位参与者时首轮并行（2 人仍串行）。"""

    def test_three_participants_run_in_parallel(self):
        client = _BarrierClient(3)
        config = Config.load(self.ws, multi_agent_enabled=True, audit_enabled=False)
        profiles = [
            AgentProfile(id="a", name="甲", role="架构师", system_prompt="你关注结构。"),
            AgentProfile(id="b", name="乙", role="审查员", system_prompt="你关注风险。"),
            AgentProfile(id="c", name="丙", role="务实派", system_prompt="你关注落地。"),
            AgentProfile(id="m", name="主持", role="会议主持人", system_prompt="保持中立。"),
        ]
        engine = DiscussionEngine(config, profiles, client)
        discussion = engine.start(
            topic="并行验证",
            participants=["a", "b", "c"],
            moderator="m",
            max_rounds=1,
            discussion_id="d2",
        )
        # 3 次发言 + 1 次主持人汇总
        self.assertGreaterEqual(client.calls, 3)
        self.assertTrue(all(turn.ok for turn in discussion.turns))
        self.assertEqual(len(discussion.turns), 3)


def _decision_text(conclusion: str, **extra: object) -> str:
    payload = {
        "conclusion": conclusion,
        "reasons": ["发言与证据支持该方案"],
        "disagreements": ["回滚未验证"],
        "todos": ["补充回滚测试"],
        "risks": ["回滚缺失"],
        "confidence": 0.55,
    }
    payload.update(extra)
    return "裁决如下。\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"


class SpeedControlTests(_ThreeAgentHarness):
    """M36：发言默认单次调用、第 2 轮也可并行。"""

    def test_new_multi_agent_defaults(self) -> None:
        config = Config.load(self.ws)
        self.assertEqual(config.multi_agent_turn_iterations, 1)
        self.assertTrue(config.multi_agent_parallel_rounds)

    def test_parallel_predicate_covers_later_rounds(self) -> None:
        engine, _ = self._engine([])
        self.assertTrue(engine._should_run_parallel(1, ["a", "b", "c"]))
        self.assertTrue(engine._should_run_parallel(2, ["a", "b", "c"]))
        # 2 人讨论始终串行
        self.assertFalse(engine._should_run_parallel(1, ["a", "b"]))
        self.assertFalse(engine._should_run_parallel(2, ["a", "b"]))

    def test_second_round_parallel_can_be_disabled(self) -> None:
        config = Config.load(
            self.ws,
            multi_agent_enabled=True,
            audit_enabled=False,
            multi_agent_parallel_rounds=False,
        )
        engine = DiscussionEngine(config, _profiles(), ScriptedClient([]))
        self.assertTrue(engine._should_run_parallel(1, ["a", "b", "c"]))
        self.assertFalse(engine._should_run_parallel(2, ["a", "b", "c"]))

    def test_second_round_uses_parallel_runner(self) -> None:
        engine, _ = self._engine3(
            [
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                _json_turn("agree", ["方案 A"], claimType="judgment"),
                "最终结论：达成一致。",
            ],
            multi_agent_parallel_first_round=True,
            multi_agent_parallel_rounds=True,
        )
        seen: list[int] = []
        original = engine._run_round_parallel

        def wrapped(discussion, round_no, order):
            seen.append(round_no)
            return original(discussion, round_no, order)

        engine._run_round_parallel = wrapped  # type: ignore[assignment]
        self._start3(engine)
        self.assertEqual(seen, [1, 2])

    def test_turn_iterations_default_and_clamped(self) -> None:
        engine, _ = self._engine([])
        self.assertEqual(engine._turn_iterations_limit(), 1)
        for raw, expected in ((9, 4), (0, 1), (2, 2)):
            config = Config.load(
                self.ws,
                multi_agent_enabled=True,
                audit_enabled=False,
                multi_agent_turn_iterations=raw,
            )
            other = DiscussionEngine(config, _profiles(), ScriptedClient([]))
            self.assertEqual(other._turn_iterations_limit(), expected)

    def test_turn_iterations_env_is_clamped(self) -> None:
        import os

        key = "VIBE_MULTI_AGENT_TURN_ITERATIONS"
        old = os.environ.get(key)
        try:
            os.environ[key] = "9"
            self.assertEqual(Config.load(self.ws).multi_agent_turn_iterations, 4)
            os.environ[key] = "0"
            self.assertEqual(Config.load(self.ws).multi_agent_turn_iterations, 1)
        finally:
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    def test_speaker_without_tools_when_single_call(self) -> None:
        from agent_core.agents.discussion import _speaker_system_prompt

        prompt = _speaker_system_prompt(
            _profiles()[0], str(self.ws), allow_tools=False
        )
        self.assertIn("不提供工具查证", prompt)
        self.assertNotIn("可以使用只读工具", prompt)


class ConvergenceRelaxTests(DiscussionHarness):
    """M36：未决 issue 不再阻断共识/多数，交给结论展示。"""

    def _confirmation(self, proposal: str, **extra):
        # 立场从 disagree 改为 agree 必须写 changedBy，否则按规则降级为 unknown。
        return _json_turn(
            "agree", ["采用已有方案"], proposalId=proposal,
            claimType="judgment", changedBy=["已补充回滚方案"], **extra,
        )

    def test_open_issue_does_not_block_consensus(self) -> None:
        engine, _ = self._engine([
            _json_turn("agree", ["方案 A"]),
            _json_turn("disagree", ["但缺少回滚"], rebuttals=["缺少回滚"]),
            self._confirmation("fixed/r1/a"),
            self._confirmation("fixed/r1/a"),
            "最终结论：达成一致。",
        ])
        result = self._start(engine, discussion_id="fixed", max_rounds=2)
        self.assertEqual(result.state, "consensus")
        self.assertEqual(result.termination_reason, "unanimous")
        self.assertEqual(result.issues()[0]["state"], "open")

    def test_open_issue_does_not_block_majority(self) -> None:
        verified = [{"path": "notes.md", "line": 1, "quote": "关键结论：采用方案 A。"}]
        engine, _ = self._engine([
            _json_turn("agree", ["方案 A"]),
            _json_turn("disagree", ["方案 B 更稳"], rebuttals=["缺少回滚"]),
            _json_turn(
                "agree", ["有据可依"], proposalId="fixed/r1/a",
                claimType="fact", evidence=verified,
            ),
            _json_turn(
                "disagree", ["仍然担心"], proposalId="fixed/r2/b",
                claimType="judgment",
            ),
            "最终结论：多数支持 A。",
        ])
        result = self._start(engine, discussion_id="fixed", max_rounds=2)
        self.assertEqual(result.state, "majority")
        self.assertEqual(result.termination_reason, "majority")
        self.assertTrue(any("回滚" in item for item in result.disagreements))


class EvidenceWeightTests(DiscussionHarness):
    def test_judgment_weight_is_reduced(self) -> None:
        from agent_core.agents.discussion import Turn

        judgment = Turn("t1", "a", 1, claim_type="judgment")
        unverified = Turn("t2", "a", 1, claim_type="fact")
        verified = Turn(
            "t3", "a", 1, claim_type="fact",
            evidence=[Evidence("notes.md", 1, "关键结论：采用方案 A。", verified=True)],
        )
        self.assertAlmostEqual(DiscussionEngine._evidence_factor(judgment), 0.6)
        self.assertAlmostEqual(DiscussionEngine._evidence_factor(unverified), 0.4)
        self.assertAlmostEqual(DiscussionEngine._evidence_factor(verified), 1.0)


class AdjudicationTests(DiscussionHarness):
    def test_no_consensus_is_adjudicated(self) -> None:
        engine, _ = self._engine([
            _json_turn("agree", ["采用方案 A"]),
            _json_turn("disagree", ["方案 B 更稳"], rebuttals=["缺少回滚"]),
            _decision_text("推荐采用方案 A，并补回滚测试"),
        ])
        result = self._start(engine, max_rounds=1)
        self.assertEqual(result.state, "no_consensus")
        self.assertIsNotNone(result.decision)
        self.assertIn("推荐采用方案 A", result.decision.conclusion)
        self.assertIn("裁决如下", result.final_answer)
        self.assertTrue(result.decision.risks)
        self.assertFalse(result.summary_degraded)

    def test_consensus_still_summarizes_not_adjudicates(self) -> None:
        engine, client = self._engine([
            _json_turn("agree", ["方案 A"]),
            _json_turn("agree", ["方案 B"]),
            _json_turn("agree", ["方案 A"], proposalId="fixed/r1/a", claimType="judgment"),
            _json_turn("agree", ["方案 A"], proposalId="fixed/r1/a", claimType="judgment"),
            _decision_text("达成一致：方案 A"),
        ])
        captured: list[str] = []
        original = client.chat

        def chat(messages, **kwargs):
            captured.append(str(messages))
            return original(messages, **kwargs)

        client.chat = chat  # type: ignore[assignment]
        result = self._start(engine, discussion_id="fixed", max_rounds=2)
        self.assertEqual(result.state, "consensus")
        self.assertNotIn("请以主持人身份裁决", captured[-1])
        self.assertIn("如实汇总", captured[-1])

    def test_finished_event_reports_elapsed_ms(self) -> None:
        events: list[dict] = []
        engine, _ = self._engine(
            [
                _json_turn("agree", ["方案 A"]),
                _json_turn("agree", ["同意"]),
                "最终结论：达成一致。",
            ],
            on_event=events.append,
        )
        self._start(engine)
        finished = [ev for ev in events if ev.get("type") == "discussion.finished"]
        self.assertTrue(finished)
        self.assertIn("elapsedMs", finished[-1])
        self.assertGreaterEqual(finished[-1]["elapsedMs"], 0)

