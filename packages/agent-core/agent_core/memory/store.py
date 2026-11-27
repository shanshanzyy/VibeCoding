"""跨会话记忆（P2-15）：本地 SQLite，纯标准库，零依赖。

## 定位

记忆是**用户本人**在 `~/.vibe/memories.db` 里维护的一小撮文本（用户级，
跨工作区可见）——「这个仓库用 pytest」「提交信息用中文」这类偏好。
它与会话库（`host/store.py`）分开：会话属于**某次对话**，记忆属于**这台机器上的用户**。

## 三条纪律

1. **写入必须经用户确认或审批**（ADR-008）。模型只能**提议**（`remember` 工具，
   `Risk.REVIEW` 恒人审），真正的落库发生在审批通过之后；界面里的「记住这条」
   则是用户本人的动作。**禁止静默自动学习**（那会把注入面变成持久后门）。
2. **注入一律 `wrap_untrusted`**。记忆是要进提示词的文本，天然是提示词注入面 ——
   检索结果由调用方（Agent）用不可信块包裹，这一层只负责「取出文本」。
3. **不引第三方依赖**。检索用词法打分（token 交集），不引 embedding。

## 损坏容忍

与会话库同范式：库文件被手工截断/损坏时，把它挪到一边重建，绝不让 host 起不来。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# 单条记忆上限。记忆是「偏好/约束」而不是知识库，写成小作文就是滥用。
MAX_TEXT_CHARS = 2000
# 标签个数与单个标签长度上限。
MAX_TAGS = 8
MAX_TAG_CHARS = 32
# 允许的作用域：user = 用户手工维护；agent = 模型经审批提议写入；
# project = 当前工作区专属（按工作区路径短哈希隔离，跨仓库不可见）。
# 其它值一律拒绝 —— 作用域是隔离边界，不能由调用方随意发明。
SCOPES = ("user", "agent", "project")
# 近似重复阈值：token Jaccard ≥ 0.85 视为同一条记忆，合并而不是新增。
SIMILAR_THRESHOLD = 0.85

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope         TEXT NOT NULL DEFAULT 'user',
    project       TEXT NOT NULL DEFAULT '',
    text          TEXT NOT NULL,
    tags          TEXT NOT NULL DEFAULT '',
    hits          INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    source_digest TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL DEFAULT '',
    project_name  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(id DESC);
"""

# 词法分词：英文/数字词 + 每个 CJK 字符。中文没空格，按字级别取交集足够
# 做「任务里提到 pytest」这类粗召回；不引分词库与 embedding（零依赖硬约束）。
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


class MemoryLimitExceeded(ValueError):
    """记忆条数达到上限。属于可预期的用户错误（页面 400），不是崩溃。"""


@dataclass(frozen=True)
class MemoryRecord:
    id: int
    scope: str
    text: str
    tags: tuple[str, ...]
    created_at: str
    source_digest: str
    # 工程作用域隔离键；project / agent 作用域绑定当前工作区，user 恒为空串。
    project: str = ""
    # 被检索注入的次数（只用于新近度排序之外的热度加权）。
    hits: int = 0
    # 最近一次写入/编辑时间（卡片上的「更新于 X」）。
    updated_at: str = ""
    # 可读工作区名（目录名），仅 project / agent 作用域有值。
    project_name: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope": self.scope,
            "text": self.text,
            "tags": list(self.tags),
            "createdAt": self.created_at,
            "sourceDigest": self.source_digest,
            "project": self.project,
            "hits": self.hits,
            "updatedAt": self.updated_at or self.created_at,
            "projectName": self.project_name,
        }


def default_memory_db_path() -> Path:
    """~/.vibe/memories.db（无库覆盖配置时的默认位置）。"""
    return Path.home() / ".vibe" / "memories.db"


