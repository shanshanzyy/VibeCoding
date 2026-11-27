"""涉密审查（P2 差异化钩子②）：规则引擎 + LLM 语义双通道。

## 隔离纪律
- agent-core 零依赖：docx 文本提取走标准库 zipfile+正则（docx 本质是 zip，
  word/document.xml 剥标签即得纯文本），不引入 python-docx。
- LLM 语义审查走 session.agent.client，无额外依赖。
- 报告落工作区 `.vibe/secret/`（Markdown），走下载端点取回。

## 双通道
1. 规则引擎（确定性、可解释、离线可用）：
   - 敏感词表（内置 + 工作区 `.vibe/secret_words.txt` 自定义）
   - 正则特征：部队番号（6xxxx部队）、装备型号、坐标、部署字样、人员实名样式
   - 密级标识缺失检查（全文无「秘密★/机密★/绝密★」标注 → 提示）
2. LLM 语义审查（可选开关）：让模型找规则覆盖不到的隐性涉密表述。

风险分级：high（命中强特征/LLM 判高危）/ medium / low / info。
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any

_MAX_TEXT_CHARS = 200_000  # 超长截断，规则扫全文、LLM 只看前段
_LLM_SAMPLE_CHARS = 8_000

# 内置敏感词（军工办公场景基线，可按项目扩充）
_BUILTIN_WORDS: dict[str, str] = {
    "部队番号": "high", "作战方案": "high", "演习方案": "high",
    "部署位置": "high", "阵地坐标": "high", "火力配置": "high",
    "武器参数": "high", "射程": "medium", "战斗部": "high",
    "制导": "medium", "敌我识别": "high", "加密体制": "high",
    "密钥": "medium", "口令": "medium", "涉密": "info",
    "内部资料": "low", "不得翻印": "low", "注意保存": "low",
}

# 正则特征：(名称, 模式, 风险级)
_PATTERNS: list[tuple[str, str, str]] = [
    ("部队番号", r"\b6\d{4}\s*(?:部队|官兵)|第?\s*6\d{4}\s*部队", "high"),
    ("装备型号", r"\b[A-Z]{1,3}[-/]?\d{2,4}[A-Z]?\b(?=型|号|弹|机|车|炮|雷达)", "high"),
    ("地理坐标", r"[^\w]{0,2}(\d{2,3}°?\s*\d{1,2}′?\s*[\d.]+″?)[^\w]{1,3}(\d{1,2}°?\d{1,2}′?[\d.]+″?)", "high"),
    ("经纬度字段", r"(?:纬度|经度|北纬|南纬|东经|西经)\s*[:：]?\s*\d", "high"),
    ("密级文件编号", r"[（(]?军密[）)]?\s*字?\s*[:：]?\s*\d+", "medium"),
    ("人员实名+职务", r"(?:所长|总师|政委|指挥员|项目负责人|主任)\s*[：:，,]?\s*[\u4e00-\u9fff]{2,4}(?:\s*[（(][\u4e00-\u9fff]{2,4}[）)])", "medium"),
]

_CLASSIFICATION_RE = re.compile(r"(秘密|机密|绝密)★")

_LEVEL_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
_LEVEL_CN = {"high": "高", "medium": "中", "low": "低", "info": "提示"}


def _out_dir(workspace: Path) -> Path:
    d = Path(workspace) / ".vibe" / "secret"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_stem(name: str) -> str:
    stem = Path(name or "doc").stem
    stem = re.sub(r"[^\w\u4e00-\u9fff-]", "_", stem)[:40]
    return stem or "doc"


# ------------------------------------------------------------------ 文本提取（标准库）
def extract_text(filename: str, data: bytes) -> dict[str, Any]:
    """从 docx/txt/md 提取纯文本。返回 {"ok", "text"} 或 {"ok":False,"error"}。"""
    ext = Path(filename or "").suffix.lower()
    if ext in (".txt", ".md"):
        return {"ok": True, "text": data.decode("utf-8", errors="replace")}
    if ext == ".docx":
        try:
            import io

            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                xml = zf.read("word/document.xml").decode("utf-8", errors="replace")
        except (zipfile.BadZipFile, KeyError) as exc:
            return {"ok": False, "error": f"docx 解析失败：{exc}"}
        # 段落结束补换行，剥其余标签
        xml = re.sub(r"</w:p>", "\n", xml)
        xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        return {"ok": True, "text": text}
    return {"ok": False, "error": f"不支持的文件类型 {ext}（支持 docx/txt/md）"}


# ------------------------------------------------------------------ 规则引擎
def _load_custom_words(workspace: Path) -> dict[str, str]:
    f = Path(workspace) / ".vibe" / "secret_words.txt"
    words: dict[str, str] = {}
    if f.is_file():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            word, _, level = line.partition(":")
            level = level.strip().lower()
            words[word.strip()] = level if level in _LEVEL_ORDER else "medium"
    return words


def _context(text: str, pos: int, span: int, radius: int = 20) -> str:
    start = max(0, pos - radius)
    end = min(len(text), pos + span + radius)
    return text[start:end].replace("\n", " ").strip()


def rule_scan(workspace: Path, text: str) -> list[dict[str, Any]]:
    """确定性规则扫描，返回 findings 列表。"""
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, rule: str, level: str, pos: int, span: int, note: str = "") -> None:
        key = (rule, kind)
        if key in seen:
            return
        seen.add(key)
        findings.append({
            "kind": kind, "rule": rule, "level": level,
            "line": text.count("\n", 0, pos) + 1,
            "context": _context(text, pos, span), "note": note,
        })

    words = dict(_BUILTIN_WORDS)
    words.update(_load_custom_words(Path(workspace)))
    for word, level in words.items():
        pos = text.find(word)
        if pos >= 0:
            add("敏感词", word, level, pos, len(word))

    for name, pattern, level in _PATTERNS:
        m = re.search(pattern, text)
        if m:
            add("特征模式", name, level, m.start(), m.end() - m.start(), m.group(0)[:40])

    if not _CLASSIFICATION_RE.search(text):
        findings.append({
            "kind": "格式检查", "rule": "密级标识缺失", "level": "medium",
            "line": 1, "context": "",
            "note": "全文未见「秘密★/机密★/绝密★」密级标识，军标文件首页左上角应标注",
        })
    findings.sort(key=lambda f: _LEVEL_ORDER.get(f["level"], 9))
    return findings


# ------------------------------------------------------------------ LLM 语义审查
def llm_scan(text: str, llm_client: Any) -> dict[str, Any]:
    """LLM 语义审查：返回 {"ok", "findings", "verdict"} 或 {"ok":False,"error"}。"""
    sample = text[:_LLM_SAMPLE_CHARS]
    prompt = f"""你是军工单位的保密审查专家。请审查以下文档内容，找出可能涉密或不宜外传的表述（规则引擎未覆盖的隐性风险，如可推断的位置、可关联的人员、敏感技术参数上下文等）。

