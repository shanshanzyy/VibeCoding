"""文档纠错（P3+）：LLM 分段审校 → 审校报告 + 可替换修订稿。

## 隔离纪律
- agent-core 零依赖：docx 文本提取复用 ``office.secret.extract_text``
  （标准库 zipfile + 正则），LLM 走 ``session.agent.client``。
- 产物落工作区 ``.vibe/proof/``：``<id>.md``（审校报告）与
  ``<id>_revised.md``（已应用高置信替换的修订稿），走下载端点取回。

## 审校维度
错别字 / 语法语病 / 标点符号 / 数字与单位 / 术语一致性 / 公文规范表达。

## 修订稿纪律
只应用**唯一命中**的替换（原文片段在全文中恰好出现一次），且建议非空；
其余一律只在报告里给出建议 —— 宁可少改，不可错改。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .proof_eval import load_active
from .secret import extract_text

_MAX_TEXT_CHARS = 60_000   # 超长截断（约 6 万汉字，够一份正式公文）
_CHUNK_CHARS = 2_200       # 单片送模型的字符数
_MAX_CHUNKS = 8            # 最多审 8 片（≈1.7 万字）
_MAX_ISSUES = 120

_SEVERITY_CN = {"high": "高", "medium": "中", "low": "低"}
_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_CONFIDENCE_ORDER = {"sure": 0, "likely": 1, "unsure": 2}
_CONFIDENCE_CN = {"sure": "确定", "likely": "疑似", "unsure": "存疑"}


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "proof"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "doc").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "doc"


def chunk_text(text: str) -> list[tuple[int, str]]:
    """按段落聚合切片，返回 [(起始偏移, 片段)]。空行不单独成片。"""
    chunks: list[tuple[int, str]] = []
    buf: list[str] = []
    buf_len = 0
    buf_start = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        if buf_len + len(line) > _CHUNK_CHARS and buf:
            chunks.append((buf_start, "".join(buf)))
            buf, buf_len = [], 0
        if not buf:
            buf_start = offset
        buf.append(line)
        buf_len += len(line)
        offset += len(line)
    if buf:
        chunks.append((buf_start, "".join(buf)))
    return chunks


def _llm_proof_chunk(chunk: str, idx: int, total: int, llm_client: Any) -> dict[str, Any]:
    """单片审校：返回 {"ok", "issues"} 或 {"ok": False, "error"}。"""
    prompt = f"""你是严谨的中文公文与专业文稿审校专家。请审校以下文档片段（第 {idx}/{total} 片）。

审校维度：错别字、语法语病、标点符号误用、数字与单位不规范、术语前后不一致、公文规范表达，
以及**专业性问题**（专业术语误用、型号/编号/标准号错误、技术表述不符规范等）。

要求：
- 专业问题也要报，但必须如实标注置信度，拿不准就降级，不要猜。
- quote 必须是原文中**逐字连续出现**的片段（6~40 字），不得改写或省略。
- suggestion 是替换 quote 的完整文本（删除多余内容时给空字符串）；拿不准怎么改就留空。
- reason 用一句话说明依据；专业问题请写明依据来源（术语规范 / 常见错误 / 无法确认）。
- confidence 取值：sure = 明确错误且改法唯一；likely = 疑似错误；unsure = 需专业依据才能判定。
- domain 取值：general（通用文字问题）或 professional（专业领域问题）。

只输出 JSON（不要其它文字）：
{{"issues": [{{"type": "错别字|语法|标点|数字单位|术语|规范表达|专业", "domain": "general|professional", "confidence": "sure|likely|unsure", "severity": "high|medium|low", "quote": "原文片段", "suggestion": "建议文本", "reason": "依据"}}]}}

