"""本地审查引擎（R1）测试：diff 解析 / 规则 / 材料 / 模型输出校验 / 判决归并。

只验证 R1 的纯函数，不涉及 HTTP 端点与会话缓存（留给 R2/R4）。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core.review import (  # noqa: E402
    ModelReview,
    build_materials,
    build_review_messages,
    changed_paths,
    parse_diff,
    parse_model_output,
    reconcile_verdict,
    run_rules,
)


DIFF_BASIC = """\
diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,6 @@
 import os
+<<<<<<< HEAD
 x = 1
+=======
+y = 2
+>>>>>>> branch
"""


class DiffParseTests(unittest.TestCase):
    def test_added_lines_use_new_file_numbers(self) -> None:
        files = parse_diff(DIFF_BASIC)
        self.assertEqual(len(files), 1)
        item = files[0]
        self.assertEqual(item.path, "src/app.py")
        self.assertEqual([line.line for line in item.added], [2, 4, 5, 6])
        self.assertEqual(item.added[0].text, "<<<<<<< HEAD")
        self.assertEqual(item.hunks, [(1, 6)])

    def test_deleted_file_keeps_old_path(self) -> None:
        diff = (
            "diff --git a/gone.py b/gone.py\n"
            "deleted file mode 100644\n"
            "--- a/gone.py\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-x = 1\n"
            "-y = 2\n"
        )
        files = parse_diff(diff)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, "gone.py")
        self.assertTrue(files[0].is_deleted)
        self.assertEqual(files[0].added, [])

    def test_binary_and_mode_change_are_marked(self) -> None:
        diff = (
            "diff --git a/logo.png b/logo.png\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/logo.png and b/logo.png differ\n"
            "diff --git a/run.sh b/run.sh\n"
            "old mode 100644\n"
            "new mode 100755\n"
        )
        files = parse_diff(diff)
        self.assertTrue(files[0].is_binary)
        self.assertTrue(files[1].mode_change)

    def test_no_newline_marker_and_changed_paths(self) -> None:
        diff = (
            "diff --git a/a.txt b/a.txt\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "\\ No newline at end of file\n"
        )
        files = parse_diff(diff)
        self.assertTrue(files[0].no_newline_eof)
        self.assertEqual(changed_paths(diff), ["a.txt"])


class RuleTests(unittest.TestCase):
    def test_conflict_marker_only_reports_once(self) -> None:
        findings = run_rules(parse_diff(DIFF_BASIC), contents={"src/app.py": "x = 1\n"})
        conflicts = [f for f in findings if f.rule == "conflict-marker"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].severity, "critical")
        self.assertEqual(conflicts[0].line, 2)

    def test_deleted_lines_do_not_trigger_secret_rule(self) -> None:
        diff = (
            "diff --git a/config.py b/config.py\n"
            "--- a/config.py\n"
            "+++ b/config.py\n"
            "@@ -1,2 +1,1 @@\n"
            "-KEY = \"AKIA1234567890ABCDEF\"\n"
            "+KEY = os.environ[\"KEY\"]\n"
        )
        findings = run_rules(parse_diff(diff))
        self.assertFalse([f for f in findings if f.rule == "hardcoded-credential"])

    def test_secret_is_masked_in_finding(self) -> None:
        raw_secret = "AKIA1234567890ABCDEF"
        diff = (
            "diff --git a/config.py b/config.py\n"
            "--- /dev/null\n"
            "+++ b/config.py\n"
            "@@ -0,0 +1,1 @@\n"
            f"+KEY = \"{raw_secret}\"\n"
        )
        findings = run_rules(parse_diff(diff))
        secrets = [f for f in findings if f.rule == "hardcoded-credential"]
        self.assertEqual(len(secrets), 1)
        payload = json.dumps(secrets[0].to_dict(), ensure_ascii=False)
        self.assertNotIn(raw_secret, payload)
        self.assertIn("****", payload)

    def test_private_key_is_critical(self) -> None:
        diff = (
            "diff --git a/key.pem b/key.pem\n"
            "--- /dev/null\n"
            "+++ b/key.pem\n"
            "@@ -0,0 +1,1 @@\n"
            "+-----BEGIN RSA PRIVATE KEY-----\n"
        )
        findings = run_rules(parse_diff(diff))
        keys = [f for f in findings if f.rule == "private-key"]
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0].severity, "critical")

    def test_python_syntax_error_uses_ast(self) -> None:
        diff = (
            "diff --git a/bad.py b/bad.py\n"
            "--- a/bad.py\n"
            "+++ b/bad.py\n"
            "@@ -1 +1 @@\n"
            "-x = 1\n"
            "+def broken(:\n"
        )
        findings = run_rules(
            parse_diff(diff), contents={"bad.py": "def broken(:\n"}
        )
        syntax = [f for f in findings if f.rule == "syntax-error"]
        self.assertEqual(len(syntax), 1)
        self.assertEqual(syntax[0].severity, "critical")
        self.assertGreaterEqual(syntax[0].line, 1)

    def test_debug_todo_eof_and_large_change(self) -> None:
        added = "\n".join(f"+line_{index} = {index}" for index in range(501))
        diff = (
            "diff --git a/big.py b/big.py\n"
            "--- a/big.py\n"
            "+++ b/big.py\n"
            "@@ -0,0 +1,504 @@\n"
            f"{added}\n"
            "+breakpoint()\n"
            "+# TODO: remove\n"
            "+x = 1\n"
            "\\ No newline at end of file\n"
        )
        findings = run_rules(parse_diff(diff))
        rules = {item.rule for item in findings}
        self.assertIn("large-change", rules)
        self.assertIn("debug-leftover", rules)
        self.assertIn("todo-marker", rules)
        self.assertIn("no-newline-eof", rules)


class MaterialsTests(unittest.TestCase):
    def test_includes_diff_and_full_file(self) -> None:
        files = parse_diff(DIFF_BASIC)
        materials = build_materials(files, contents={"src/app.py": "import os\nx = 1\ny = 2\n"})
        self.assertIn("===== 文件：src/app.py =====", materials.text)
        self.assertIn("----- diff -----", materials.text)
        self.assertIn("----- 改动后文件内容 -----", materials.text)
        self.assertIn("import os", materials.text)
        self.assertEqual(materials.reviewed_paths, ["src/app.py"])
        self.assertFalse(materials.truncated)

    def test_max_files_marks_truncated(self) -> None:
        diff = DIFF_BASIC + DIFF_BASIC.replace("src/app.py", "src/other.py")
        materials = build_materials(parse_diff(diff), max_files=1)
        self.assertEqual(materials.reviewed_paths, ["src/app.py"])
        self.assertTrue(materials.truncated)
        self.assertEqual(materials.considered_files, 2)

    def test_large_file_falls_back_to_hunk_context(self) -> None:
        text = "\n".join(f"row_{index} = {index}" for index in range(1, 2001))
        materials = build_materials(
            parse_diff(DIFF_BASIC),
            contents={"src/app.py": text},
            per_file_limit=500,
        )
        self.assertIn("----- 改动附近上下文 -----", materials.text)
        self.assertIn("     1 |", materials.text)

    def test_prompt_wraps_materials_as_untrusted(self) -> None:
        materials = build_materials(parse_diff(DIFF_BASIC))
        messages = build_review_messages(materials, [])
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("UNTRUSTED_DATA", messages[1]["content"])
        self.assertIn("verdict", messages[0]["content"])


class ModelParseTests(unittest.TestCase):
    def _payload(self, **overrides: object) -> str:
        data = {
            "verdict": "request_changes",
            "confidence": 0.8,
            "summary": "存在空指针",
            "findings": [
                {
                    "severity": "major",
                    "category": "bug",
                    "path": "src/app.py",
                    "line": 3,
                    "endLine": 4,
                    "title": "可能空指针",
                    "detail": "x 可能为 None",
                    "suggestion": "增加判空",
                    "evidence": "x = 1",
                }
            ],
        }
        data.update(overrides)
        return json.dumps(data, ensure_ascii=False)

    def test_parses_fenced_json(self) -> None:
        review = parse_model_output(
            "```json\n" + self._payload() + "\n```",
            allowed_paths=["src/app.py"],
            line_limits={"src/app.py": 10},
        )
        self.assertEqual(review.verdict, "request_changes")
        self.assertEqual(len(review.findings), 1)
        self.assertEqual(review.findings[0].source, "model")
        self.assertEqual(review.findings[0].end_line, 4)

    def test_invalid_json_reports_error(self) -> None:
        review = parse_model_output("not json", allowed_paths=["a.py"])
        self.assertEqual(review.verdict, "")
        self.assertIn("JSON", review.error)

    def test_invalid_verdict_reports_error(self) -> None:
        review = parse_model_output(
            self._payload(verdict="looks good"), allowed_paths=["src/app.py"]
        )
        self.assertEqual(review.verdict, "")
        self.assertIn("枚举", review.error)

    def test_drops_out_of_scope_and_bad_findings(self) -> None:
        payload = self._payload(
            findings=[
                {
                    "severity": "critical",
                    "category": "bug",
                    "path": "../outside.py",
                    "line": 1,
                    "title": "越界路径",
                },
                {
                    "severity": "critical",
                    "category": "bug",
                    "path": "src/app.py",
                    "line": 99,
                    "title": "越界行号",
                },
                {
                    "severity": "unexpected",
                    "category": "unexpected",
                    "path": "src/app.py",
                    "line": 2,
                    "title": "枚举非法",
                },
            ]
        )
        review = parse_model_output(
            payload,
            allowed_paths=["src/app.py"],
            line_limits={"src/app.py": 10},
        )
        self.assertEqual(len(review.findings), 1)
        self.assertEqual(review.findings[0].severity, "minor")
        self.assertEqual(review.findings[0].category, "maintainability")
        self.assertEqual(review.dropped, 2)

    def test_deduplicates_and_caps(self) -> None:
        item = {
            "severity": "minor",
            "category": "style",
            "path": "src/app.py",
            "line": 2,
            "title": "重复",
        }
        payload = self._payload(findings=[item, dict(item), dict(item, line=3)])
        review = parse_model_output(
            payload, allowed_paths=["src/app.py"], max_findings=1
        )
        self.assertEqual(len(review.findings), 1)
        self.assertGreaterEqual(review.dropped, 1)


class VerdictTests(unittest.TestCase):
    def test_rule_critical_forces_block_even_if_model_approves(self) -> None:
        files = parse_diff(DIFF_BASIC)
        rules = run_rules(files, contents={"src/app.py": "x = 1\n"})
        model = ModelReview(verdict="approve", confidence=0.95, summary="没问题")
        result = reconcile_verdict(rules, model)
        self.assertEqual(result.verdict, "block")
        self.assertFalse(result.needs_human)
        self.assertIn("block", " ".join(result.reasons))

    def test_model_major_requires_changes(self) -> None:
        model = ModelReview(
            verdict="approve",
            confidence=0.9,
            findings=[
                parse_model_output(
                    json.dumps(
                        {
                            "verdict": "approve",
                            "confidence": 0.9,
                            "findings": [
                                {
                                    "severity": "major",
                                    "category": "bug",
                                    "path": "a.py",
                                    "line": 1,
                                    "title": "逻辑错误",
                                }
                            ],
                        }
                    ),
                    allowed_paths=["a.py"],
                ).findings[0]
            ],
        )
        result = reconcile_verdict([], model)
        self.assertEqual(result.verdict, "request_changes")

    def test_minor_only_is_approve_with_comments(self) -> None:
        model = ModelReview(
            verdict="approve",
            confidence=0.9,
            findings=[
                parse_model_output(
                    json.dumps(
                        {
                            "verdict": "approve",
                            "confidence": 0.9,
                            "findings": [
                                {
                                    "severity": "minor",
                                    "category": "style",
                                    "path": "a.py",
                                    "line": 1,
                                    "title": "小问题",
                                }
                            ],
                        }
                    ),
                    allowed_paths=["a.py"],
                ).findings[0]
            ],
        )
        result = reconcile_verdict([], model)
        self.assertEqual(result.verdict, "approve_with_comments")

    def test_model_block_is_downgraded(self) -> None:
        result = reconcile_verdict([], ModelReview(verdict="block", confidence=0.9))
        self.assertEqual(result.verdict, "request_changes")
        self.assertIn("block", " ".join(result.reasons))

    def test_truncated_review_cannot_approve(self) -> None:
        result = reconcile_verdict(
            [], ModelReview(verdict="approve", confidence=0.9), truncated=True
        )
        self.assertEqual(result.verdict, "request_changes")
        self.assertTrue(result.needs_human)

    def test_low_confidence_needs_human(self) -> None:
        result = reconcile_verdict(
            [], ModelReview(verdict="approve", confidence=0.2)
        )
        self.assertEqual(result.verdict, "approve")
        self.assertTrue(result.needs_human)

    def test_rule_and_model_duplicate_is_merged(self) -> None:
        files = parse_diff(DIFF_BASIC)
        rules = run_rules(files, contents={"src/app.py": "x = 1\n"})
        model_finding = parse_model_output(
            json.dumps(
                {
                    "verdict": "request_changes",
                    "confidence": 0.9,
                    "findings": [
                        {
                            "severity": "critical",
                            "category": "bug",
                            "path": "src/app.py",
                            "line": 2,
                            "title": "重复的冲突标记",
                        }
                    ],
                }
            ),
            allowed_paths=["src/app.py"],
        ).findings
        result = reconcile_verdict(rules, ModelReview(verdict="request_changes", confidence=0.9, findings=model_finding))
        self.assertEqual(len([f for f in result.findings if f.line == 2]), 1)
        self.assertTrue(all(f.source == "rule" for f in result.findings if f.line == 2))


if __name__ == "__main__":
    unittest.main()
