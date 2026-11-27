"""Generic dependency scheduler. Workers receive isolated, versioned inputs.

Only explicit user actions start execution or change a plan. Model output never
changes scheduler state directly. SQLite serializes durable state; one supervisor
owns each project and bounded worker threads own individual attempts.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import os
import shutil
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from typing import Any, Callable

from ..agents.store import write_text_atomic


class CollaborationError(ValueError):
    pass


_ID = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted", "blocked"}
#: 落盘冲突策略：fail 遇到同名不同内容就停；overwrite 覆盖；skip 保留现有文件。
APPLY_STRATEGIES = ("fail", "overwrite", "skip")
_APPLY_RECORD = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# 验收是独立的一次读产物 + 出结论，不占执行者的预算；否则执行者跑满时间后，
# 验收刚开始就被判超时，白干一场。窗口要覆盖端点单次调用的最坏耗时：当前端点
# 实测 40–160 秒，长上下文更久，120 秒会周期性假超时，所以给到 240 秒。
VERIFY_WINDOW = 240.0


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def local_file(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise CollaborationError("成果路径必须是相对路径")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or any(part in {".git", ".vibe"} for part in Path(name).parts):
        raise CollaborationError("成果路径越界或属于内部目录")
    return path


def _apply_strategy(value: str) -> str:
    strategy = str(value or "fail")
    if strategy not in APPLY_STRATEGIES:
        raise CollaborationError("冲突策略只能是 fail、overwrite 或 skip")
    return strategy


def _will_write(entry: dict, strategy: str) -> bool:
    """同一份内容不重复写；skip 策略下冲突文件保持原样。"""
    if entry["status"] == "new":
        return True
    return entry["status"] == "changed" and strategy == "overwrite"


def _summary(project: dict, archived: bool = False) -> dict:
    """列表投影：只保留渲染一行记录所需的字段，任务正文/验收/消息全部留在详情里。"""
    tasks = project.get("tasks") or []
    counts: dict[str, int] = {"total": len(tasks)}
    current = None
    last_error = ""
    for task in tasks:
        state = str(task.get("state", "pending"))
        counts[state] = counts.get(state, 0) + 1
        if state == "running" and current is None:
            current = {"id": task.get("id", ""), "role": task.get("role", ""), "state": state}
        if state == "failed" and not last_error:
            last_error = str(task.get("error", ""))[:300]
    return {
        "id": project.get("id", ""),
        "goal": str(project.get("goal", ""))[:120],
        "state": project.get("state", "draft"),
        "revision": int(project.get("revision", 1)),
        "requiresRevision": bool(project.get("requiresRevision", False)),
        "createdAt": project.get("createdAt"),
        "updatedAt": project.get("updatedAt") or project.get("createdAt"),
        "counts": counts,
        "current": current,
        "delivery": project.get("delivery"),
        "lastError": last_error,
        "archived": archived,
    }


# M32-C：结构化验收只支持这几种**只读**核验，全部针对隔离 attempt 目录内
# 已声明的交付物；不支持执行命令、访问网络或读取目录外文件。
CHECK_TYPES = {"file_exists", "file_min_bytes", "file_contains", "file_not_contains", "regex"}
MAX_CHECK_BYTES = 20 * 1024 * 1024
MAX_EVIDENCE_IDS = 12
_EVIDENCE_ID = re.compile(r"^ev-[A-Za-z0-9_-]{1,40}$")


def _clamp_attempts(value: Any) -> int:
    """总尝试次数上限 3；默认 1（不重试）。非法值一律回到 1。"""
    if isinstance(value, bool):
        return 1
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(3, number))


def _string_list(name: str, raw: Any) -> list[str]:
    if not isinstance(raw, list) or len(raw) > 32 or any(
            not isinstance(x, str) or not x or len(x) > 2000 for x in raw):
        raise CollaborationError(f"{name} 需为有界字符串数组")
    return list(dict.fromkeys(raw))


def _normalize_acceptance(raw: Any, outputs: list[str]) -> list[dict]:
    """字符串（旧计划）与对象（带可核验 check）两种形态可混用。"""
    if not isinstance(raw, list) or not raw or len(raw) > 32:
        raise CollaborationError("每个任务必须提供 1–32 条验收条件")
    allowed_paths = {Path(name).as_posix() for name in outputs}
    normalized = []
    for entry in raw:
        if isinstance(entry, str):
            text = entry.strip()
            check = None
        elif isinstance(entry, dict):
            text = str(entry.get("text", "") or "").strip()
            check = _normalize_check(entry.get("check"), allowed_paths)
        else:
            raise CollaborationError("验收条件必须是字符串或 {text, check} 对象")
        if not text or len(text) > 2000:
            raise CollaborationError("验收条件需为 1–2000 字")
        normalized.append({"text": text, "check": check})
    return normalized


def _normalize_check(raw: Any, allowed_paths: set[str]) -> dict | None:
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise CollaborationError("check 需为对象")
    kind = raw.get("type")
    if kind not in CHECK_TYPES:
        raise CollaborationError(f"不支持的核验类型：{kind!r}")
    path = raw.get("path")
    if not isinstance(path, str) or not path.strip() or len(path) > 500:
        raise CollaborationError("check.path 需为 1–500 字的相对路径")
    path = path.strip()
    if Path(path).as_posix() not in allowed_paths:
        raise CollaborationError(f"核验路径必须是该任务声明的交付物：{path}")
    check = {"type": kind, "path": path}
    if kind == "file_min_bytes":
        size = raw.get("bytes")
        if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_CHECK_BYTES:
            raise CollaborationError("file_min_bytes.bytes 需为 0–20 MB 的整数")
        check["bytes"] = size
    elif kind in {"file_contains", "file_not_contains"}:
        text = raw.get("text")
        if not isinstance(text, str) or not text or len(text) > 2000:
            raise CollaborationError(f"{kind}.text 需为 1–2000 字")
        check["text"] = text
    elif kind == "regex":
        pattern = raw.get("pattern")
        if not isinstance(pattern, str) or not pattern or len(pattern) > 200:
            raise CollaborationError("regex.pattern 需为 1–200 字")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise CollaborationError(f"regex.pattern 无法编译：{exc}") from exc
        check["pattern"] = pattern
    return check


def _run_check(check: dict, root: Path) -> tuple[bool, str]:
    path = local_file(root, str(check.get("path", "")))
    kind = check.get("type")
    if kind == "file_exists":
        exists = path.is_file()
        return exists, "文件存在" if exists else "文件不存在"
    if not path.is_file():
        return False, "文件不存在"
    if kind == "file_min_bytes":
        size = path.stat().st_size
        need = int(check.get("bytes", 0))
        return size >= need, f"{size} 字节（要求 ≥ {need}）"
    text = path.read_text(encoding="utf-8", errors="replace")
    if kind == "file_contains":
        needle = str(check.get("text", ""))
        hit = needle in text
        return hit, "已包含要求片段" if hit else f"未包含：{needle[:80]}"
    if kind == "file_not_contains":
        needle = str(check.get("text", ""))
        hit = needle in text
        return not hit, "未出现禁止片段" if not hit else f"出现了禁止片段：{needle[:80]}"
    pattern = str(check.get("pattern", ""))
    hit = re.search(pattern, text) is not None
    return hit, "命中正则" if hit else f"未命中正则：{pattern[:80]}"


def normalize_check(raw: Any, allowed_paths: set[str] | None = None) -> dict | None:
    """公开薄包装（M35-D spec 复用）：归一结构化核验条件。

    与 `_normalize_check` 同一套校验；`allowed_paths` 为 None 时不限制交付物
    归属（spec 的验收可以指向工作区任意相对路径，越界由 `run_check` 的
    `local_file()` 再兜一层）。
    """
    if allowed_paths is not None:
        return _normalize_check(raw, allowed_paths)
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise CollaborationError("check 需为对象")
    path = raw.get("path")
    if not isinstance(path, str) or not path.strip():
        raise CollaborationError("check.path 需为工作区相对路径")
    rel = Path(path.strip())
    if rel.is_absolute() or ".." in rel.parts or any(
            part in {".git", ".vibe"} for part in rel.parts):
        raise CollaborationError("check.path 必须是工作区内相对路径，且不含 ..、.git、.vibe")
    return _normalize_check({**raw, "path": rel.as_posix()}, {rel.as_posix()})


def run_check(check: dict, root: Path) -> tuple[bool, str]:
    """公开薄包装（M35-D spec 复用）：执行一条只读核验。"""
    return _run_check(check, Path(root))


def run_local_checks(task: dict, directory: Path) -> dict:
    """在模型验收前做确定性核验；返回 {ok, checks}。

    只处理结构化条件；旧计划的纯字符串验收会被跳过（交给模型）。
    """
    root = Path(directory)
    results = []
    for entry in task.get("acceptance") or []:
        if not isinstance(entry, dict):
            continue
        check = entry.get("check")
        if not isinstance(check, dict) or not check.get("type"):
            continue
        try:
            ok, detail = _run_check(check, root)
        except (CollaborationError, OSError, ValueError) as exc:
            ok, detail = False, str(exc)
        results.append({"text": str(entry.get("text", ""))[:2000], "type": check.get("type", ""),
                        "path": str(check.get("path", "")), "ok": ok, "detail": detail[:500]})
    return {"ok": all(item["ok"] for item in results), "checks": results}


def check_failure_reason(result: dict) -> str:
    failures = [item for item in result.get("checks", []) if not item.get("ok")]
    detail = "；".join(f"{item['path']}：{item['detail']}" for item in failures) or "条件未通过"
    return ("本地核验未通过：" + detail)[:2000]


def _attach_meta(exc: Exception, task: dict) -> Exception:
    """把任务上的元数据挂到异常上，让调度线程在失败路径也能落进详情。"""
    for name in ("validation", "profileMissing", "evidenceMissing"):
        value = task.get(name)
        if value not in (None, ""):
            setattr(exc, name, value)
    return exc


def validate_plan(raw: Any, max_attempts: int = 1) -> list[dict]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 24:
        raise CollaborationError("计划需包含 1–24 个任务")
    limit = _clamp_attempts(max_attempts)
    tasks = []
    ids = set()
    outputs_by_path: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise CollaborationError("任务必须是对象")
        key = item.get("id", "")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in ids:
            raise CollaborationError("任务 ID 非法或重复")
        ids.add(key)
        goal = item.get("goal", "")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 12000:
            raise CollaborationError("任务目标不能为空，且最多 12000 字")
        # M32-A：可选绑定智能体档案；空串/缺省表示沿用自由文本角色。
        profile_id = item.get("profileId", "")
        if profile_id is None:
            profile_id = ""
        if not isinstance(profile_id, str):
            raise CollaborationError("profileId 需为字符串")
        profile_id = profile_id.strip()
        if profile_id and not _ID.fullmatch(profile_id):
            raise CollaborationError("profileId 非法")
        # M32-B：只能引用事实包里的 evidenceId；格式不对直接拒绝，未知 ID 由执行期剔除。
        evidence_raw = item.get("evidenceIds", [])
        if evidence_raw is None:
            evidence_raw = []
        if not isinstance(evidence_raw, list) or len(evidence_raw) > MAX_EVIDENCE_IDS or any(
                not isinstance(x, str) or not _EVIDENCE_ID.fullmatch(x) for x in evidence_raw):
            raise CollaborationError(f"evidenceIds 需为最多 {MAX_EVIDENCE_IDS} 个 ev- 标识")
        explicit = item.get("maxAttempts", limit)
        task = {"id": key, "goal": goal, "role": str(item.get("role", "执行者"))[:100],
                "profileId": profile_id, "profileName": str(item.get("profileName", "") or "")[:100],
                "dependsOn": _string_list("dependsOn", item.get("dependsOn", [])),
                "resources": _string_list("resources", item.get("resources", [])),
                "outputs": _string_list("outputs", item.get("outputs", [])),
                "acceptance": [], "evidenceIds": list(dict.fromkeys(evidence_raw)),
                "timeout": item.get("timeout", 360), "maxAttempts": min(_clamp_attempts(explicit), limit),
                "state": "pending", "attempt": 0, "artifacts": [], "error": "", "summary": ""}
        if key in task["dependsOn"]:
            raise CollaborationError(f"任务 {key} 不能依赖自身")
        if isinstance(task["timeout"], bool) or not isinstance(task["timeout"], int) or not 10 <= task["timeout"] <= 600:
            raise CollaborationError("任务超时需为 10–600 秒")
        for name in task["outputs"]:
            local_file(Path.cwd(), name)
            if Path(name).parts[0] == "inputs" or name == "result.json":
                raise CollaborationError("交付物不能覆盖输入或执行记录")
            marker = Path(name).as_posix()
            if marker in outputs_by_path:
                raise CollaborationError(f"交付物被多个任务重复声明：{name}")
            outputs_by_path[marker] = key
        task["acceptance"] = _normalize_acceptance(item.get("acceptance", []), task["outputs"])
        tasks.append(task)
    by_id = {t["id"]: t for t in tasks}
    visiting, done = set(), set()
    def visit(key):
        if key in visiting:
            raise CollaborationError("任务依赖存在循环")
        if key in done:
            return
        visiting.add(key)
        for dep in by_id[key]["dependsOn"]:
            if dep not in by_id:
                raise CollaborationError("任务依赖不存在")
            visit(dep)
        visiting.remove(key)
        done.add(key)
    for key in by_id:
        visit(key)
    return tasks


class CollaborationService:
    def __init__(self, workspace: Path, runner: Callable, *, emit=None, max_workers=4,
                 idle_timeout=300, hard_cap=600, retries=0, verify=None, audit=None,
                 retention_days=0, target=None):
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / ".vibe" / "collaborations"
        self.root.mkdir(parents=True, exist_ok=True)
        # 落盘目标（M35-A4）：记录、留底、审计恒在本机，**文件读写的落点**由
        # target 决定。默认本地实现；远端工作区由宿主注入 RemoteTarget。
        # 延迟导入：targets 反过来要借用本模块的 CollaborationError / local_file，
        # 模块级互相 import 会成环。
        if target is None:
            from .targets import LocalTarget

            target = LocalTarget(self.workspace)
        self.target = target
        self.runner = runner
        self.emit = emit or (lambda event: None)
        # 应用后的自动验证（P1）：由宿主注入「跑配置里的 verify 命令」的回调。
        # 协作服务只管调用与记录，不自己碰 subprocess —— 命令白名单、超时、
        # 环境清洗这些纪律留在宿主一处实现，避免两套安全边界。
        self.verify = verify
        # 审计（P1）：apply / rollback 是改盘动作，必须留痕。None = 不审计
        # （测试与嵌入式使用不强制装配）。
        self.audit = audit
        # M32-D：失败自动重试次数（0–3）。默认 0 保持 M31 行为，由宿主按
        # `collaboration_retries` 传入；总尝试次数 = 1 + retries。
        try:
            self.retries = 0 if isinstance(retries, bool) else max(0, min(3, int(retries)))
        except (TypeError, ValueError):
            self.retries = 0
        # M35-H1：应用记录保留期（天）。0 = 不清理，行为与改造前一致。
        try:
            self.retention_days = (
                0 if isinstance(retention_days, bool) else max(0, int(retention_days))
            )
        except (TypeError, ValueError):
            self.retention_days = 0
        self.max_workers = max(1, min(4, max_workers))
        # 卡死判定看「有没有进展」而不是「跑了多久」：慢模型一次调用本来就要
        # 60–160 秒，按总时长砍会把正常任务误杀。只要子智能体还在吐事件
        # （流式增量、工具调用、工具结果），就算活着；连续 idle_timeout 秒
        # 毫无动静才放弃。客户端不支持流式时整段调用没有任何事件，所以阈值
        # 必须高于单次调用的最坏耗时。hard_cap 是最后的护栏，防止靠零星事件
        # 无限续命（单任务上限 300 秒 + 验收 120 秒，600 秒足够覆盖）。
        self.idle_timeout = max(1.0, float(idle_timeout))
        self.hard_cap = max(self.idle_timeout, float(hard_cap))
        self._beat = {}
        # 正在进行的模型调用：静默的长调用没有任何增量事件，看起来和卡死一样，
        # 但它自己有客户端超时兜底，不能按 idle 提前砍（实测 300 秒无增量被误杀）。
        self._calls = {}
        self.lock = threading.RLock()
        self.closed = False
        self.active = {}
        self.db = sqlite3.connect(self.root / "projects.db", check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, request_id TEXT UNIQUE, "
            "body TEXT NOT NULL, updated_at REAL NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0)"
        )
        self._migrate()
        self.db.commit()
        for project in self.list():
            if project["state"] == "running":
                for task in project["tasks"]:
                    if task["state"] == "running":
                        task["state"] = "interrupted"
                project["state"] = "interrupted"
                self._save(project)

        # 清理失败不得影响服务可用：保留期到期清理是运维动作，不是启动前提。
        if self.retention_days > 0:
            try:
                self.purge_applied()
            except Exception:
                pass

    def _migrate(self):
        """老库就地补列：`updated_at` 用于排序/分页，`archived` 用于隐藏历史。

        列缺失时 ALTER 后按 body 里的 `updatedAt`/`createdAt` 回填一次，
        避免旧记录全部挤在 0 上、排序退化成随机。
        """
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(projects)")}
        if "updated_at" not in columns:
            self.db.execute("ALTER TABLE projects ADD COLUMN updated_at REAL NOT NULL DEFAULT 0")
        if "archived" not in columns:
            self.db.execute("ALTER TABLE projects ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        stale = self.db.execute("SELECT id, body FROM projects WHERE updated_at = 0").fetchall()
        for key, body in stale:
            try:
                stamp = json.loads(body).get("updatedAt") or json.loads(body).get("createdAt") or time.time()
            except (TypeError, ValueError):
                stamp = time.time()
            self.db.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (float(stamp), key))

    def _save(self, project):
        with self.lock:
            existing = self.db.execute("SELECT body FROM projects WHERE id=?", (project["id"],)).fetchone()
            if existing:
                saved = json.loads(existing[0])
                if len(saved.get("messages", [])) > len(project.get("messages", [])):
                    project["messages"] = saved["messages"]
                    project["requiresRevision"] = saved.get("requiresRevision", False)
            project["updatedAt"] = time.time()
            body = json.dumps(project, ensure_ascii=False)
            cursor = self.db.execute(
                "UPDATE projects SET request_id = ?, body = ?, updated_at = ? WHERE id = ?",
                (project["requestId"], body, project["updatedAt"], project["id"]),
            )
            if cursor.rowcount == 0:
                self.db.execute(
                    "INSERT INTO projects (id, request_id, body, updated_at, archived) VALUES (?, ?, ?, ?, 0)",
                    (project["id"], project["requestId"], body, project["updatedAt"]),
                )
            self.db.commit()

    def get(self, key):
        if not isinstance(key, str) or not _ID.fullmatch(key):
            raise CollaborationError("项目 ID 非法")
        with self.lock:
            row = self.db.execute("SELECT body FROM projects WHERE id=?", (key,)).fetchone()
        if not row:
            raise CollaborationError("协作项目不存在")
        return json.loads(row[0])

    def archived(self, key):
        """归档位存在表上而不是 body 里：详情接口据此决定按钮显示「归档」还是「取消归档」。"""
        with self.lock:
            row = self.db.execute("SELECT archived FROM projects WHERE id=?", (key,)).fetchone()
        if not row:
            raise CollaborationError("协作项目不存在")
        return bool(row[0])

    def list(self):
        """完整记录（内部用于恢复执行、测试与详情）；界面列表走 `summaries()`。"""
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT body FROM projects WHERE archived = 0 ORDER BY updated_at DESC, rowid DESC LIMIT 100")]

    def summaries(self, before=None, limit=30, archived=False):
        """列表专用的瘦身投影：不带任务正文、验收详情与消息历史。

        界面每 2.5 秒轮询一次，返回整份 body 会把几 MB 的 JSON 反复传一遍；
        这里只给渲染一行记录所需的字段，详情仍走 `get()`。
        """
        limit = max(1, min(100, int(limit)))
        sql = "SELECT body, archived FROM projects WHERE archived = ?"
        args: list = [1 if archived else 0]
        if before is not None:
            sql += " AND updated_at < ?"
            args.append(float(before))
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        rows = []
        with self.lock:
            for body, flag in self.db.execute(sql, args).fetchall():
                try:
                    project = json.loads(body)
                except ValueError:
                    continue
                rows.append(_summary(project, bool(flag)))
        return rows

    def create(self, goal, tasks, request_id, attachments=None, context_pack=None):
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 12000:
            raise CollaborationError("项目目标不能为空，且最多 12000 字")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
            raise CollaborationError("requestId 必填，最多 100 字")
        attachments = self._clean_attachments(attachments)
        tasks = validate_plan(tasks, 1 + self.retries)
        with self.lock:
            existing = self.db.execute("SELECT body FROM projects WHERE request_id=?", (request_id,)).fetchone()
            if existing:
                return json.loads(existing[0])
            project = {"id": uuid.uuid4().hex[:12], "requestId": request_id, "goal": goal,
                       "revision": 1, "state": "draft", "tasks": tasks, "messages": [],
                       "attachments": attachments, "createdAt": time.time()}
            if context_pack is not None:
                # M32-B：只落有界投影（条目/目录/统计），不落全文件正文。
                from ..agents.context_pack import ContextPack
                pack = ContextPack.from_dict(context_pack)
                if pack.items or pack.tree:
                    project["contextPack"] = pack.to_dict()
            self._save(project)
            return project

    @staticmethod
    def _clean_attachments(raw):
        """协作附件是用户上传文件的工作区相对路径。

        只接受 `file` 引用转来的路径，数量与长度都有界；真正的可读性检查放在
        `_attachment_path`（执行时），因为文件可能在创建后被删掉。
        """
        if raw in (None, "", []):
            return []
        if not isinstance(raw, list) or len(raw) > 20:
            raise CollaborationError("附件最多 20 个")
        cleaned = []
        for item in raw:
            value = item.get("value") if isinstance(item, dict) else item
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise CollaborationError("附件路径非法")
            if Path(value).is_absolute() or ".." in Path(value).parts:
                raise CollaborationError("附件路径越界")
            if value not in cleaned:
                cleaned.append(value)
        return cleaned

    def _attachment_path(self, rel):
        """把附件相对路径解析成可读文件；`.vibe` 里只放行 `uploads/`。"""
        parts = Path(rel).parts
        if parts and parts[0] == ".vibe" and not (len(parts) >= 3 and parts[1] == "uploads"):
            raise CollaborationError("附件路径越界或属于内部目录")
        path = (self.workspace / rel).resolve()
        if not path.is_relative_to(self.workspace.resolve()):
            raise CollaborationError("附件路径越界")
        if not path.is_file():
            raise CollaborationError(f"附件已不存在：{rel}")
        return path

    def revise(self, key, tasks, expected_revision):
        tasks = validate_plan(tasks, 1 + self.retries)
        with self.lock:
            project = self.get(key)
            if key in self.active or project["state"] == "running":
                raise CollaborationError("请先停止执行，再修订计划")
            if expected_revision != project["revision"]:
                raise CollaborationError("计划版本已变化，请刷新")
            project["history"] = project.get("history", []) + [{"revision": project["revision"], "tasks": project["tasks"]}]
            project.update(tasks=tasks, revision=project["revision"] + 1, state="draft", requiresRevision=False)
            self._save(project)
            return project

    def message(self, key, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise CollaborationError("消息需为 1–4000 字")
        with self.lock:
            project = self.get(key)
            if key in self.active:
                self.active[key][0].set()
            project["requiresRevision"] = True
            project["messages"].append({"text": text, "at": time.time()})
            project["messages"] = project["messages"][-100:]
            self._save(project)
        return project

    def start(self, key):
        with self.lock:
            if self.closed or self.active:
                raise CollaborationError("已有协作项目在执行，或会话已关闭")
            project = self.get(key)
            if project.get("requiresRevision"):
                raise CollaborationError("补充要求后请先保存计划修订，避免复用过期成果")
            if project["state"] not in {"draft", "interrupted", "cancelled", "failed", "blocked"}:
                raise CollaborationError("当前项目状态不允许执行")
            for task in project["tasks"]:
                if task["state"] != "succeeded":
                    task.update(state="pending", error="")
                else:
                    for artifact in task["artifacts"]:
                        path = self.root / artifact["path"]
                        if not path.is_file() or digest(path) != artifact["sha256"]:
                            raise CollaborationError("已完成成果发生变化，请修订计划后重新执行")
            stop = threading.Event()
            project["state"] = "running"
            self._save(project)
            thread = threading.Thread(target=self._run, args=(project, stop), daemon=True, name=f"collaboration-{key}")
            self.active[key] = (stop, thread)
            thread.start()
        return self.get(key)

    def artifact(self, key, task_id, name):
        project = self.get(key)
        task = next((item for item in project["tasks"] if item["id"] == task_id), None)
        if not task or task["state"] != "succeeded":
            raise CollaborationError("成果尚未通过验收")
        artifact = next((item for item in task["artifacts"] if item["name"] == name), None)
        if not artifact:
            raise CollaborationError("成果不存在")
        path = self.root / artifact["path"]
        if not path.resolve().is_relative_to(self.root.resolve()) or digest(path) != artifact["sha256"]:
            raise CollaborationError("成果已变化，请重新验收")
        return path, artifact

    def deliver(self, key, approve, check_write):
        with self.lock:
            project = self.get(key)
            if project["state"] != "succeeded" or project.get("requiresRevision"):
                raise CollaborationError("整场任务通过验收后才能交付")
            target = self.workspace / "collaboration-deliveries" / f"{key}-v{project['revision']}"
            check_write(target.relative_to(self.workspace).as_posix())
            check_write((target / "manifest.json").relative_to(self.workspace).as_posix())
            if target.exists():
                raise CollaborationError("该版本已交付，禁止覆盖")
            manifest = []
            for task in project["tasks"]:
                for item in task["artifacts"]:
                    path, artifact = self.artifact(key, task["id"], item["name"])
                    check_write((target / task["id"] / item["name"]).relative_to(self.workspace).as_posix())
                    manifest.append((task["id"], path, artifact))
        if not approve(project, manifest, target):
            raise CollaborationError("用户未批准交付")
        with self.lock:
            current = self.get(key)
            if current["revision"] != project["revision"] or current.get("requiresRevision") or current["state"] != "succeeded":
                raise CollaborationError("审批期间计划已变化")
            target.parent.mkdir(parents=True, exist_ok=True)
            stage = target.parent / (".staging-" + uuid.uuid4().hex)
            stage.mkdir()
            try:
                for task_id, source, artifact in manifest:
                    if digest(source) != artifact["sha256"]:
                        raise CollaborationError("审批期间成果已变化")
                    output = stage / task_id / artifact["name"]
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(source.read_bytes())
                    if digest(output) != artifact["sha256"]:
                        raise CollaborationError("交付复制校验失败")
                write_text_atomic(stage / "manifest.json", json.dumps(project, ensure_ascii=False))
                if target.exists():
                    raise CollaborationError("交付目录已存在")
                os.rename(stage, target)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
            current["delivery"] = str(target.relative_to(self.workspace))
            self._save(current)
        return {"ok": True, "path": current["delivery"]}

    # ------------------------------------------------------------ 应用到工作区
    def _apply_root(self, target):
        """落盘目录必须是工作区内的相对目录；空值表示工作区根。返回相对路径。"""
        _root, rel = self.target.resolve_dir(target)
        return rel

    def _apply_plan(self, key, target="", strategy="fail"):
        """算一遍「哪些文件会被写、各自是新增/相同/冲突」，不落任何盘。"""
        strategy = _apply_strategy(strategy)
        project = self.get(key)
        if project["state"] != "succeeded" or project.get("requiresRevision"):
            raise CollaborationError("整场任务通过验收后才能应用到工作区")
        rel = self._apply_root(target)
        entries = []
        for task in project["tasks"]:
            for item in task["artifacts"]:
                source, artifact = self.artifact(key, task["id"], item["name"])
                name = Path(str(item["name"])).as_posix()
                file_key = self.target.key_for(rel, name)
                if self.target.is_symlink(file_key):
                    raise CollaborationError(f"目标是符号链接，拒绝写入：{name}")
                exists = self.target.exists(file_key)
                if exists and self.target.is_dir(file_key):
                    raise CollaborationError(f"同名目标是目录，无法交付：{name}")
                if not exists:
                    status = "new"
                elif self.target.digest(file_key) == artifact["sha256"]:
                    status = "same"
                else:
                    status = "changed"
                entries.append({
                    "taskId": task["id"],
                    "name": name,
                    "path": self.target.record_path(file_key),
                    "status": status,
                    "bytes": artifact["bytes"],
                    "sha256": artifact["sha256"],
                })
        summary = {state: sum(1 for entry in entries if entry["status"] == state)
                   for state in ("new", "same", "changed")}
        summary["total"] = len(entries)
        return {
            "project": project, "target": rel, "strategy": strategy,
            "files": entries, "summary": summary,
            "blocked": strategy == "fail" and summary["changed"] > 0,
        }

    def preview_apply(self, key, target="", strategy="fail"):
        with self.lock:
            plan = self._apply_plan(key, target, strategy)
            return {name: plan[name] for name in ("target", "strategy", "files", "summary", "blocked")}

    def _restore_record(self, record):
        """按交付记录回滚：有备份的还原，新增的删除。调用方负责加锁。"""
        for entry in reversed(record.get("files", [])):
            key = self.target.key_of(entry["path"])
            backup = entry.get("backup")
            if backup:
                self.target.restore(key, self.root / backup)
            elif self.target.exists(key):
                self.target.delete(key)

    # 事件名写成字面量：治理面用 AST 扫描 `audit.record("…")` 判断「词表里的规则
    # 是否真有产出方」，变量形式会被判成死规则 / 未分类而静默不上传。
    def _audit_apply(self, **payload):
        """写 apply 审计但不让它影响主流程（审计失败不该让落盘结果变成错误）。"""
        if self.audit is None:
            return
        try:
            self.audit.record("collaboration.apply", **payload)
        except Exception:
            pass

    def _audit_rollback(self, **payload):
        """写 rollback 审计，纪律同上。"""
        if self.audit is None:
            return
        try:
            self.audit.record("collaboration.rollback", **payload)
        except Exception:
            pass

    def _audit_cleanup(self, **payload):
        """写应用记录清理审计（M35-H1）：只记条数与保留期，**不记路径**。"""
        if self.audit is None:
            return
        try:
            self.audit.record("collaboration.cleanup", **payload)
        except Exception:
            pass

    def purge_applied(self):
        """清理过期的应用记录与备份（M35-H1）。

        只碰 `.vibe/collaborations/applied/`：**审计日志永不删除**。
        保留期 0 = 不清理；仍被项目 `applied` 引用的记录不删（否则回滚入口
        会指向不存在的记录）；坏记录计入 skipped，不中断整批。
        """
        days = self.retention_days
        if days <= 0:
            return {"removed": 0, "skipped": 0, "retentionDays": 0, "disabled": True}
        cutoff = time.time() - days * 86400
        applied = self.root / "applied"
        if not applied.is_dir():
            self._audit_cleanup(records=0, skipped=0, retention_days=days)
            return {"removed": 0, "skipped": 0, "retentionDays": days,
                    "disabled": False}

        # 仍被项目引用的记录不能删：回滚按钮依赖这条记录。
        referenced = set()
        for project in self.list():
            current = project.get("applied") or {}
            if current.get("id"):
                referenced.add(str(current["id"]))

        removed = 0
        skipped = 0
        with self.lock:
            for path in applied.glob("*.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    skipped += 1
                    continue
                if not isinstance(record, dict):
                    skipped += 1
                    continue
                stem = path.stem
                if stem in referenced or record.get("status") not in (
                    "applied", "rolled-back"
                ):
                    skipped += 1
                    continue
                try:
                    stamp = float(record.get("at"))
                except (TypeError, ValueError):
                    skipped += 1
                    continue
                if stamp >= cutoff:
                    skipped += 1
                    continue
                try:
                    path.unlink()
                    backup = applied / stem
                    if backup.is_dir():
                        shutil.rmtree(backup)
                except OSError:
                    skipped += 1
                    continue
                removed += 1

        self._audit_cleanup(records=removed, skipped=skipped, retention_days=days)
        return {"removed": removed, "skipped": skipped, "retentionDays": days,
                "disabled": False}

    def _run_apply_verification(self):
        """跑一次应用后验证，返回结构化结果。

        验证失败**不自动回滚**：落盘已经成功，自动回滚会覆盖用户随后的人工
        修改，代价远大于把失败留在界面上。调用方负责把结果写进交付记录，
        让界面 / 审计都能看到「这次应用之后验证过没有、结果如何」。
        """
        if self.verify is None:
            return {"status": "skipped", "reason": "宿主未配置应用后自动验证"}
        try:
            result = self.verify()
        except Exception as exc:
            return {"status": "skipped", "reason": f"验证执行异常：{exc}"[:300]}
        if not isinstance(result, dict):
            return {"status": "skipped", "reason": "验证执行器返回了非对象结果"}
        return result

    def apply(self, key, target="", strategy="fail", approve=None, check_write=None):
        """把已验收成果应用到工作区：先审批，再备份，再原子逐文件写入，失败整体回滚。"""
        with self.lock:
            plan = self._apply_plan(key, target, strategy)
            if plan["blocked"]:
                self._audit_apply(project_id=key, strategy=plan["strategy"],
                            status="conflict", changed=plan["summary"]["changed"])
                raise CollaborationError("存在冲突文件；请选择覆盖（overwrite）或跳过（skip）后重试")
            pending = [item for item in plan["files"] if _will_write(item, plan["strategy"])]
            if check_write is not None:
                for item in pending:
                    check_write(item["path"])
        if not approve(plan["project"], plan["files"],
                       self.target.approval_root(plan["target"]), plan["strategy"]):
            self._audit_apply(project_id=key, strategy=plan["strategy"],
                        status="rejected", reason="用户未批准")
            raise CollaborationError("用户未批准应用到工作区")
        with self.lock:
            # 审批可能停留很久：重新算一遍，目标文件或项目版本变了就不写。
            plan = self._apply_plan(key, target, strategy)
            if plan["blocked"]:
                self._audit_apply(project_id=key, strategy=plan["strategy"],
                            status="conflict", reason="审批期间目标文件发生变化")
                raise CollaborationError("审批期间目标文件发生变化，请重新预览")
            record_id = f"{key}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            backup_root = self.root / "applied" / record_id
            record = {
                "id": record_id, "projectId": key, "target": plan["target"],
                "strategy": plan["strategy"], "at": time.time(), "status": "applying",
                "files": [],
            }
            for item in plan["files"]:
                if not _will_write(item, plan["strategy"]):
                    continue
                entry = dict(item, backup="")
                if item["status"] == "changed":
                    backup = backup_root / item["name"]
                    self.target.backup(self.target.key_of(item["path"]), backup)
                    entry["backup"] = backup.relative_to(self.root).as_posix()
                record["files"].append(entry)
            (self.root / "applied").mkdir(parents=True, exist_ok=True)
            record_path = self.root / "applied" / f"{record_id}.json"
            write_text_atomic(record_path, json.dumps(record, ensure_ascii=False))
            try:
                for entry in record["files"]:
                    source, artifact = self.artifact(key, entry["taskId"], entry["name"])
                    file_key = self.target.key_of(entry["path"])
                    self.target.copy_in(source, file_key)
                    if self.target.digest(file_key) != artifact["sha256"]:
                        raise CollaborationError("落盘校验失败：" + entry["name"])
            except Exception as exc:
                self._restore_record(record)
                record["status"] = "rolled-back"
                record["error"] = str(exc)[:300]
                write_text_atomic(record_path, json.dumps(record, ensure_ascii=False))
                self._audit_apply(project_id=key, record_id=record_id,
                            strategy=plan["strategy"], status="failed",
                            reason=str(exc)[:300])
                raise CollaborationError(f"应用失败，已回滚：{exc}") from exc
            record["status"] = "applied"
            write_text_atomic(record_path, json.dumps(record, ensure_ascii=False))
            current = self.get(key)
            current["applied"] = {
                "id": record_id, "target": plan["target"], "strategy": plan["strategy"],
                "at": record["at"], "count": len(record["files"]),
            }
            self._save(current)
        skipped = plan["summary"]["same"]
        if plan["strategy"] == "skip":
            skipped += plan["summary"]["changed"]
        # 验证在锁外跑：测试可能跑几十秒，不能卡住列表/详情/停止等所有协作请求。
        verification = None
        if record["files"]:
            verification = self._run_apply_verification()
            with self.lock:
                stored = json.loads(record_path.read_text(encoding="utf-8"))
                stored["verification"] = verification
                write_text_atomic(record_path, json.dumps(stored, ensure_ascii=False))
                current = self.get(key)
                if (current.get("applied") or {}).get("id") == record_id:
                    current["applied"]["verification"] = verification
                    self._save(current)
        self._audit_apply(
            project_id=key, record_id=record_id,
            target=plan["target"], strategy=plan["strategy"], status="applied",
            applied=len(record["files"]), skipped=skipped,
            verify_status=(verification or {}).get("status", "not-run"),
            verify_exit=(verification or {}).get("exitCode"),
        )
        return {"ok": True, "record": record_id, "target": plan["target"],
                "applied": len(record["files"]), "skipped": skipped,
                "verification": verification}

    def rollback(self, key, record_id, approve=None, check_write=None):
        """撤回一次应用；应用后文件被改过就拒绝，避免覆盖用户后续修改。"""
        if not isinstance(record_id, str) or not _APPLY_RECORD.fullmatch(record_id):
            raise CollaborationError("交付记录无效")
        record_path = self.root / "applied" / f"{record_id}.json"
        with self.lock:
            project = self.get(key)
            if not record_path.is_file():
                raise CollaborationError("交付记录不存在")
            record = json.loads(record_path.read_text(encoding="utf-8"))
            if record.get("projectId") != key:
                raise CollaborationError("交付记录不属于该项目")
            if record.get("status") != "applied" or record.get("rolledBackAt"):
                raise CollaborationError("该交付已回滚或未完成")
            changed = [
                entry["path"] for entry in record["files"]
                if not self.target.is_file(self.target.key_of(entry["path"]))
                or self.target.digest(self.target.key_of(entry["path"])) != entry["sha256"]
            ]
            if changed:
                self._audit_rollback(project_id=key, record_id=record_id,
                            status="blocked", files=len(changed))
                raise CollaborationError("应用后文件已被修改，拒绝回滚：" + "、".join(changed[:3]))
            if check_write is not None:
                for entry in record["files"]:
                    check_write(entry["path"])
        if not approve(project, record["files"],
                       self.target.approval_root(record["target"]), "rollback"):
            self._audit_rollback(project_id=key, record_id=record_id,
                        status="rejected", reason="用户未批准")
            raise CollaborationError("用户未批准回滚")
        with self.lock:
            record = json.loads(record_path.read_text(encoding="utf-8"))
            for entry in record["files"]:
                file_key = self.target.key_of(entry["path"])
                if not self.target.is_file(file_key) or self.target.digest(file_key) != entry["sha256"]:
                    self._audit_rollback(project_id=key, record_id=record_id,
                                status="conflict", reason="审批期间文件已被修改")
                    raise CollaborationError("审批期间文件已被修改，已取消回滚")
            self._restore_record(record)
            record["status"] = "rolled-back"
            record["rolledBackAt"] = time.time()
            write_text_atomic(record_path, json.dumps(record, ensure_ascii=False))
            current = self.get(key)
            if (current.get("applied") or {}).get("id") == record_id:
                current["applied"]["rolledBackAt"] = record["rolledBackAt"]
                self._save(current)
        self._audit_rollback(project_id=key, record_id=record_id,
                    status="rolled-back", files=len(record["files"]),
                    target=record.get("target", ""))
        return {"ok": True, "record": record_id, "rolledBackAt": record["rolledBackAt"]}

    def stop(self, key):
        with self.lock:
            if key not in self.active:
                raise CollaborationError("项目未在执行")
            self.active[key][0].set()
        return {"ok": True, "id": key}

    def archive(self, key, archived=True):
        """隐藏/恢复历史记录。

        只允许终态项目：执行中的记录归档会让调度器失去可见状态，必须先停止。
        归档不删除磁盘内容，交付目录与隔离产物都保留，随时可以恢复显示。
        """
        with self.lock:
            project = self.get(key)
            if key in self.active or project["state"] == "running":
                raise CollaborationError("执行中的协作不能归档，请先停止")
            self.db.execute("UPDATE projects SET archived = ? WHERE id = ?",
                            (1 if archived else 0, key))
            self.db.commit()
        return _summary(project, bool(archived))

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            entries = list(self.active.values())
            for stop, _ in entries:
                stop.set()
        def finish_close():
            for _, thread in entries:
                thread.join()
            with self.lock:
                self.db.close()
        if entries:
            threading.Thread(target=finish_close, daemon=True).start()
        else:
            self.db.close()

    def _event(self, project, task=None, retrying=False):
        try:
            payload = {"type": "collaboration.state", "projectId": project["id"],
                       "state": project["state"], "taskId": task["id"] if task else "",
                       "taskState": task["state"] if task else "", "revision": project["revision"]}
            if task:
                # M32：只追加元数据（第几次尝试、绑定档案、是否自动重试）。
                payload.update(attempt=int(task.get("attempt", 0)),
                               profileId=str(task.get("profileId", "")),
                               retrying=bool(retrying))
            self.emit(payload)
        except Exception:
            pass

    def touch(self, project_id, task_id):
        """子智能体每次有实质动作时打一次心跳，供卡死判定使用。"""
        if task_id:
            self._beat[(project_id, task_id)] = time.monotonic()

    def call_state(self, project_id, task_id, *, phase, timeout=0.0):
        """登记一次模型调用的起止。

        调用进行中时长静默是正常现象（慢端点首 token 就要几分钟），卡死判定
        要按「调用自身的超时 + 余量」放行，而不是按 idle_timeout 砍掉。
        """
        if not task_id:
            return
        key = (project_id, task_id)
        if phase == "start":
            self._calls[key] = (time.monotonic(), max(1.0, float(timeout or 0)))
        else:
            self._calls.pop(key, None)

    def _run(self, project, stop):
        running, resources = {}, set()
        pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="collaboration-worker")
        try:
            while True:
                by_id = {task["id"]: task for task in project["tasks"]}
                for task in project["tasks"]:
                    if stop.is_set() or len(running) >= self.max_workers:
                        break
                    if task["state"] != "pending":
                        continue
                    deps = [by_id[key] for key in task["dependsOn"]]
                    if any(dep["state"] in {"failed", "blocked", "cancelled"} for dep in deps):
                        task["state"] = "blocked"
                        continue
                    if not all(dep["state"] == "succeeded" for dep in deps) or resources.intersection(task["resources"]):
                        continue
                    task["state"] = "running"
                    task["attempt"] += 1
                    resources.update(task["resources"])
                    self._save(project)
                    self._event(project, task)
                    future = pool.submit(self._attempt, copy.deepcopy(project), copy.deepcopy(task), stop)
                    self._beat[(project["id"], task["id"])] = time.monotonic()
                    running[future] = (task, time.monotonic())
                if not running:
                    break
                completed, _ = wait(running, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in completed:
                    task, _ = running.pop(future)
                    self._calls.pop((project["id"], task["id"]), None)
                    resources.difference_update(task["resources"])
                    try:
                        result = future.result()
                        task.update(result)
                    except Exception as exc:
                        task.update(state="cancelled" if stop.is_set() else "failed", error=str(exc)[:2000])
                        # 失败路径也要保留核验明细 / 缺失标记（异常携带，见 _attach_meta）。
                        for name in ("validation", "profileMissing", "evidenceMissing"):
                            if hasattr(exc, name):
                                task[name] = getattr(exc, name)
                    self._save(project)
                    # M32-D：只有 failed 且还有尝试余量才回流 pending；停止信号下绝不重试。
                    if not self._retry(project, task, stop):
                        self._event(project, task)
                # 卡死兜底：模型调用没有可中断的取消点，卡住时线程不会自己返回。
                # 判据是「多久没有进展」而不是「总共跑了多久」—— 后者会把慢模型
                # 下正常推进的任务误杀（实测单次调用就要 60–160 秒）。
                for future, (task, started_at) in list(running.items()):
                    if stop.is_set():
                        continue
                    now = time.monotonic()
                    key = (project["id"], task["id"])
                    beat = self._beat.get(key, started_at)
                    call = self._calls.get(key)
                    if call:
                        # 调用进行中：时钟从调用开始算，阈值放宽到「调用自己的
                        # 超时 + 余量」。真卡住的调用会先由客户端超时抛错，轮不
                        # 到 watchdog 兜底。
                        idle_from, idle_limit = max(beat, call[0]), max(self.idle_timeout, call[1] + 60)
                    else:
                        idle_from, idle_limit = beat, self.idle_timeout
                    idle = now - idle_from
                    elapsed = now - started_at
                    # 上限跟着任务自己的预算走：任务可开到 600 秒，再加验收窗口，
                    # 固定的 600 秒硬护栏会把合法长任务提前砍掉。
                    cap = max(self.hard_cap, task["timeout"] + VERIFY_WINDOW + 120)
                    if idle <= idle_limit and elapsed <= cap:
                        continue
                    running.pop(future, None)
                    self._calls.pop(key, None)
                    future.cancel()
                    resources.difference_update(task["resources"])
                    reason = (f"连续 {int(idle)} 秒没有任何进展" if idle > idle_limit
                              else f"超过 {int(cap)} 秒上限")
                    task.update(state="failed", error=f"任务{reason}，已放弃本次执行")
                    self._save(project)
                    if not self._retry(project, task, stop):
                        self._event(project, task)
            for task in project["tasks"]:
                if task["state"] == "pending":
                    task["state"] = "cancelled" if stop.is_set() else "blocked"
            project["state"] = "cancelled" if stop.is_set() else ("succeeded" if all(t["state"] == "succeeded" for t in project["tasks"]) else "failed")
            self._save(project)
            self._event(project)
        except Exception as exc:
            project.update(state="interrupted", error=str(exc)[:2000])
            self._save(project)
        finally:
            # 不等待遗留线程：它们可能永远卡在模型调用里。
            pool.shutdown(wait=False, cancel_futures=True)
            with self.lock:
                self.active.pop(project["id"], None)

    def _retry(self, project, task, stop):
        """失败回流：把还能再试的 failed 任务放回 pending，并保留失败原因。"""
        if task.get("state") != "failed" or stop.is_set():
            return False
        if int(task.get("attempt", 0)) >= _clamp_attempts(task.get("maxAttempts", 1)):
            return False
        task["lastFailure"] = str(task.get("error", ""))[:2000]
        task["error"] = ""
        task["state"] = "pending"
        self._save(project)
        self._event(project, task, retrying=True)
        return True

    def _attempt(self, project, task, stop):
        directory = self.root / project["id"] / f"v{project['revision']}" / task["id"] / f"attempt-{task['attempt']}"
        directory.mkdir(parents=True, exist_ok=False)
        inputs = directory / "inputs"
        inputs.mkdir()
        dependencies = []
        for dep in project["tasks"]:
            if dep["id"] not in task["dependsOn"]:
                continue
            for artifact in dep["artifacts"]:
                source = self.root / artifact["path"]
                if digest(source) != artifact["sha256"]:
                    raise CollaborationError("依赖成果版本已变化")
                target = inputs / dep["id"] / artifact["name"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
                dependencies.append({"taskId": dep["id"], "path": str(target.relative_to(directory))})
        # 用户随任务上传的附件：复制进本次 attempt 的只读目录，子智能体可以直接
        # `read_file` 读；不引用源工作区路径，避免执行过程中原文件被改动。
        attachment_root = directory / "attachments"
        for rel in project.get("attachments", []):
            source = self._attachment_path(rel)
            if source.stat().st_size > 20 * 1024 * 1024:
                raise CollaborationError(f"附件超过 20 MB：{rel}")
            attachment_root.mkdir(exist_ok=True)
            target = attachment_root / source.name
            stem, suffix, index = target.stem, target.suffix, 1
            while target.exists():
                target = attachment_root / f"{stem}-{index}{suffix}"
                index += 1
            target.write_bytes(source.read_bytes())
        deadline = time.monotonic() + task["timeout"] + VERIFY_WINDOW

        def cancelled():
            # 硬预算，不续期：以前「有产出就再给一份预算」会让慢任务翻倍，
            # 用户看到的就是「跑了二十分钟还没完」。慢模型应该减任务量，不是拖时间。
            return stop.is_set() or time.monotonic() >= deadline

        result = self.runner(project, task, directory, dependencies, cancelled)
        if isinstance(result, dict):
            # 先把 runner 的元数据落到任务上：失败/重试时详情里仍能看到核验明细。
            for name in ("validation", "profileMissing", "evidenceMissing"):
                if name in result:
                    task[name] = result[name]
        if cancelled():
            raise CollaborationError("任务已停止或超时")
        # M32-C：采纳结果前再复核一次本地条件。runner 可能被替换或绕过预检，
        # 调度器自己必须再确认，否则「文件不存在」也会被当成通过。
        precheck = run_local_checks(task, directory)
        if not precheck["ok"]:
            task["validation"] = {"checks": precheck["checks"],
                                  "localChecks": precheck["checks"], "local": True}
            raise _attach_meta(CollaborationError(check_failure_reason(precheck)), task)
        if not isinstance(result, dict) or result.get("accepted") is not True:
            message = str(result.get("reason", "验收未通过")) if isinstance(result, dict) else "执行结果不合法"
            raise _attach_meta(CollaborationError(message), task)
        artifacts = []
        for name in task["outputs"]:
            path = local_file(directory, name)
            if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
                raise CollaborationError(f"交付物缺失或超过 20 MB：{name}")
            artifacts.append({"name": name, "path": str(path.relative_to(self.root)), "sha256": digest(path), "bytes": path.stat().st_size})
        summary = str(result.get("summary", ""))[:12000]
        write_text_atomic(directory / "result.json", json.dumps({"summary": summary, "artifacts": artifacts}, ensure_ascii=False))
        return {"state": "succeeded", "artifacts": artifacts, "summary": summary, "error": "",
                "validation": result.get("validation", ""),
                "profileMissing": bool(task.get("profileMissing", False)),
                "evidenceMissing": int(task.get("evidenceMissing", 0) or 0)}