文档片段：
{chunk}"""
    try:
        response = llm_client.chat(
            messages=[{"role": "user", "content": prompt}], temperature=0.1)
        content = (response.content or "").strip()
    except Exception as exc:
        return {"ok": False, "error": f"LLM 调用失败：{exc}"}
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        return {"ok": False, "error": "LLM 未返回可解析 JSON"}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"LLM JSON 解析失败：{exc}"}
    issues = []
    for item in (data.get("issues") or [])[:40]:
        quote = str(item.get("quote") or "").strip()
        if not quote:
            continue
        severity = str(item.get("severity") or "medium").lower()
        confidence = str(item.get("confidence") or "likely").lower()
        domain = str(item.get("domain") or "general").lower()
        issues.append({
            "type": str(item.get("type") or "规范表达")[:8],
            "domain": "professional" if domain == "professional" else "general",
            "confidence": confidence if confidence in _CONFIDENCE_ORDER else "likely",
            "severity": severity if severity in _SEVERITY_ORDER else "medium",
            "quote": quote[:80],
            "suggestion": str(item.get("suggestion") or "").strip()[:80],
            "reason": str(item.get("reason") or "").strip()[:120],
        })
    return {"ok": True, "issues": issues}


def _apply_revisions(text: str, issues: list[dict[str, Any]]) -> tuple[str, int]:
    """只应用「确定（sure）+ 唯一命中」的替换；其余转入待确认。

    确定性问题（含模型有把握的专业问题）直接改；拿不准的一律不改，
    记入 pending 供人工确认 + 沉淀专业纠错测评集。
    """
    revised = text
    applied = 0
    for issue in issues:
        quote = issue["quote"]
        suggestion = issue["suggestion"]
        if issue["confidence"] != "sure":
            issue["pending_reason"] = "置信度不足，待专业确认"
            continue
        if not suggestion or quote == suggestion:
            issue["pending_reason"] = "未给出确定改法"
            continue
        if revised.count(quote) != 1:
            issue["pending_reason"] = "原文多处出现或不匹配，需人工定位"
            continue
        revised = revised.replace(quote, suggestion, 1)
        issue["applied"] = True
        applied += 1
    return revised, applied


def _cell(text: str) -> str:
    """表格/清单单元格显示：换行压成 ⏎、竖线转义，避免表格被撑破。"""
    return text.replace("\r", "").replace("\n", " ⏎ ").replace("|", "\\|")


def _render_report(
    filename: str,
    issues: list[dict[str, Any]],
    counts: dict[str, Any],
    applied: int,
    llm_error: str,
    truncated: bool,
) -> str:
    lines = [
        f"# 文档审校报告：{filename}",
        "",
        f"- 审校时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 问题总数：**{counts['total']}**"
        f"（高 {counts['high']} · 中 {counts['medium']} · 低 {counts['low']}）",
        f"- 已自动修订：**{applied}** 处（确定问题，且全文唯一命中）",
        f"- 待人工确认：**{counts['total'] - applied}** 处（已写入专业纠错测评集）",
    ]
    if counts["by_type"]:
        detail = " · ".join(f"{k} {v}" for k, v in counts["by_type"].items())
        lines.append(f"- 分类统计：{detail}")
    if counts.get("professional"):
        lines.append(f"- 其中专业性问题：**{counts['professional']}** 处")
    if truncated:
        lines.append(f"- 注：文档超过 {_MAX_TEXT_CHARS} 字，已截断，仅审校前部内容。")
    lines.append("")
    if llm_error:
        lines += [f"> 审校未完成：{llm_error}", ""]
    if not issues:
        lines += ["未发现问题。", ""]
    else:
        lines += [
            "## 问题明细",
            "",
            "| # | 置信度 | 领域 | 级别 | 类型 | 行号 | 原文 | 建议 | 依据 |",
            "|---|--------|------|------|------|------|------|------|------|",
        ]
        for i, it in enumerate(issues, 1):
            quote = _cell(it["quote"])
            suggestion = _cell(it["suggestion"] or "—")
            reason = _cell(it["reason"])
            mark = ("⚙️" if it.get("rule") else "") + ("✅ " if it.get("applied") else "")
            lines.append(
                f"| {i} | {_CONFIDENCE_CN.get(it['confidence'], it['confidence'])} | "
                f"{'专业' if it['domain'] == 'professional' else '通用'} | "
                f"{_SEVERITY_CN.get(it['severity'], it['severity'])} | {it['type']} | "
                f"{it.get('line') or '-'} | {quote} | {mark}{suggestion} | {reason} |")
        lines.append("")
        auto = [it for it in issues if it.get("applied")]
        if auto:
            lines += ["## 已自动修订（确定问题）", ""]
            for it in auto:
                lines.append(
                    f"- 第 {it.get('line') or '?'} 行：`{_cell(it['quote'])}` → "
                    f"`{_cell(it['suggestion'])}`")
            lines.append("")
        pend = [it for it in issues if not it.get("applied")]
        if pend:
            lines += [
                "## 待人工确认（存疑 / 专业问题）",
                "",
                "> 以下为模型拿不准或缺少专业依据的项，**未改动正文**；"
                "已沉淀到专业纠错测评集，供后续规则与模型校准。",
                "",
                "| # | 行号 | 原文 | 建议 | 依据 | 未改原因 |",
                "|---|------|------|------|------|----------|",
            ]
            for i, it in enumerate(pend, 1):
                lines.append(
                    f"| {i} | {it.get('line') or '-'} | {_cell(it['quote'])} | "
                    f"{_cell(it['suggestion'] or '—')} | {_cell(it['reason'])} | "
                    f"{_cell(it.get('pending_reason') or '')} |")
            lines.append("")
    lines += ["---", "本报告由 LLM 辅助审校生成，重要文稿请人工复核后定稿。"]
    return "\n".join(lines) + "\n"


def proof_document(
    workspace: Path,
    filename: str,
    data: bytes,
    *,
    llm_client: Any = None,
    checks: list[str] | None = None,
) -> dict[str, Any]:
    """完整审校：提取文本 → 分段 LLM 审校 → 报告 + 修订稿。"""
    if not data:
        return {"ok": False, "error": "文件为空"}
    if llm_client is None:
        return {"ok": False, "error": "未配置模型客户端，无法进行文档审校"}
    extracted = extract_text(filename, data)
    if not extracted.get("ok"):
        return extracted
    text = extracted["text"]
    if not text.strip():
        return {"ok": False, "error": "文档无可用文本内容"}
    truncated = len(text) > _MAX_TEXT_CHARS
    text = text[:_MAX_TEXT_CHARS]

    chunks = chunk_text(text)[:_MAX_CHUNKS]
    issues: list[dict[str, Any]] = []
    llm_error = ""
    for i, (start, chunk) in enumerate(chunks, 1):
        result = _llm_proof_chunk(chunk, i, len(chunks), llm_client)
        if not result.get("ok"):
            llm_error = result.get("error", "审校失败")
            break
        for issue in result["issues"]:
            pos = chunk.find(issue["quote"])
            issue["line"] = (text.count("\n", 0, start + pos) + 1) if pos >= 0 else 0
            if pos < 0:
                issue["line"] = 0
            issues.append(issue)
        if len(issues) >= _MAX_ISSUES:
            issues = issues[:_MAX_ISSUES]
            break

    # 去重（同 quote + 同 suggestion 只留一条）
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for it in issues:
        key = (it["quote"], it["suggestion"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(it)
    issues = deduped
    issues.sort(key=lambda it: (_SEVERITY_ORDER.get(it["severity"], 9), it.get("line") or 10**9))

    # 标注闭环（L1 确定性层）：保护词不报；已沉淀规则直接判「确定」并用规则改法。
    rule_map, whitelist = load_active(Path(workspace))
    if whitelist:
        # 包含关系匹配：模型每次给出的片段边界可能不同，精确比对会漏掉保护词。
        issues = [
            it for it in issues
            if not any(w and (w in it["quote"] or it["quote"] in w) for w in whitelist)
        ]
    rule_hits = 0
    flagged = {it["quote"] for it in issues}
    for it in issues:
        rule = rule_map.get(it["quote"])
        if rule:
            it["suggestion"] = rule["replacement"]
            it["confidence"] = "sure"
            it["rule"] = True
            rule_hits += 1
    # 规则独立命中：模型没发现、但原文确实出现规则词的，也按确定项处理（零幻觉）。
    for quote, rule in rule_map.items():
        if quote in flagged or quote not in text or quote in whitelist:
            continue
        pos = text.find(quote)
        issues.append({
            "type": rule.get("type") or "规则",
            "domain": rule.get("domain") or "general",
            "confidence": "sure",
            "severity": "medium",
            "quote": quote,
            "suggestion": rule["replacement"],
            "reason": "命中已确认规则（人工标注沉淀）",
            "line": text.count("\n", 0, pos) + 1,
            "rule": True,
        })
        rule_hits += 1
    # 规则已覆盖的片段不再重复列为待确认（模型常给出更长边界，造成同处重复）。
    rule_quotes = [it["quote"] for it in issues if it.get("rule") and it.get("suggestion")]
    if rule_quotes:
        issues = [
            it for it in issues
            if it.get("rule") or not any(rq in it["quote"] for rq in rule_quotes)
        ]
    issues.sort(key=lambda it: (_SEVERITY_ORDER.get(it["severity"], 9), it.get("line") or 10**9))

    revised, applied = _apply_revisions(text, issues)

    counts: dict[str, Any] = {
        "total": len(issues), "high": 0, "medium": 0, "low": 0, "by_type": {},
        "professional": 0, "applied": applied, "pending": len(issues) - applied,
        "rule_hits": rule_hits,
    }
    for it in issues:
        counts[it["severity"]] = counts.get(it["severity"], 0) + 1
        counts["by_type"][it["type"]] = counts["by_type"].get(it["type"], 0) + 1
        if it["domain"] == "professional":
            counts["professional"] += 1

    report_id = f"{_safe_stem(filename)}_{time.strftime('%Y%m%d_%H%M%S')}"
    odir = _out_dir(Path(workspace))
    report_md = _render_report(filename, issues, counts, applied, llm_error, truncated)
    (odir / f"{report_id}.md").write_text(report_md, encoding="utf-8")
    revised_name = f"{Path(filename or 'doc').stem}_修订稿.md"
    (odir / f"{report_id}_revised.md").write_text(revised, encoding="utf-8")

    # 待确认项 → 专业纠错测评集（JSONL，一行一条，label 留空待人工标注）。
    pending = [it for it in issues if not it.get("applied")]
    eval_path = odir / f"{report_id}_pending.jsonl"
    if pending:
        rows = []
        for it in pending:
            pos = text.find(it["quote"])
            ctx_start = max(0, pos - 40) if pos >= 0 else 0
            ctx_end = min(len(text), pos + len(it["quote"]) + 40) if pos >= 0 else 0
            rows.append(json.dumps({
                "source_file": filename,
                "quote": it["quote"],
                "suggestion": it["suggestion"],
                "reason": it["reason"],
                "type": it["type"],
                "domain": it["domain"],
                "confidence": it["confidence"],
                "line": it.get("line") or 0,
                "context": text[ctx_start:ctx_end].replace("\n", " ") if pos >= 0 else "",
                "pending_reason": it.get("pending_reason", ""),
                "label": None,          # 人工标注：true=确认错误 / false=误报
            }, ensure_ascii=False))
        eval_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "report_id": report_id,
        "counts": counts,
        "issues": issues[:60],
        "applied": applied,
        "pending": counts["pending"],
        "eval_url": f"/api/office/proof/download/{report_id}_pending" if pending else "",
        "llm_error": llm_error,
        "truncated": truncated,
        "revised_name": revised_name,
        "report_url": f"/api/office/proof/download/{report_id}",
        "revised_url": f"/api/office/proof/download/{report_id}_revised",
    }


def get_output(workspace: Path, out_id: str) -> Path | None:
    """按 ID 取报告 / 修订稿 / 待确认测评集。ID 只允许安全字符，防路径穿越。"""
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", out_id or ""):
        return None
    odir = _out_dir(Path(workspace))
    if out_id.endswith("_pending"):
        f = odir / f"{out_id}.jsonl"
    else:
        f = odir / f"{out_id}.md"
    return f if f.is_file() else None


def list_reports(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    """历史审校报告（不含修订稿）。"""
    out = []
    for f in sorted(_out_dir(Path(workspace)).glob("*.md"), reverse=True):
        if f.name.endswith("_revised.md"):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        rid = f.stem
        eval_file = f.with_name(f"{rid}_pending.jsonl")
        out.append({
            "id": rid,
            "name": f.name,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "size": st.st_size,
            "download_url": f"/api/office/proof/download/{rid}",
            "revised_url": f"/api/office/proof/download/{rid}_revised",
            "pending_url": (f"/api/office/proof/download/{rid}_pending"
                            if eval_file.is_file() else ""),
        })
        if len(out) >= limit:
            break
    return out
