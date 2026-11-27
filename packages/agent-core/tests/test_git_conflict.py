"""Git 冲突解决（M21）测试：标记解析 / 逐块重组 / 只读详情 / HTTP 写路径。

三类断言：

1. **解析**：普通合并与 diff3；嵌套 / 孤立 / 未闭合一律拒绝，绝不猜；
2. **重组**：ours / theirs / both 逐块取舍；重组后仍有标记必须拒绝；
3. **写路径**：真仓库造一次合并冲突，服务端重读工作区文件重组 → 检查点 +
   暂存；手动「标记已解决」在还有标记时拒绝；路径越界被 PathGuard 拦下。

所有仓库都在 `tempfile` 里现建；本机没装 git 时整组 `skipTest`
（「降级后不失效」正是这条能力的验收点之一）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_core import gitinfo  # noqa: E402
from agent_core.config import Config  # noqa: E402
from agent_core.host.server import HostServer  # noqa: E402
from tests.test_agent_loop import FakeClient  # noqa: E402

GIT = shutil.which("git")


def _git(*args: str, cwd) -> subprocess.CompletedProcess:
    """测试自带的 git 脚手架（不走 gitinfo —— 免得用被测物搭测试台）。"""
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _init_repo(path: Path) -> None:
    _git("-c", "init.defaultBranch=main", "init", cwd=path)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "user.name", "Test", cwd=path)
    _git("config", "commit.gpgsign", "false", cwd=path)


def _read_audit(path) -> list[dict]:
    file = Path(path)
    if not file.exists():
        return []
    events: list[dict] = []
    for line in file.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def _make_conflict(
    repo: Path,
    *,
    base: str = "base\n",
    ours: str = "ours\n",
    theirs: str = "theirs\n",
    style: str = "merge",
) -> None:
    """在 repo 里造一次必然冲突的合并（main 与 other 改同一行）。"""
    _git("config", "merge.conflictStyle", style, cwd=repo)
    (repo / "a.txt").write_text(base, encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "base", cwd=repo)

    _git("checkout", "-q", "-b", "other", cwd=repo)
    (repo / "a.txt").write_text(theirs, encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "theirs", cwd=repo)

    _git("checkout", "-q", "main", cwd=repo)
    (repo / "a.txt").write_text(ours, encoding="utf-8")
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "ours", cwd=repo)

    proc = _git("merge", "other", cwd=repo)
    if proc.returncode == 0:
        raise AssertionError("预期合并冲突，但 git merge 成功了")


PLAIN = (
    "before\n"
    "<<<<<<< HEAD\n"
    "ours\n"
    "=======\n"
    "theirs\n"
    ">>>>>>> other\n"
    "after\n"
)

DIFF3 = (
    "before\n"
    "<<<<<<< HEAD\n"
    "ours\n"
    "||||||| base\n"
    "base\n"
    "=======\n"
    "theirs\n"
    ">>>>>>> other\n"
    "after\n"
)


# ======================================================================== 解析
class ParseConflictTests(unittest.TestCase):
    def test_plain_merge_single_block(self) -> None:
        parsed = gitinfo.parse_conflict_markers(PLAIN)
        self.assertTrue(parsed["ok"], parsed.get("reason"))
        self.assertEqual(parsed["markers"], 3)
        block = parsed["blocks"][0]
        self.assertEqual(block["ours"], "ours\n")
        self.assertEqual(block["theirs"], "theirs\n")
        self.assertEqual(block["oursLabel"], "HEAD")
        self.assertEqual(block["theirsLabel"], "other")
        self.assertFalse(block["hasBase"])
        self.assertEqual((block["startLine"], block["endLine"]), (2, 6))

    def test_diff3_keeps_base_section(self) -> None:
        parsed = gitinfo.parse_conflict_markers(DIFF3)
        self.assertTrue(parsed["ok"], parsed.get("reason"))
        self.assertEqual(parsed["markers"], 4)
        block = parsed["blocks"][0]
        self.assertTrue(block["hasBase"])
        self.assertEqual(block["base"], "base\n")
        self.assertEqual(block["baseLabel"], "base")

    def test_two_blocks_are_indexed_in_order(self) -> None:
        text = PLAIN.replace("after\n", PLAIN)
        parsed = gitinfo.parse_conflict_markers(text)
        self.assertTrue(parsed["ok"], parsed.get("reason"))
        self.assertEqual(len(parsed["blocks"]), 2)
        self.assertEqual(parsed["markers"], 6)
        self.assertEqual([b["index"] for b in parsed["blocks"]], [0, 1])

    def test_unclosed_block_is_rejected(self) -> None:
        parsed = gitinfo.parse_conflict_markers("<<<<<<< HEAD\nours\n=======\ntheirs\n")
        self.assertFalse(parsed["ok"])
        self.assertIn("未闭合", parsed["reason"])

    def test_orphan_marker_is_rejected(self) -> None:
        parsed = gitinfo.parse_conflict_markers("x\n=======\ny\n")
        self.assertFalse(parsed["ok"])
        self.assertIn("孤立", parsed["reason"])

    def test_nested_marker_is_rejected(self) -> None:
        text = "<<<<<<< HEAD\na\n<<<<<<< other\nb\n=======\nc\n>>>>>>> other\n"
        parsed = gitinfo.parse_conflict_markers(text)
        self.assertFalse(parsed["ok"])
        self.assertIn("嵌套", parsed["reason"])

    def test_markdown_eight_equals_is_not_a_separator(self) -> None:
        parsed = gitinfo.parse_conflict_markers("title\n========\nbody\n")
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["blocks"], [])
        self.assertEqual(parsed["markers"], 0)

    def test_markers_left_uses_hard_count_when_unparsable(self) -> None:
        # 结构残缺（缺分隔线）但有两处硬标记：保守计数必须拦住
        self.assertEqual(gitinfo.markers_left("<<<<<<< HEAD\nours\n>>>>>>> other\n"), 2)


# ======================================================================== 重组
class ResolveConflictTests(unittest.TestCase):
    def test_choose_ours_theirs_and_both(self) -> None:
        ours = gitinfo.resolve_conflict_text(PLAIN, ["ours"])
        self.assertTrue(ours["ok"], ours.get("reason"))
        self.assertEqual(ours["text"], "before\nours\nafter\n")
        self.assertEqual(ours["counts"], {"ours": 1, "theirs": 0, "both": 0})

        theirs = gitinfo.resolve_conflict_text(PLAIN, ["theirs"])
        self.assertEqual(theirs["text"], "before\ntheirs\nafter\n")

        both = gitinfo.resolve_conflict_text(PLAIN, ["both"])
        self.assertEqual(both["text"], "before\nours\ntheirs\nafter\n")

    def test_per_block_choices(self) -> None:
        text = PLAIN.replace("after\n", PLAIN)
        result = gitinfo.resolve_conflict_text(text, ["ours", "theirs"])
        self.assertTrue(result["ok"], result.get("reason"))
        self.assertEqual(result["blocks"], 2)
        self.assertEqual(result["counts"], {"ours": 1, "theirs": 1, "both": 0})
        self.assertEqual(result["text"].count(">>>>>>>"), 0)
        self.assertEqual(gitinfo.markers_left(result["text"]), 0)

    def test_bad_choices_shape_is_rejected(self) -> None:
        self.assertFalse(gitinfo.resolve_conflict_text(PLAIN, "ours")["ok"])
        self.assertIn("数组", gitinfo.resolve_conflict_text(PLAIN, "ours")["reason"])
        wrong_len = gitinfo.resolve_conflict_text(PLAIN, ["ours", "theirs"])
        self.assertFalse(wrong_len["ok"])
        self.assertIn("1 个选择", wrong_len["reason"])
        invalid = gitinfo.resolve_conflict_text(PLAIN, ["mine"])
        self.assertFalse(invalid["ok"])
        self.assertIn("非法", invalid["reason"])

    def test_unparsable_text_is_rejected(self) -> None:
        result = gitinfo.resolve_conflict_text("no markers here\n", ["ours"])
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["reason"])


# ======================================================================== 只读详情
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class ConflictDetailTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # 仓库放子目录：非仓库用例要在仓库**之外**建目录，否则 git 会沿父目录
        # 找到外层仓库，`available` 就不再是 False。
        self.repo = Path(self._tmp.name).resolve() / "repo"
        self.repo.mkdir()
        _init_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_non_repo_is_available_false(self) -> None:
        plain = Path(self._tmp.name).resolve() / "plain"
        plain.mkdir()
        detail = gitinfo.conflict_detail(plain, "a.txt")
        self.assertFalse(detail["available"])

    def test_file_not_in_conflict_is_not_solvable(self) -> None:
        (self.repo / "a.txt").write_text("v\n", encoding="utf-8")
        _git("add", "-A", cwd=self.repo)
        _git("commit", "-m", "init", cwd=self.repo)
        detail = gitinfo.conflict_detail(self.repo, "a.txt")
        self.assertTrue(detail["available"])
        self.assertFalse(detail["solvable"])
        self.assertIn("不在冲突状态", detail["reason"])

    def test_real_merge_conflict_is_solvable(self) -> None:
        _make_conflict(self.repo)
        detail = gitinfo.conflict_detail(self.repo, "a.txt")
        self.assertTrue(detail["available"])
        self.assertTrue(detail["solvable"], detail.get("reason"))
        self.assertEqual(detail["operation"], "merge")
        self.assertEqual(len(detail["blocks"]), 1)
        self.assertTrue(detail["stages"]["ours"])
        self.assertTrue(detail["stages"]["theirs"])
        self.assertFalse(detail["truncated"])

    def test_diff3_detail_exposes_base(self) -> None:
        _make_conflict(self.repo, style="diff3")
        detail = gitinfo.conflict_detail(self.repo, "a.txt")
        self.assertTrue(detail["solvable"], detail.get("reason"))
        self.assertTrue(detail["blocks"][0]["hasBase"])
        # 详情按原文件字节解码，行尾可能是 CRLF；比较前归一到 \n。
        self.assertEqual(detail["blocks"][0]["base"].replace("\r\n", "\n"), "base\n")

    def test_binary_content_is_not_solvable(self) -> None:
        _make_conflict(self.repo)
        (self.repo / "a.txt").write_bytes(b"abc\x00def")
        detail = gitinfo.conflict_detail(self.repo, "a.txt")
        self.assertFalse(detail["solvable"])
        self.assertTrue(detail.get("binary"))
        self.assertIn("二进制", detail["reason"])

    def test_non_utf8_content_is_not_solvable(self) -> None:
        _make_conflict(self.repo)
        (self.repo / "a.txt").write_bytes(b"abc\xff\xfe")
        detail = gitinfo.conflict_detail(self.repo, "a.txt")
        self.assertFalse(detail["solvable"])
        self.assertIn("UTF-8", detail["reason"])

    def test_large_file_is_truncated_but_solvable(self) -> None:
        _make_conflict(self.repo)
        path = self.repo / "a.txt"
        path.write_text(path.read_text(encoding="utf-8") + ("x" * 10_000), encoding="utf-8")
        detail = gitinfo.conflict_detail(self.repo, "a.txt", max_chars=4_096)
        self.assertTrue(detail["truncated"])
        self.assertEqual(detail["chars"], 4_096)
        self.assertTrue(detail["solvable"], detail.get("reason"))


# ======================================================================== HTTP
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class ConflictEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        os.environ["VIBE_SETTINGS"] = str(self.root / "settings.json")

        self.ws = self.root / "ws"
        self.ws.mkdir()
        _init_repo(self.ws)
        _make_conflict(self.ws)

        self._hosts: list[HostServer] = []
        self.host = self._build_host(self.ws)
        self.base = f"http://127.0.0.1:{self.host.port}"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        for host in reversed(self._hosts):
            host.shutdown()
        if self._saved_settings is None:
            os.environ.pop("VIBE_SETTINGS", None)
        else:
            os.environ["VIBE_SETTINGS"] = self._saved_settings
        self._tmp.cleanup()

    def _build_host(self, ws: Path) -> HostServer:
        config = Config.load(ws)
        host = HostServer(config, port=0, client=FakeClient([[("list_dir", {})], "好的。"]))
        host.start_background()
        self._hosts.append(host)
        return host

    def _call(self, path: str, *, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("X-Vibe-Token", self.host.guard.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def test_get_conflict_detail(self) -> None:
        status, body = self._call("/api/git/conflict?path=a.txt")
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        self.assertTrue(body["solvable"], body.get("reason"))
        self.assertEqual(len(body["blocks"]), 1)

    def test_get_conflict_rejects_empty_and_clean_paths(self) -> None:
        status, body = self._call("/api/git/conflict")
        self.assertEqual(status, 400)
        self.assertIn("path", body["error"])

        (self.ws / "clean.txt").write_text("ok\n", encoding="utf-8")
        status, body = self._call("/api/git/conflict?path=clean.txt")
        self.assertEqual(status, 400)
        self.assertIn("不在冲突状态", body["error"])

    def test_resolve_rewrites_stages_and_creates_checkpoint(self) -> None:
        status, body = self._call(
            "/api/git/conflict/resolve",
            method="POST",
            body={"path": "a.txt", "choices": ["theirs"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["blocks"], 1)
        self.assertEqual(body["counts"]["theirs"], 1)
        checkpoint_id = body.get("checkpointId")
        self.assertTrue(checkpoint_id)

        self.assertEqual((self.ws / "a.txt").read_text(encoding="utf-8"), "theirs\n")
        entries = {e["path"]: e for e in body["entries"]}
        self.assertFalse(entries["a.txt"].get("conflicted"))
        self.assertNotIn("<<<<<<<", (self.ws / "a.txt").read_text(encoding="utf-8"))

        # 覆盖前落下的检查点能完整找回冲突现场
        report = self.host.session.agent.checkpoints.restore(checkpoint_id)
        self.assertIn("a.txt", report.restored)
        self.assertIn("<<<<<<<", (self.ws / "a.txt").read_text(encoding="utf-8"))

    def test_resolve_records_audit_without_file_text(self) -> None:
        status, body = self._call(
            "/api/git/conflict/resolve",
            method="POST",
            body={"path": "a.txt", "choices": ["ours"]},
        )
        self.assertEqual(status, 200)
        events = [
            e
            for e in _read_audit(self.host.session.agent.config.audit_path)
            if e.get("event") == "git.conflict.resolve"
        ]
        self.assertTrue(events)
        last = events[-1]
        self.assertEqual(last["blocks"], 1)
        self.assertEqual(last["ours"], 1)
        self.assertEqual(last["checkpoint_id"], body["checkpointId"])
        self.assertIn("path_digest", last)
        self.assertNotIn("a.txt", json.dumps(last, ensure_ascii=False))

    def test_resolve_rejects_invalid_choices(self) -> None:
        status, body = self._call(
            "/api/git/conflict/resolve",
            method="POST",
            body={"path": "a.txt", "choices": ["mine"]},
        )
        self.assertEqual(status, 400)
        self.assertIn("非法", body["error"])

    def test_stage_refuses_while_markers_remain_then_succeeds(self) -> None:
        status, body = self._call(
            "/api/git/conflict/stage", method="POST", body={"path": "a.txt"}
        )
        self.assertEqual(status, 409)
        self.assertIn("冲突标记", body["error"])

        (self.ws / "a.txt").write_text("manual fix\n", encoding="utf-8")
        status, body = self._call(
            "/api/git/conflict/stage", method="POST", body={"path": "a.txt"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["markers"], 0)

    def test_write_paths_are_guarded(self) -> None:
        # GET 走读校验：越界 403
        status, body = self._call("/api/git/conflict?path=../evil.txt")
        self.assertEqual(status, 403)
        self.assertIn("error", body)

        # POST 走写校验：SandboxViolation 在写路径统一翻 400
        status, body = self._call(
            "/api/git/conflict/resolve",
            method="POST",
            body={"path": "../evil.txt", "choices": ["ours"]},
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

        status, body = self._call(
            "/api/git/conflict/stage", method="POST", body={"path": ".vibe/audit.jsonl"}
        )
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