只输出 JSON（不要其它文字），格式：
{{"verdict": "通过|需整改|高危", "summary": "一句话结论", "findings": [{{"level": "high|medium|low", "quote": "原文片段(≤40字)", "reason": "风险说明"}}]}}
若无风险，findings 为空数组、verdict 为"通过"。

文档内容：
{sample}"""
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
    findings = []
    for f in data.get("findings", [])[:20]:
        quote = str(f.get("quote", ""))[:80]
        pos = text.find(quote[:20]) if quote else -1
        findings.append({
            "kind": "语义审查", "rule": "LLM", "level": str(f.get("level", "medium")).lower(),
            "line": (text.count("\n", 0, pos) + 1) if pos >= 0 else 0,
            "context": quote, "note": str(f.get("reason", "")),
        })
    return {"ok": True, "findings": findings,
            "verdict": str(data.get("verdict", "需整改")),
            "summary": str(data.get("summary", ""))}


# ------------------------------------------------------------------ 审查主流程
def scan(
    workspace: Path,
    filename: str,
    data: bytes,
    *,
    use_llm: bool = True,
    llm_client: Any = None,
) -> dict[str, Any]:
    """完整审查：提取文本 → 规则扫描 →（可选）LLM 语义 → 出报告。"""
    if not data:
        return {"ok": False, "error": "文件为空"}
    extracted = extract_text(filename, data)
    if not extracted.get("ok"):
        return extracted
    text = extracted["text"][:_MAX_TEXT_CHARS]
    if not text.strip():
        return {"ok": False, "error": "文档无可用文本内容"}

    findings = rule_scan(Path(workspace), text)
    llm_error = ""
    verdict = ""
    if use_llm and llm_client is not None:
        llm_result = llm_scan(text, llm_client)
        if llm_result.get("ok"):
            findings.extend(llm_result["findings"])
            verdict = llm_result["verdict"]
        else:
            llm_error = llm_result.get("error", "语义审查失败")
    findings.sort(key=lambda f: _LEVEL_ORDER.get(f["level"], 9))

    counts = {lv: 0 for lv in _LEVEL_ORDER}
    for f in findings:
        counts[f["level"]] = counts.get(f["level"], 0) + 1
    if not verdict:
        verdict = "高危" if counts["high"] else ("需整改" if counts["medium"] else "通过")

    report_id = f"{_safe_stem(filename)}_{time.strftime('%Y%m%d_%H%M%S')}"
    report_md = _render_report(filename, findings, counts, verdict, llm_error)
    (_out_dir(Path(workspace)) / f"{report_id}.md").write_text(report_md, encoding="utf-8")
    return {
        "ok": True,
        "report_id": report_id,
        "verdict": verdict,
        "counts": counts,
        "findings": findings[:50],
        "llm_error": llm_error,
        "download_url": f"/api/office/secret/download/{report_id}",
    }


def _render_report(filename, findings, counts, verdict, llm_error) -> str:
    lines = [
        f"# 涉密审查报告：{filename}",
        "",
        f"- 审查时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 总体结论：**{verdict}**",
        f"- 命中统计：高 {counts['high']} · 中 {counts['medium']} · 低 {counts['low']} · 提示 {counts['info']}",
        "",
    ]
    if llm_error:
        lines += [f"> 注：LLM 语义审查未完成（{llm_error}），本报告仅含规则引擎结果。", ""]
    if not findings:
        lines += ["未发现问题。", ""]
    else:
        lines += ["| # | 级别 | 类型 | 规则 | 行号 | 上下文 / 说明 |", "|---|------|------|------|------|----------------|"]
        for i, f in enumerate(findings, 1):
            desc = f["context"] or f.get("note", "")
            if f.get("note") and f["context"]:
                desc = f"{f['context']} —— {f['note']}"
            lines.append(
                f"| {i} | {_LEVEL_CN.get(f['level'], f['level'])} | {f['kind']} | "
                f"{f['rule']} | {f['line'] or '-'} | {desc[:80]} |")
        lines.append("")
    lines += ["---", "规则引擎为确定性初筛，最终定密请以单位保密办人工复核为准。"]
    return "\n".join(lines) + "\n"


def get_report(workspace: Path, report_id: str) -> Path | None:
    if not re.fullmatch(r"[\w\u4e00-\u9fff-]+", report_id or ""):
        return None
    f = _out_dir(Path(workspace)) / f"{report_id}.md"
    return f if f.is_file() else None


def list_reports(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for f in sorted(_out_dir(Path(workspace)).glob("*.md"), reverse=True)[:limit]:
        try:
            st = f.stat()
        except OSError:
            continue
        verdict = ""
        try:
            head = f.read_text(encoding="utf-8")[:600]
            m = re.search(r"总体结论：\*\*(.+?)\*\*", head)
            verdict = m.group(1) if m else ""
        except OSError:
            pass
        out.append({
            "report_id": f.stem, "name": f.name, "size": st.st_size,
            "verdict": verdict,
            "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "download_url": f"/api/office/secret/download/{f.stem}",
        })
    return out


__all__ = ["scan", "extract_text", "rule_scan", "get_report", "list_reports"]
