"""AI 出题（P2 差异化钩子③）：文档/文本 → LLM 结构化试题 → Word 试卷。

## 隔离纪律
- agent-core 零依赖：LLM 走 session.agent.client；试卷 .md → .docx 复用
  Word-Formatter-Pro CLI 子进程（与会议纪要导出同一链路）。
- 文本提取复用 secret.extract_text（标准库 zipfile 解 docx）。
- 产物落工作区 `.vibe/quiz/`，走下载端点取回。

## 题型
单选题 / 多选题 / 填空题 / 简答题，各题带答案与解析；
试卷正文不含答案，卷末附「参考答案与解析」节。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_MAX_TEXT_CHARS = 12_000
_TIMEOUT_DOCX = 180

_TYPE_CN = {"single": "单选题", "multiple": "多选题", "blank": "填空题", "short": "简答题"}
_DEFAULT_COUNTS = {"single": 4, "multiple": 2, "blank": 4, "short": 2}


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "quiz"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "quiz").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "quiz"


def _build_prompt(text: str, title: str, counts: dict[str, int]) -> str:
    parts = []
    for t, n in counts.items():
        if n > 0:
            parts.append(f"{_TYPE_CN[t]} {n} 道")
    spec = "、".join(parts) or "单选题 4 道"
    return f"""你是一位军工单位的培训出题专家。请严格依据下面的资料内容出题，不得虚构资料中不存在的知识点。

要求：
1. 题型与数量：{spec}
2. 单选题 4 个选项（A/B/C/D），答案唯一；多选题 4-5 个选项，答案 2-4 个；填空题用 {{}} 表示空位；简答题给出要点式答案
3. 每题必须附「解析」，说明依据资料哪一部分
4. 只输出 JSON 数组（不要其它文字），每题格式：
{{"type": "single|multiple|blank|short", "stem": "题干", "options": ["A.…", "B.…"], "answer": "A 或 AB 或 答案文本 或 要点列表字符串", "explanation": "解析"}}
（简答题 options 为空数组）

资料标题：{title or '未命名'}
资料内容：
{text}"""


def generate(
    workspace: Path,
    text: str,
    *,
    title: str = "",
    counts: dict[str, int] | None = None,
    llm_client: Any = None,
) -> dict[str, Any]:
    """从文本生成试卷：LLM 出题 → 校验 → 渲染 md → sidecar 转 docx。"""
    if not text or not text.strip():
        return {"ok": False, "error": "资料内容为空"}
    if llm_client is None:
        return {"ok": False, "error": "LLM 客户端不可用"}
    text = text[:_MAX_TEXT_CHARS]
    merged = dict(_DEFAULT_COUNTS)
    if isinstance(counts, dict):
        for k in _TYPE_CN:
            v = counts.get(k)
            if isinstance(v, int) and 0 <= v <= 20:
                merged[k] = v
    if sum(merged.values()) == 0:
        return {"ok": False, "error": "各题型数量不能全为 0"}

    try:
        response = llm_client.chat(
            messages=[{"role": "user", "content": _build_prompt(text, title, merged)}],
            temperature=0.4)
        content = (response.content or "").strip()
    except Exception as exc:
        return {"ok": False, "error": f"LLM 调用失败：{exc}"}

    m = re.search(r"\[.*\]", content, re.DOTALL)
    if not m:
        return {"ok": False, "error": "LLM 未返回可解析的试题 JSON"}
    try:
        questions = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"试题 JSON 解析失败：{exc}"}
    if not isinstance(questions, list) or not questions:
        return {"ok": False, "error": "LLM 返回试题列表为空"}

    valid = [q for q in questions if isinstance(q, dict)
             and q.get("type") in _TYPE_CN and str(q.get("stem", "")).strip()]
    if not valid:
        return {"ok": False, "error": "试题字段校验失败（type/stem 不合规）"}

    quiz_id = f"{_safe_stem(title) if title else 'quiz'}_{time.strftime('%Y%m%d_%H%M%S')}"
    odir = _out_dir(Path(workspace))
    md = _render_paper(title or "培训试卷", valid)
    md_path = odir / f"{quiz_id}.md"
    md_path.write_text(md, encoding="utf-8")

    # md → docx 复用 Word-Formatter-Pro CLI（与纪要导出同链路）
    docx_ok, docx_err = _md_to_docx(md_path, odir / f"{quiz_id}.docx")
    stats: dict[str, int] = {}
    for q in valid:
        stats[q["type"]] = stats.get(q["type"], 0) + 1
    return {
        "ok": True,
        "quiz_id": quiz_id,
        "title": title or "培训试卷",
        "question_count": len(valid),
        "stats": stats,
        "questions": valid,
        "docx_ready": docx_ok,
        "docx_error": docx_err,
        "download_url": f"/api/office/quiz/download/{quiz_id}" if docx_ok else "",
        "md_url": f"/api/office/quiz/md/{quiz_id}",
    }


def _render_paper(title: str, questions: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", "", "（满分 100 分，答案与解析见卷末）", ""]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for q in questions:
        grouped.setdefault(q["type"], []).append(q)
    num = 0
    sec = 0
    cn_sec = "一二三四五六七八"
    for t in ("single", "multiple", "blank", "short"):
        qs = grouped.get(t)
        if not qs:
            continue
        lines += [f"## {cn_sec[sec]}、{_TYPE_CN[t]}", ""]
        sec += 1
        for q in qs:
            num += 1
            lines.append(f"{num}. {q['stem']}")
            for opt in q.get("options") or []:
                lines.append(f"   {opt}")
            lines.append("")
    lines += ["## 参考答案与解析", ""]
    num = 0
    for q in questions:
        num += 1
        answer = q.get("answer", "")
        if isinstance(answer, list):
            answer = "；".join(str(a) for a in answer)
        lines.append(f"{num}. **答案**：{answer}")
        if q.get("explanation"):
            lines.append(f"   解析：{q['explanation']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _md_to_docx(md_path: Path, out_path: Path) -> tuple[bool, str]:
    from .docformat import _wfp_dir

    cli = _wfp_dir() / "wfp_cli.py"
    if not cli.is_file():
        return False, f"未找到 Word-Formatter-Pro CLI：{cli}（设置 VIBE_WFP_DIR）"
    try:
        proc = subprocess.run(
            [sys.executable, str(cli), "format", "-i", str(md_path), "-o", str(out_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(md_path.parent), timeout=_TIMEOUT_DOCX,
        )
    except Exception as exc:
        return False, f"导出 Word 异常：{exc}"
    if proc.returncode != 0 or not out_path.is_file():
        tail = " / ".join((proc.stderr or proc.stdout or "").strip().splitlines()[-2:])
        return False, f"导出 Word 失败：{tail or '未知错误'}"
    return True, ""


def get_docx(workspace: Path, quiz_id: str) -> Path | None:
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", quiz_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{quiz_id}.docx"
    return f if f.is_file() else None


def get_md(workspace: Path, quiz_id: str) -> Path | None:
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", quiz_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{quiz_id}.md"
    return f if f.is_file() else None


def list_papers(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for f in sorted(_out_dir(Path(workspace)).glob("*.docx"), reverse=True)[:limit]:
        try:
            st = f.stat()
        except OSError:
            continue
        out.append({
            "quiz_id": f.stem, "name": f.name, "size": st.st_size,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "download_url": f"/api/office/quiz/download/{f.stem}",
        })
    return out


__all__ = ["generate", "get_docx", "get_md", "list_papers"]