def project_key_for(workspace: Path | str) -> str:
    """工作区路径的短哈希，用作 project 作用域的隔离键。

    大小写不敏感（Windows 路径），只暴露 12 位十六进制 —— 足够区分工作区，
    又不会把用户的绝对路径写进库或界面。
    """
    try:
        raw = str(Path(workspace).expanduser().resolve())
    except OSError:
        raw = str(workspace)
    return hashlib.sha1(raw.lower().encode("utf-8")).hexdigest()[:12]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _split_tags(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(part).strip() for part in raw]
    else:
        return ()
    tags: list[str] = []
    for item in items:
        if not item:
            continue
        item = item[:MAX_TAG_CHARS]
        if item not in tags:
            tags.append(item)
        if len(tags) >= MAX_TAGS:
            break
    return tuple(tags)


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(str(text or "").lower())


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _recency_bonus(created_at: str, now: datetime) -> float:
    """新近度加成：今天 1.0，30 天前约 0.5，越老越低但恒为正。"""
    try:
        created = datetime.fromisoformat(str(created_at))
    except ValueError:
        return 0.0
    days = max(0.0, (now - created).total_seconds() / 86400.0)
    return 1.0 / (1.0 + days / 30.0)


class MemoryStore:
    """SQLite 记忆库。线程安全（工作线程写、HTTP 线程读）。"""

    def __init__(
        self,
        path: Path | str,
        *,
        max_items: int = 200,
        project_key: str = "",
        project_name: str = "",
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_items = max(1, int(max_items))
        # 当前工作区的隔离键：影响 project / agent 作用域的写入与检索。
        # 空串 = 无工程上下文（CLI 测试 / 未传工作区），此时工程作用域
        # 仍然可读写，只是与另一个空键的库共享 —— 生产路径恒由 Agent 传入。
        self.project_key = str(project_key or "")
        # 可读工作区名（一般是目录名），写库时落到 project_name 列，
        # 管理面板用它替代裸哈希显示「无人机」这类卡片标题。
        self.project_name = str(project_name or "")
        self._lock = threading.RLock()
        self._recovered = False
        self._conn = self._open()

    def _open(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5)
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.commit()
            return conn
        except sqlite3.DatabaseError:
            # 库文件损坏：挪走重建，历史不救但服务保命（同 host/store.py）
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            stamp = time.strftime("%Y%m%d-%H%M%S")
            try:
                self.path.rename(self.path.with_name(f"{self.path.name}.corrupt-{stamp}"))
            except OSError:
                self.path.unlink(missing_ok=True)
            self._recovered = True
            conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5)
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.commit()
            return conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """老库补列（project / hits）。SQLite 的 ADD COLUMN 不会重写数据，成本极低。

        `CREATE TABLE IF NOT EXISTS` 不会给已存在的表补列，所以这里显式检测。
        索引放在补列之后建 —— 老库没有 project 列时，提前建会直接报错。
        """
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(memories)")}
        if "project" not in columns:
            conn.execute("ALTER TABLE memories ADD COLUMN project TEXT NOT NULL DEFAULT ''")
        if "hits" not in columns:
            conn.execute("ALTER TABLE memories ADD COLUMN hits INTEGER NOT NULL DEFAULT 0")
        if "updated_at" not in columns:
            conn.execute(
                "ALTER TABLE memories ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
            )
        if "project_name" not in columns:
            conn.execute(
                "ALTER TABLE memories ADD COLUMN project_name TEXT NOT NULL DEFAULT ''"
            )
        # 历史行回填：updated_at 为空时用 created_at 顶上（幂等，只跑一次就有值）。
        conn.execute(
            "UPDATE memories SET updated_at = created_at"
            " WHERE updated_at = '' AND created_at != ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_scope_project"
            " ON memories(scope, project)"
        )

    @property
    def recovered(self) -> bool:
        return self._recovered

    # ------------------------------------------------------------------ 写
    def _find_similar(
        self, scope: str, project: str, tokens: set[str]
    ) -> MemoryRecord | None:
        """同作用域（同工程）内找 token Jaccard ≥ 阈值的最相近记录。

        少于 3 个 token 的短句不做合并 ——「用中文」这类极短句的交集容易误判。
        """
        if len(tokens) < 3:
            return None
        rows = self._conn.execute(
            f"SELECT {self._COLS} FROM memories WHERE scope = ? AND project = ?",
            (scope, project),
        ).fetchall()
        best: MemoryRecord | None = None
        best_score = 0.0
        for row in rows:
            record = self._row(row)
            score = _jaccard(tokens, set(_tokens(record.text)))
            if score >= SIMILAR_THRESHOLD and score > best_score:
                best, best_score = record, score
        return best

    def add(
        self,
        text: str,
        *,
        tags: object = None,
        scope: str = "user",
        source_digest: str = "",
    ) -> MemoryRecord:
        """新增一条记忆。超过 max_items 抛 MemoryLimitExceeded（明确拒绝而非静默丢）。

        `scope="project"` 写入当前工作区的隔离键；近似重复（Jaccard ≥ 0.85）
        不新增，而是合并到既有记录（更新正文、标签取并集）—— 同一句偏好被
        反复记住时，库里只留一条。
        """
        body = str(text or "").strip()
        if not body:
            raise ValueError("记忆内容不能为空")
        if len(body) > MAX_TEXT_CHARS:
            raise ValueError(f"记忆过长（{len(body)} 字符，上限 {MAX_TEXT_CHARS}）")
        scope_norm = str(scope or "user").strip().lower()
        if scope_norm not in SCOPES:
            raise ValueError(f"作用域非法：{scope_norm!r}（仅 {'/'.join(SCOPES)}）")
        # agent 记忆归入当前工作区（Qoder 式「项目记忆」卡片），避免模型在 A 仓库
        # 提议的偏好被注入到 B 仓库；project 作用域同理。user 保持全局。
        project = self.project_key if scope_norm in ("project", "agent") else ""
        tag_tuple = _split_tags(tags)
        created = _now()
        body_tokens = set(_tokens(body))
        with self._lock:
            merged = self._find_similar(scope_norm, project, body_tokens)
            if merged is not None:
                keep_tags = tuple(
                    dict.fromkeys((*merged.tags, *tag_tuple))
                )[:MAX_TAGS]
                digest = str(source_digest or merged.source_digest)
                self._conn.execute(
                    "UPDATE memories SET text = ?, tags = ?, source_digest = ?,"
                    " updated_at = ? WHERE id = ?",
                    (body, ",".join(keep_tags), digest, created, merged.id),
                )
                self._conn.commit()
                return MemoryRecord(
                    id=merged.id,
                    scope=merged.scope,
                    text=body,
                    tags=keep_tags,
                    created_at=merged.created_at,
                    source_digest=digest,
                    project=merged.project,
                    hits=merged.hits,
                    updated_at=created,
                    project_name=merged.project_name,
                )
            count = self._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            if count >= self.max_items:
                raise MemoryLimitExceeded(
                    f"记忆条数已达上限（{self.max_items}）。请先删除一些再添加。"
                )
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO memories"
                " (scope, project, text, tags, created_at, source_digest,"
                " updated_at, project_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    scope_norm,
                    project,
                    body,
                    ",".join(tag_tuple),
                    created,
                    str(source_digest or ""),
                    created,
                    self.project_name,
                ),
            )
            mem_id = int(cur.lastrowid or 0)
            self._conn.commit()
        return MemoryRecord(
            id=mem_id,
            scope=scope_norm,
            text=body,
            tags=tag_tuple,
            created_at=created,
            source_digest=str(source_digest or ""),
            project=project,
            hits=0,
            updated_at=created,
            project_name=self.project_name,
        )

    def remove(self, mem_id: int) -> bool:
        """按 id 删除。返回是否真的删掉了一条。"""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM memories WHERE id = ?", (int(mem_id),))
            deleted = cur.rowcount > 0
            self._conn.commit()
        return deleted

    def update(
        self,
        mem_id: int,
        *,
        text: object = None,
        tags: object = None,
        scope: object = None,
    ) -> MemoryRecord | None:
        """编辑一条记忆（M35-E4）。不存在返回 ``None``。

        参数为 ``None`` 表示「保持原值」；文本沿用 `add()` 的长度校验，
        `scope` 只接受 `SCOPES` 里的值（作用域是隔离边界，不接受生造值）。
        """
        with self._lock:
            row = self._conn.execute(
                f"SELECT {self._COLS} FROM memories WHERE id = ?", (int(mem_id),)
            ).fetchone()
            if row is None:
                return None
            current = self._row(row)
            body = current.text if text is None else str(text or "").strip()
            if not body:
                raise ValueError("记忆内容不能为空")
            if len(body) > MAX_TEXT_CHARS:
                raise ValueError(f"记忆过长（{len(body)} 字符，上限 {MAX_TEXT_CHARS}）")
            tag_tuple = current.tags if tags is None else _split_tags(tags)
            new_scope = (
                current.scope
                if scope is None
                else str(scope or "").strip().lower()
            )
            if new_scope not in SCOPES:
                raise ValueError(
                    f"作用域非法：{new_scope!r}（仅 {'/'.join(SCOPES)}）"
                )
            # 切进 project / agent 时绑定当前工作区；切出（user）时清空隔离键。
            new_project = (
                (current.project or self.project_key)
                if new_scope in ("project", "agent")
                else ""
            )
            updated = _now()
            self._conn.execute(
                "UPDATE memories SET scope = ?, project = ?, text = ?, tags = ?,"
                " updated_at = ? WHERE id = ?",
                (
                    new_scope,
                    new_project,
                    body,
                    ",".join(tag_tuple),
                    updated,
                    int(mem_id),
                ),
            )
            self._conn.commit()
        return MemoryRecord(
            id=current.id,
            scope=new_scope,
            text=body,
            tags=tag_tuple,
            created_at=current.created_at,
            source_digest=current.source_digest,
            project=new_project,
            hits=current.hits,
            updated_at=updated,
            project_name=current.project_name,
        )

    # ------------------------------------------------------------------ 读
    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    def _row(self, row: tuple) -> MemoryRecord:
        mem_id, scope, text, tags, created, source, project, hits, updated, pname = row
        return MemoryRecord(
            id=int(mem_id),
            scope=str(scope),
            text=str(text),
            tags=tuple(t for t in str(tags).split(",") if t),
            created_at=str(created),
            source_digest=str(source),
            project=str(project or ""),
            hits=int(hits or 0),
            updated_at=str(updated or ""),
            project_name=str(pname or ""),
        )

    _COLS = (
        "id, scope, text, tags, created_at, source_digest, project, hits,"
        " updated_at, project_name"
    )

    def list(self, *, limit: int = 200, scope: str | None = None) -> list[MemoryRecord]:
        """按最近创建倒序返回；``scope`` 非空时只回该作用域（M35-E4）。

        ``project`` 是隔离边界：``scope="project"`` 只回**当前工作区**的记录；
        不传 ``scope``（「全部」视图）同样会挡掉其它工作区的 project 记录，
        否则界面会把别的仓库的偏好当成本仓库的偏好展示。
        """
        with self._lock:
            if scope:
                wanted = str(scope).strip().lower()
                # project / agent 同属工作区隔离边界，必须按 project_key 过滤。
                if wanted in ("project", "agent"):
                    rows = self._conn.execute(
                        f"SELECT {self._COLS} FROM memories"
                        " WHERE scope = ? AND project = ?"
                        " ORDER BY id DESC LIMIT ?",
                        (wanted, self.project_key, max(1, int(limit))),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        f"SELECT {self._COLS} FROM memories WHERE scope = ?"
                        " ORDER BY id DESC LIMIT ?",
                        (wanted, max(1, int(limit))),
                    ).fetchall()
            else:
                # 全局视图：user 全部可见 + 当前工作区的 project / agent。
                rows = self._conn.execute(
                    f"SELECT {self._COLS} FROM memories"
                    " WHERE scope = 'user'"
                    "    OR (scope IN ('project','agent') AND project = ?)"
                    " ORDER BY id DESC LIMIT ?",
                    (self.project_key, max(1, int(limit))),
                ).fetchall()
        return [self._row(row) for row in rows]

    def search(self, query: str, *, limit: int = 5) -> list[MemoryRecord]:
        """词法检索：词交集 + 标签加权 + 新近度 + 使用频次 + 作用域加成。

        - 只取 user / agent 与**当前工程**的 project 记录（别的仓库不可见）；
        - 交集为 0 的不返回（避免「什么任务都注入同一批记忆」）；
        - 对最终返回的记录 `hits += 1`，让真正被用上的偏好慢慢浮上来。
        行数不多（默认上限 200），全量打分足够快，不建倒排索引。
        """
        k = max(0, int(limit))
        if k == 0:
            return []
        query_tokens = set(_tokens(query))
        if not query_tokens:
            return []
        with self._lock:
            # 注入面严格隔离：user（全局）+ 当前工作区的 project / agent。
            rows = self._conn.execute(
                f"SELECT {self._COLS} FROM memories"
                " WHERE scope = 'user'"
                "    OR (scope IN ('project','agent') AND project = ?)",
                (self.project_key,),
            ).fetchall()
            now = datetime.now()
            scored: list[tuple[float, int, MemoryRecord]] = []
            for row in rows:
                record = self._row(row)
                text_tokens = set(_tokens(record.text))
                tag_tokens = {t.lower() for t in record.tags}
                overlap = len(query_tokens & text_tokens)
                tag_overlap = len(query_tokens & tag_tokens)
                if overlap + tag_overlap == 0:
                    continue
                score = float(overlap) + 2.0 * tag_overlap
                score += _recency_bonus(record.created_at, now)
                score += min(int(record.hits), 10) * 0.05
                # project 优先、agent（模型提议）最低：同一句话被模型记住的
                # 可信度低于用户自己写的或本仓库明确定下的。
                score += {"project": 0.5, "user": 0.0}.get(record.scope, -0.25)
                scored.append((score, record.id, record))
            scored.sort(key=lambda item: (-item[0], -item[1]))
            hits = [record for _, _, record in scored[:k]]
            if hits:
                self._conn.executemany(
                    "UPDATE memories SET hits = hits + 1 WHERE id = ?",
                    [(record.id,) for record in hits],
                )
                self._conn.commit()
        return hits

    # ------------------------------------------------------------------ 管理面
    def group_summary(self) -> dict:
        """跨工作区只读聚合，供 Qoder 式面板展示卡片概览。

        返回结构：
        ``{"global": {"count", "updatedAt"}, "projects": [{"key","name","count","updatedAt"}]}``

        这是管理面专用方法 —— 它绕开当前工作区隔离（否则面板看不到别的仓库的卡），
        但只返回聚合数据，不返回正文；要看具体条目必须再调 `admin_list()`。
        """
        with self._lock:
            g = self._conn.execute(
                "SELECT COUNT(*), MAX(COALESCE(NULLIF(updated_at,''), created_at))"
                " FROM memories WHERE scope = 'user'"
            ).fetchone()
            rows = self._conn.execute(
                "SELECT project, MAX(COALESCE(NULLIF(project_name,''), '')),"
                " COUNT(*), MAX(COALESCE(NULLIF(updated_at,''), created_at))"
                " FROM memories WHERE scope IN ('project','agent')"
                " GROUP BY project"
                " ORDER BY COUNT(*) DESC, MAX(COALESCE(NULLIF(updated_at,''), created_at)) DESC"
            ).fetchall()
        projects = []
        for key, name, count, updated in rows:
            key_str = str(key or "")
            # 当前工作区优先用构造时传入的可读名，否则用库里存的；空键用「未命名」。
            display = (
                self.project_name
                if key_str == self.project_key and self.project_name
                else (name or ("未命名" if key_str else "未命名"))
            )
            projects.append(
                {
                    "key": key_str,
                    "name": display,
                    "count": int(count),
                    "updatedAt": str(updated or ""),
                }
            )
        return {
            "global": {"count": int(g[0] or 0), "updatedAt": str(g[1] or "")},
            "projects": projects,
        }

    def admin_list(self, project_key: str | None, *, limit: int = 500) -> list[MemoryRecord]:
        """管理面板按卡片展开条目。

        - ``project_key=None``：返回全部 `scope='user'`（全局记忆卡）。
        - 其它：返回该 key 下 `scope IN ('project','agent')`（某个项目记忆卡）。

        与 `list()` 不同，它不受当前工作区约束 —— 面板需要看到所有项目的卡。
        """
        k = max(1, int(limit))
        with self._lock:
            if project_key is None:
                rows = self._conn.execute(
                    f"SELECT {self._COLS} FROM memories WHERE scope = 'user'"
                    " ORDER BY id DESC LIMIT ?",
                    (k,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT {self._COLS} FROM memories"
                    " WHERE scope IN ('project','agent') AND project = ?"
                    " ORDER BY id DESC LIMIT ?",
                    (str(project_key), k),
                ).fetchall()
        return [self._row(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


__all__ = [
    "MAX_TAG_CHARS",
    "MAX_TAGS",
    "MAX_TEXT_CHARS",
    "SIMILAR_THRESHOLD",
    "SCOPES",
    "MemoryLimitExceeded",
    "MemoryRecord",
    "MemoryStore",
    "default_memory_db_path",
    "project_key_for",
]