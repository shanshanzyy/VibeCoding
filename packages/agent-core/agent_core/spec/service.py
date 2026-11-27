"""M35-D：Spec 驱动开发的数据层。

三份产物、一条守卫：

- `.vibe/specs.json`：**权威台账**（验收结构、digest、最近一次验证计数），只由本模块写；
- `docs/specs/<slug>.md`：人类可读的 SPEC 正文，由模型经审批后落盘；
- `docs/specs/<slug>.verify.md`：逐条验收的三态验证报告；
- 守卫：已确认 spec 的正文 digest 变化时，必须显式 `confirm=True` 才能重写 ——
  模型在后续轮次无法静默改写已确认的规格。

验收核验直接复用协作计划的只读 check（`normalize_check` / `run_check`），
不复制第二套逻辑；没有 check 的验收如实记「未执行（待人工确认）」，不猜。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..collaboration.service import (
    CollaborationError,
    normalize_check,
    run_check,
    validate_plan,
)

#: slug 只接受小写字母数字与短横线，长度 1–49；它同时是文件名，必须保守。
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}$")
MAX_SPECS = 64
MAX_ACCEPTANCE = 32
MAX_LEDGER_BYTES = 256 * 1024
MAX_MARKDOWN_CHARS = 200 * 1024
#: SPEC 正文必须出现的章节（标题一字不差）。
REQUIRED_SECTIONS = ("## 目标", "## 非目标", "## 验收条件", "## 风险", "## 影响面")
RESULT_LABEL = {"passed": "通过", "failed": "失败", "skipped": "未执行"}


class SpecError(ValueError):
    """Spec 业务拒绝：参数不合法、台账损坏、未确认改写等。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str) -> None:
    """同目录临时文件 + `os.replace`：任何失败都不留下半截正文。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def normalize_acceptance(raw: Any) -> list[dict]:
    """归一验收条件：字符串/对象两种形态可混用，id 由服务端顺序分配。"""
    if not isinstance(raw, list) or not raw or len(raw) > MAX_ACCEPTANCE:
        raise SpecError(f"验收条件需为 1–{MAX_ACCEPTANCE} 条")
    normalized = []
    for index, entry in enumerate(raw, start=1):
        if isinstance(entry, str):
            text, check = entry.strip(), None
        elif isinstance(entry, dict):
            text = str(entry.get("text", "") or "").strip()
            check = entry.get("check")
        else:
            raise SpecError("验收条件必须是字符串或 {text, check} 对象")
        if not text or len(text) > 2000:
            raise SpecError("验收条件需为 1–2000 字")
        if check not in (None, {}):
            try:
                check = normalize_check(check)
            except CollaborationError as exc:
                raise SpecError(str(exc)) from exc
        else:
            check = None
        normalized.append({"id": f"A{index}", "text": text, "check": check})
    return normalized


def _validate_markdown(markdown: Any, title: str) -> str:
    if not isinstance(markdown, str) or not markdown.strip():
        raise SpecError("markdown 不能为空")
    if len(markdown) > MAX_MARKDOWN_CHARS:
        raise SpecError(f"markdown 过长（上限 {MAX_MARKDOWN_CHARS} 字符）")
    first = markdown.lstrip().splitlines()[0] if markdown.strip() else ""
    if not first.startswith("# SPEC"):
        raise SpecError("markdown 必须以「# SPEC: <标题>」开头")
    missing = [name for name in REQUIRED_SECTIONS if name not in markdown]
    if missing:
        raise SpecError("markdown 缺少章节：" + "、".join(missing))
    if not title:
        raise SpecError("title 不能为空")
    return markdown


class SpecService:
    """一份工作区一个实例；宿主与 `spec_write` 工具共用同一套语义。"""

    def __init__(self, workspace: str | Path, *, verify=None, audit=None) -> None:
        self.workspace = Path(workspace).resolve()
        self.ledger_path = self.workspace / ".vibe" / "specs.json"
        self.docs_dir = self.workspace / "docs" / "specs"
        # 命令级验证（宿主注入 `Session._apply_verify`）；None = 只做只读 check。
        self.verify = verify
        self.audit = audit

    # ------------------------------------------------------------------ 台账
    def _load(self) -> dict:
        path = self.ledger_path
        if not path.exists():
            return {"version": 1, "active": "", "specs": []}
        try:
            if path.stat().st_size > MAX_LEDGER_BYTES:
                raise SpecError("spec 台账超过 256 KB，请先归档")
            data = json.loads(path.read_text(encoding="utf-8"))
        except SpecError:
            raise
        except (OSError, ValueError) as exc:
            raise SpecError(f"spec 台账损坏或不可读：{exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("specs"), list):
            raise SpecError("spec 台账结构不合法")
        data.setdefault("version", 1)
        data.setdefault("active", "")
        return data

    def _save(self, data: dict) -> None:
        text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        if len(text.encode("utf-8")) > MAX_LEDGER_BYTES:
            raise SpecError("spec 台账超过 256 KB，请减少条目")
        _atomic_write(self.ledger_path, text + "\n")

    def _pick(self, data: dict, slug: str | None) -> dict | None:
        specs = data.get("specs") or []
        if slug:
            return next((s for s in specs if s.get("slug") == slug), None)
        active = data.get("active") or ""
        for item in specs:
            if item.get("slug") == active:
                return item
        return specs[-1] if specs else None

    # ------------------------------------------------------------------ 读取
    def list_specs(self) -> list[dict]:
        return [
            {
                "slug": item.get("slug", ""),
                "title": item.get("title", ""),
                "path": item.get("path", ""),
                "acceptance": len(item.get("acceptance") or []),
                "createdAt": item.get("createdAt"),
                "updatedAt": item.get("updatedAt"),
                "lastVerify": item.get("lastVerify"),
            }
            for item in self._load().get("specs") or []
        ]

    def status(self) -> dict:
        data = self._load()
        return {"active": data.get("active", ""), "specs": self.list_specs()}

    def summary(self) -> dict | None:
        """计划卡用的摘要。台账损坏时返回 None —— 计划卡不能因此中断。"""
        try:
            entry = self._pick(self._load(), None)
        except SpecError:
            return None
        if not entry:
            return None
        last = entry.get("lastVerify") or {}
        results = {str(r.get("id")): str(r.get("result")) for r in last.get("results") or []}
        return {
            "slug": entry.get("slug", ""),
            "path": entry.get("path", ""),
            "verifyPath": entry.get("verifyPath", ""),
            "acceptance": [
                {
                    "id": item.get("id", ""),
                    "text": item.get("text", ""),
                    # 未验证前统一显示「未执行」；报告生成后才有通过/失败。
                    "result": results.get(item.get("id", ""), "skipped"),
                }
                for item in entry.get("acceptance") or []
            ],
        }

    # ------------------------------------------------------------------ 落盘（D2）
    def write(self, *, slug: str, title: str, markdown: str,
              acceptance: Any, confirm: bool = False) -> dict:
        slug = str(slug or "").strip()
        if not _SLUG.fullmatch(slug):
            raise SpecError("slug 只能是小写字母/数字/短横线，1–49 字符")
        title = str(title or "").strip()
        if not title or len(title) > 200:
            raise SpecError("title 需为 1–200 字")
        _validate_markdown(markdown, title)
        items = normalize_acceptance(acceptance)

        data = self._load()
        existing = next((s for s in data["specs"] if s.get("slug") == slug), None)
        if existing is None and len(data["specs"]) >= MAX_SPECS:
            raise SpecError(f"spec 数量已达上限（{MAX_SPECS}），请先归档旧条目")
        digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        if existing is not None and existing.get("digest") != digest and not confirm:
            raise SpecError(
                "该 spec 已确认落盘，内容与台账不一致；"
                "如需改写请先征得用户同意，再以 confirm=true 重试"
            )

        rel = f"docs/specs/{slug}.md"
        _atomic_write(self.workspace / rel, markdown)
        now = _now()
        overwrite = existing is not None
        entry = {
            "slug": slug,
            "title": title,
            "path": rel,
            "digest": digest,
            "acceptance": items,
            "createdAt": (existing or {}).get("createdAt") or now,
            "confirmedAt": now,
            "updatedAt": now,
            "verifyPath": (existing or {}).get("verifyPath") or f"docs/specs/{slug}.verify.md",
            "lastVerify": (existing or {}).get("lastVerify"),
        }
        if existing is None:
            data["specs"].append(entry)
        else:
            data["specs"] = [entry if s.get("slug") == slug else s for s in data["specs"]]
        data["active"] = slug
        self._save(data)
        if self.audit is not None:
            # 只记元数据：正文、验收文案、路径与命令原文一律不出机（ADR-006）。
            self.audit.record(
                "spec.write", slug=slug, digest=digest, items=len(items),
                overwrite=overwrite, ok=True,
            )
        return {"slug": slug, "title": title, "path": rel, "digest": digest,
                "acceptance": items, "overwrite": overwrite}

    # ------------------------------------------------------------------ 转任务（D3）
    def convert_tasks(self, slug: str | None = None) -> dict:
        """把验收条件确定性转成协作计划，并交给 `validate_plan()` 复核。

        分组规则：按 `check.path` 聚合（同一交付物只出一个任务，避免 outputs
        重复声明）；无 check 的验收各成一个纯文本任务。全程不调用模型。
        """
        entry = self._pick(self._load(), slug)
        if not entry:
            raise SpecError("没有可转换的 spec：请先用 spec_write 落盘一份已确认规格")

        groups: dict[str, list[dict]] = {}
        plain: list[dict] = []
        for item in entry.get("acceptance") or []:
            check = item.get("check")
            if isinstance(check, dict) and check.get("type"):
                groups.setdefault(str(check.get("path", "")), []).append(item)
            else:
                plain.append(item)

        tasks: list[dict] = []
        for path, items in groups.items():
            tasks.append({
                "id": f"T{len(tasks) + 1}",
                "goal": f"落实验收：{items[0]['text'][:200]}",
                "outputs": [path],
                "acceptance": [
                    {"text": item["text"], "check": item.get("check")} for item in items
                ],
            })
        for item in plain:
            tasks.append({
                "id": f"T{len(tasks) + 1}",
                "goal": f"完成验收：{item['text'][:200]}",
                "outputs": [],
                "acceptance": [item["text"]],
            })
        if not tasks:
            raise SpecError("该 spec 没有验收条件，无法生成任务")
        if len(tasks) > 24:
            raise SpecError(f"验收分组后需要 {len(tasks)} 个任务（上限 24），请先把 spec 拆小")
        try:
            plan = validate_plan(tasks)
        except CollaborationError as exc:
            raise SpecError(str(exc)) from exc
        return {
            "plan": plan,
            "summary": {"slug": entry["slug"], "tasks": len(plan)},
            "spec": {"slug": entry["slug"], "path": entry.get("path", "")},
        }

    # ------------------------------------------------------------------ 验证报告（D4）
    def verify_spec(self, slug: str | None = None) -> dict:
        data = self._load()
        entry = self._pick(data, slug)
        if not entry:
            raise SpecError("没有可验证的 spec：请先用 spec_write 落盘一份已确认规格")

        results = []
        for index, item in enumerate(entry.get("acceptance") or [], start=1):
            check = item.get("check")
            if not isinstance(check, dict) or not check.get("type"):
                results.append({
                    "id": item.get("id", f"A{index}"),
                    "text": item.get("text", ""),
                    "result": "skipped",
                    "evidence": "",
                    "detail": "未配置核验（待人工确认）",
                })
                continue
            try:
                ok, detail = run_check(check, self.workspace)
            except (CollaborationError, OSError, ValueError) as exc:
                ok, detail = False, str(exc)
            results.append({
                "id": item.get("id", f"A{index}"),
                "text": item.get("text", ""),
                "result": "passed" if ok else "failed",
                "evidence": f"sv-{entry['slug']}-{index}",
                "detail": detail[:500],
            })

        command: dict[str, Any] = {"status": "skipped", "reason": "未配置验证回调"}
        if self.verify is not None:
            try:
                command = self.verify() or command
            except Exception as exc:  # noqa: BLE001 — 验证失败只降级，不中断报告
                command = {"status": "skipped",
                           "reason": f"验证命令执行失败（{type(exc).__name__}）"}

        passed = sum(1 for r in results if r["result"] == "passed")
        failed = sum(1 for r in results if r["result"] == "failed")
        skipped = sum(1 for r in results if r["result"] == "skipped")
        report = self._render_report(entry, results, command, passed, failed, skipped)
        rel = entry.get("verifyPath") or f"docs/specs/{entry['slug']}.verify.md"
        _atomic_write(self.workspace / rel, report)

        entry["verifyPath"] = rel
        entry["lastVerify"] = {
            "at": _now(),
            "status": str(command.get("status", "skipped")),
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "results": [{"id": r["id"], "result": r["result"]} for r in results],
        }
        entry["updatedAt"] = entry["lastVerify"]["at"]
        self._save(data)
        if self.audit is not None:
            self.audit.record(
                "spec.verify", slug=entry["slug"], digest=entry.get("digest", ""),
                status=str(command.get("status", "skipped")), passed=passed,
                failed=failed, skipped=skipped, evidence_count=passed + failed,
            )
        return {
            "ok": failed == 0 and command.get("status") != "failed",
            "reportPath": rel,
            "verify": {key: command.get(key) for key in
                       ("status", "command", "exitCode", "durationMs", "reason")
                       if command.get(key) is not None},
            "results": results,
            "counts": {"passed": passed, "failed": failed, "skipped": skipped},
        }

    def _render_report(self, entry: dict, results: list[dict], command: dict,
                       passed: int, failed: int, skipped: int) -> str:
        def cell(value: Any) -> str:
            return str(value).replace("|", "\\|").replace("\n", " ")

        lines = [
            f"# SPEC 验证报告：{entry.get('title', '')}",
            "",
            f"- spec：{entry.get('path', '')}",
            f"- specDigest：{entry.get('digest', '')}",
            f"- 生成时间：{_now()}",
            f"- 验证命令：{command.get('command') or '未配置'}",
            f"- 验证状态：{command.get('status', 'skipped')}",
            f"- 退出码：{command.get('exitCode', '-')}",
            f"- 耗时：{command.get('durationMs', '-')} ms",
            "",
            "## 验收结果",
            "",
            "| # | 验收条件 | 结果 | 证据 id | 依据 |",
            "|---|---|---|---|---|",
        ]
        for item in results:
            lines.append(
                f"| {cell(item['id'])} | {cell(item['text'])} | "
                f"{RESULT_LABEL.get(item['result'], item['result'])} | "
                f"{cell(item['evidence'] or '-')} | {cell(item['detail'])} |"
            )
        lines.extend([
            "",
            f"汇总：通过 {passed} / 失败 {failed} / 未执行 {skipped}。",
            "",
        ])
        return "\n".join(lines)


__all__ = [
    "MAX_ACCEPTANCE",
    "MAX_SPECS",
    "REQUIRED_SECTIONS",
    "SpecError",
    "SpecService",
    "normalize_acceptance",
]
