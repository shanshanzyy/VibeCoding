"""Git 提交历史与提交详情（M21）测试。

覆盖：

1. **history**：倒序、分页（`hasMore` / `nextSkip`）、路径过滤、unborn 仓库、
   limit 夹紧、非法修订号；
2. **show**：元数据 / 文件清单 / 增删计数 / 补丁截断 / 重命名 / 未知提交；
3. **HTTP**：两个只读端点的分页参数校验、路径越界 403、未知提交 404；
4. **配置**：`git_history_limit` / `git_conflict_chars` / `git_commit_chars`
   的默认值与环境变量夹紧。

只读函数不写审计（ADR-006 的另一面：没有副作用就不该留痕）。
所有仓库在 `tempfile` 里现建；本机没装 git 时整组 skip。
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


@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class GitRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # 仓库放子目录，非仓库用例才能建在仓库之外（否则父目录链上仍有 .git）。
        self.repo = Path(self._tmp.name).resolve() / "repo"
        self.repo.mkdir()
        _init_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, text: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _commit_all(self, message: str) -> str:
        _git("add", "-A", cwd=self.repo)
        _git("commit", "-m", message, cwd=self.repo)
        return _git("rev-parse", "HEAD", cwd=self.repo).stdout.strip()

    def _three_commits(self) -> list[str]:
        self._write("a.txt", "v1\n")
        first = self._commit_all("one")
        self._write("b.txt", "b1\n")
        second = self._commit_all("two")
        self._write("a.txt", "v2\n")
        third = self._commit_all("three")
        return [third, second, first]  # 新 → 旧


# ======================================================================== history
class HistoryTests(GitRepoCase):
    def test_newest_first_shape(self) -> None:
        newest, _, _ = self._three_commits()
        data = gitinfo.history(self.repo, limit=10)
        self.assertTrue(data["available"])
        self.assertFalse(data["hasMore"])
        self.assertEqual(len(data["commits"]), 3)
        head = data["commits"][0]
        self.assertEqual(head["hash"], newest)
        self.assertEqual(head["short"], newest[:7])
        self.assertEqual(head["author"], "Test")
        self.assertEqual(head["email"], "t@example.com")
        self.assertEqual(head["subject"], "three")
        self.assertEqual(head["parents"], [_git("rev-parse", "HEAD~1", cwd=self.repo).stdout.strip()])
        self.assertIsInstance(head["refs"], list)

    def test_pagination_has_more_and_next_skip(self) -> None:
        self._three_commits()
        first = gitinfo.history(self.repo, limit=2, skip=0)
        self.assertEqual(len(first["commits"]), 2)
        self.assertTrue(first["hasMore"])
        self.assertEqual(first["nextSkip"], 2)

        second = gitinfo.history(self.repo, limit=2, skip=first["nextSkip"])
        self.assertEqual(len(second["commits"]), 1)
        self.assertFalse(second["hasMore"])
        self.assertEqual(second["nextSkip"], 3)
        self.assertEqual(second["commits"][0]["subject"], "one")

    def test_path_filter_only_returns_touching_commits(self) -> None:
        self._three_commits()
        data = gitinfo.history(self.repo, path="b.txt")
        self.assertEqual([c["subject"] for c in data["commits"]], ["two"])

    def test_unborn_repo_is_empty_with_reason(self) -> None:
        data = gitinfo.history(self.repo)
        self.assertTrue(data["available"])
        self.assertEqual(data["commits"], [])
        self.assertFalse(data["hasMore"])
        self.assertIn("没有任何提交", data["reason"])

    def test_limit_is_clamped_to_one_and_five_hundred(self) -> None:
        self._three_commits()
        # 0 视作「未指定」→ 默认 50；负数夹到 1；过大夹到 500。
        self.assertEqual(gitinfo.history(self.repo, limit=0)["limit"], 50)
        self.assertEqual(gitinfo.history(self.repo, limit=-5)["limit"], 1)
        self.assertEqual(gitinfo.history(self.repo, limit=9999)["limit"], 500)

    def test_invalid_ref_returns_reason_not_exception(self) -> None:
        self._three_commits()
        data = gitinfo.history(self.repo, ref="bad..ref")
        self.assertTrue(data["available"])
        self.assertEqual(data["commits"], [])
        self.assertIn("修订号非法", data["reason"])

    def test_non_repo_is_available_false(self) -> None:
        plain = Path(self._tmp.name).resolve() / "plain"
        plain.mkdir()
        self.assertFalse(gitinfo.history(plain)["available"])


# ======================================================================== show
class ShowTests(GitRepoCase):
    def test_metadata_files_counts_and_patch(self) -> None:
        self._write("a.txt", "a\n")
        self._write("b.txt", "b\n")
        oid = self._commit_all("feat: 两个文件\n\nbody line\n")
        data = gitinfo.show(self.repo, "HEAD")
        self.assertTrue(data["ok"], data.get("reason"))
        commit = data["commit"]
        self.assertEqual(commit["hash"], oid)
        self.assertEqual(commit["subject"], "feat: 两个文件")
        self.assertIn("body line", commit["body"])

        paths = {f["path"] for f in data["files"]}
        self.assertEqual(paths, {"a.txt", "b.txt"})
        self.assertTrue(all(f["status"] == "A" for f in data["files"]))
        self.assertGreaterEqual(data["added"], 2)
        self.assertIn("+a", data["patch"])
        self.assertIn("+b", data["patch"])
        self.assertFalse(data["truncated"])

    def test_rename_is_reported_with_old_path(self) -> None:
        self._write("old.txt", "x\n")
        self._commit_all("add old")
        _git("mv", "old.txt", "new.txt", cwd=self.repo)
        self._commit_all("rename")

        data = gitinfo.show(self.repo, "HEAD")
        self.assertTrue(data["ok"], data.get("reason"))
        self.assertEqual(len(data["files"]), 1)
        item = data["files"][0]
        self.assertEqual(item["status"], "R")
        self.assertEqual(item["oldPath"], "old.txt")
        self.assertEqual(item["path"], "new.txt")

    def test_unknown_ref_is_not_ok(self) -> None:
        self._write("a.txt", "v\n")
        self._commit_all("init")
        data = gitinfo.show(self.repo, "0" * 40)
        self.assertTrue(data["available"])
        self.assertFalse(data["ok"])
        self.assertTrue(data["reason"])

    def test_unborn_repo_is_not_ok(self) -> None:
        data = gitinfo.show(self.repo, "HEAD")
        self.assertFalse(data["ok"])
        self.assertIn("没有任何提交", data["reason"])

    def test_patch_is_truncated_by_budget(self) -> None:
        self._write("big.txt", "".join(f"line {i}\n" for i in range(2_000)))
        self._commit_all("big")
        data = gitinfo.show(self.repo, "HEAD", max_chars=4_096)
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["patch"]), 4_096)

    def test_non_repo_is_available_false(self) -> None:
        plain = Path(self._tmp.name).resolve() / "plain"
        plain.mkdir()
        self.assertFalse(gitinfo.show(plain, "HEAD")["available"])


# ======================================================================== HTTP
@unittest.skipIf(GIT is None, "本机没有 git，跳过 Git 集成用例")
class HistoryEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        self._saved_limit = os.environ.get("VIBE_GIT_HISTORY_LIMIT")
        os.environ["VIBE_SETTINGS"] = str(self.root / "settings.json")
        # 固定默认分页，避免开发机的环境变量让断言漂移
        os.environ["VIBE_GIT_HISTORY_LIMIT"] = "10"

        self.ws = self.root / "ws"
        self.ws.mkdir()
        _init_repo(self.ws)
        for index, message in enumerate(("one", "two", "three")):
            (self.ws / f"f{index}.txt").write_text(f"{message}\n", encoding="utf-8")
            _git("add", "-A", cwd=self.ws)
            _git("commit", "-m", message, cwd=self.ws)

        self._hosts: list[HostServer] = []
        self.host = self._build_host(self.ws)
        self.base = f"http://127.0.0.1:{self.host.port}"
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        for host in reversed(self._hosts):
            host.shutdown()
        for key, saved in (
            ("VIBE_SETTINGS", self._saved_settings),
            ("VIBE_GIT_HISTORY_LIMIT", self._saved_limit),
        ):
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved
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

    def test_log_default_and_pagination(self) -> None:
        status, body = self._call("/api/git/log")
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        self.assertEqual(body["limit"], 10)
        self.assertEqual(len(body["commits"]), 3)

        status, body = self._call("/api/git/log?limit=2&skip=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["commits"]), 2)
        self.assertTrue(body["hasMore"])
        self.assertEqual(body["nextSkip"], 2)

        status, body = self._call("/api/git/log?limit=2&skip=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["commits"]), 1)
        self.assertFalse(body["hasMore"])

    def test_log_rejects_bad_parameters(self) -> None:
        status, body = self._call("/api/git/log?limit=abc")
        self.assertEqual(status, 400)
        self.assertIn("limit", body["error"])

        status, body = self._call("/api/git/log?skip=-1")
        self.assertEqual(status, 400)
        self.assertIn("skip", body["error"])

        status, body = self._call("/api/git/log?ref=bad..ref")
        self.assertEqual(status, 400)
        self.assertIn("修订号非法", body["error"])

    def test_log_path_escape_is_forbidden(self) -> None:
        status, body = self._call("/api/git/log?path=../evil.txt")
        self.assertEqual(status, 403)
        self.assertIn("error", body)

    def test_show_ok_and_unknown(self) -> None:
        status, body = self._call("/api/git/show?ref=HEAD")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["commit"]["subject"], "three")
        self.assertTrue(body["files"])

        status, body = self._call(f"/api/git/show?ref={'0' * 40}")
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_show_rejects_invalid_ref(self) -> None:
        status, body = self._call("/api/git/show?ref=bad..ref")
        self.assertEqual(status, 400)
        self.assertIn("修订号非法", body["error"])

    def test_show_defaults_to_head_when_ref_missing(self) -> None:
        status, body = self._call("/api/git/show")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])


# ======================================================================== 配置
class ConfigGitLimitsTests(unittest.TestCase):
    KEYS = ("VIBE_GIT_HISTORY_LIMIT", "VIBE_GIT_CONFLICT_CHARS", "VIBE_GIT_COMMIT_CHARS")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir()
        self._saved = {key: os.environ.pop(key, None) for key in self.KEYS}
        self._saved_settings = os.environ.get("VIBE_SETTINGS")
        os.environ["VIBE_SETTINGS"] = str(Path(self._tmp.name) / "settings.json")

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._saved_settings is None:
            os.environ.pop("VIBE_SETTINGS", None)
        else:
            os.environ["VIBE_SETTINGS"] = self._saved_settings
        self._tmp.cleanup()

    def test_defaults(self) -> None:
        config = Config.load(self.ws)
        self.assertEqual(config.git_history_limit, 50)
        self.assertEqual(config.git_conflict_chars, 200_000)
        self.assertEqual(config.git_commit_chars, 400_000)

    def test_env_values_are_clamped(self) -> None:
        os.environ["VIBE_GIT_HISTORY_LIMIT"] = "9999"
        os.environ["VIBE_GIT_CONFLICT_CHARS"] = "1"
        os.environ["VIBE_GIT_COMMIT_CHARS"] = "9999999"
        config = Config.load(self.ws)
        self.assertEqual(config.git_history_limit, 500)
        self.assertEqual(config.git_conflict_chars, 4_096)
        self.assertEqual(config.git_commit_chars, 1_000_000)


if __name__ == "__main__":
    unittest.main()
