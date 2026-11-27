"""M35-A：按议题自动识别讨论角色（planner）的纯函数测试。"""

from __future__ import annotations

import json
import unittest

from agent_core.agents.planner import plan_roles
from agent_core.llm.base import ChatResponse


class FakeClient:
    def __init__(self, reply: str = "", *, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.calls: list[dict] = []

    def chat(self, messages, tools=None, temperature=None) -> ChatResponse:
        self.calls.append(
            {"messages": messages, "tools": tools, "temperature": temperature}
        )
        if self.error is not None:
            raise self.error
        return ChatResponse(content=self.reply)


def _model_plan(**overrides) -> str:
    payload = {
        "rationale": "限流需要算法、存储与回归三类任务",
        "participants": [
            {
                "name": "限流算法",
                "role": "选择限流算法",
                "focus": "令牌桶与滑动窗口的取舍",
                "systemPrompt": "你负责限流算法。",
            },
            {
                "name": "计数存储",
                "role": "评估计数存储",
                "focus": "存储成本与并发一致性",
                "systemPrompt": "你负责计数存储。",
            },
        ],
        "moderator": {
            "name": "主持人",
            "role": "归纳分歧并裁决",
            "focus": "给出可执行结论",
            "systemPrompt": "你负责主持。",
        },
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


class PlanWithModelTests(unittest.TestCase):
    def test_parses_model_plan_in_one_call(self) -> None:
        client = FakeClient(_model_plan())
        plan = plan_roles("给上传接口加限流", client)
        self.assertEqual(plan.source, "model")
        self.assertEqual([item.name for item in plan.participants], ["限流算法", "计数存储"])
        self.assertEqual(plan.moderator.name, "主持人")
        self.assertEqual(len(client.calls), 1)
        self.assertIsNone(client.calls[0]["tools"])
        self.assertEqual(client.calls[0]["temperature"], 0.2)
        # 提示词要求按议题识别，而不是套用固定三角色。
        system = client.calls[0]["messages"][0]["content"]
        self.assertIn("不要使用「架构师 / 务实派 / 质疑者」", system)

    def test_duplicate_names_get_suffix(self) -> None:
        raw = _model_plan()
        data = json.loads(raw)
        data["participants"][1]["name"] = data["participants"][0]["name"]
        plan = plan_roles("任意议题", FakeClient(json.dumps(data, ensure_ascii=False)))
        names = [item.name for item in plan.participants]
        self.assertEqual(names[0], "限流算法")
        self.assertEqual(names[1], "限流算法2")

    def test_model_name_collision_with_moderator_is_renamed(self) -> None:
        raw = _model_plan()
        data = json.loads(raw)
        data["moderator"]["name"] = data["participants"][0]["name"]
        plan = plan_roles("任意议题", FakeClient(json.dumps(data, ensure_ascii=False)))
        self.assertEqual(plan.moderator.name, "主持人")

    def test_too_many_participants_falls_back_to_rules(self) -> None:
        data = json.loads(_model_plan())
        data["participants"] = data["participants"] * 3  # 6 人，越界
        plan = plan_roles("接口性能太差", FakeClient(json.dumps(data, ensure_ascii=False)))
        self.assertEqual(plan.source, "rule")


class PlanFallbackTests(unittest.TestCase):
    def test_invalid_json_uses_rules(self) -> None:
        plan = plan_roles("接口太慢，吞吐上不去", FakeClient("不是 JSON"))
        self.assertEqual(plan.source, "rule")
        self.assertIn("性能与容量", [item.name for item in plan.participants])

    def test_client_error_uses_rules(self) -> None:
        client = FakeClient(error=RuntimeError("upstream down"))
        plan = plan_roles("权限模型和密钥管理", client)
        self.assertEqual(plan.source, "rule")
        self.assertIn("安全与权限", [item.name for item in plan.participants])

    def test_no_keyword_hits_fill_task_roles(self) -> None:
        plan = plan_roles("我们下一步做什么", FakeClient("", error=RuntimeError("x")))
        names = [item.name for item in plan.participants]
        self.assertGreaterEqual(len(names), 2)
        self.assertLessEqual(len(names), 3)
        self.assertFalse({"架构师", "务实派", "质疑者"} & set(names))

    def test_empty_topic_rejected(self) -> None:
        with self.assertRaises(ValueError):
            plan_roles("   ", FakeClient(_model_plan()))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
